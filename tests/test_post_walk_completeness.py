"""主页作品分页完整性回归。

覆盖「主页视频不能获取全部视频」的三条路径：瞬时失败页被当成列表结束、
硬截断被报成干净成功、置顶作品被无声丢弃且无处解释。
"""

import asyncio
from typing import Any, Dict, List, Optional

import pytest

from core.api_client import DouyinAPIClient, FailedPayload
from core.user_modes import post_strategy as post_strategy_module
from core.user_modes.base_strategy import PageRequestFailedError
from core.user_modes.post_strategy import PostUserModeStrategy


class _NoopRateLimiter:
    async def acquire(self):
        return


def _make_aweme(aweme_id: str, *, is_top: int = 0) -> Dict[str, Any]:
    return {
        "aweme_id": aweme_id,
        "create_time": 1700000000,
        "is_top": is_top,
        "video": {"play_addr": {"url_list": ["https://example.com/video.mp4"]}},
    }


def _api_page(
    items: List[Dict[str, Any]],
    *,
    has_more: bool,
    max_cursor: int,
) -> Dict[str, Any]:
    """复刻 ``DouyinAPIClient._normalize_paged_response`` 的成功页形态。"""
    raw = {
        "aweme_list": items,
        "has_more": 1 if has_more else 0,
        "max_cursor": max_cursor,
        "status_code": 0,
    }
    return {
        "items": items,
        "aweme_list": items,
        "has_more": has_more,
        "max_cursor": max_cursor,
        "status_code": 0,
        "source": "api",
        "risk_flags": {"login_tip": False, "verify_page": False},
        "raw": raw,
    }


def _failed_page() -> Dict[str, Any]:
    """复刻请求失败页：``_request_json`` 重试耗尽返回 ``{}``，raw 为空。"""
    return {
        "items": [],
        "aweme_list": [],
        "has_more": False,
        "max_cursor": 0,
        "status_code": 0,
        "source": "api",
        "risk_flags": {"login_tip": False, "verify_page": False},
        "raw": {},
    }


def _normalized_page(raw: Dict[str, Any]) -> Dict[str, Any]:
    """用生产归一化器造页面，保证测的是真实形状而不是手搓的假页。"""
    return DouyinAPIClient._normalize_paged_response(raw, item_keys=["aweme_list"])


class _Cfg:
    def __init__(self, data: Dict[str, Any]):
        self._data = data

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)


class _ScriptedAPI:
    """按 (cursor -> 页面序列) 回放，序列耗尽后重复最后一页。"""

    def __init__(self, pages_by_cursor: Dict[int, List[Dict[str, Any]]]):
        self._pages = {cursor: list(pages) for cursor, pages in pages_by_cursor.items()}
        self.calls: List[int] = []

    async def get_user_post(self, _sec_uid, max_cursor=0, count=20):
        self.calls.append(max_cursor)
        pages = self._pages.get(max_cursor) or [_failed_page()]
        return pages.pop(0) if len(pages) > 1 else pages[0]


class _FakeDownloader:
    def __init__(
        self,
        api_client: Any,
        *,
        download_pinned: bool = False,
        browser_reason: Optional[str] = None,
        recovered_items: Optional[List[Dict[str, Any]]] = None,
    ):
        self.api_client = api_client
        self.rate_limiter = _NoopRateLimiter()
        self.database = None
        self.steps: List[tuple[str, str]] = []
        self.recover_calls = 0
        self._download_pinned = download_pinned
        self._browser_reason = browser_reason
        self._recovered_items = recovered_items or []
        self.config = _Cfg(
            {
                "number": {"post": 0},
                "increase": {"post": False},
                "browser_fallback": {"enabled": True},
            }
        )

    def _progress_update_step(self, step: str, detail: str = "") -> None:
        self.steps.append((step, detail))

    def _filter_pinned_items(self, items):
        if self._download_pinned:
            return items
        return [item for item in items if not item.get("is_top")]

    def _filter_by_time(self, items):
        return items

    def _limit_count(self, items, _mode):
        return items

    def _browser_recovery_unavailable_reason(self) -> Optional[str]:
        return self._browser_reason

    async def _recover_user_post_with_browser(
        self, _sec_uid, _user_info, aweme_list, *, item_filter=None
    ):
        self.recover_calls += 1
        aweme_list.extend(self._recovered_items)

    def details(self) -> str:
        return "\n".join(detail for _step, detail in self.steps)


def _run_collect(strategy, user_info=None):
    return asyncio.run(strategy.collect_items("sec_uid_x", user_info or {"uid": "uid-1"}))


def test_transient_page_failure_is_retried_then_succeeds(monkeypatch):
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI(
        {
            0: [_api_page([_make_aweme("a1")], has_more=True, max_cursor=100)],
            100: [
                _failed_page(),
                _api_page([_make_aweme("a2")], has_more=False, max_cursor=0),
            ],
        }
    )
    downloader = _FakeDownloader(api)
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy)

    assert [item["aweme_id"] for item in items] == ["a1", "a2"]
    assert api.calls == [0, 100, 100]
    assert strategy.incomplete_reason is None
    assert downloader.recover_calls == 0


def test_hard_truncation_marks_walk_incomplete(monkeypatch):
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI(
        {
            0: [_api_page([_make_aweme("a1")], has_more=True, max_cursor=100)],
            100: [_failed_page()],
        }
    )
    downloader = _FakeDownloader(api)
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy)

    assert [item["aweme_id"] for item in items] == ["a1"]
    # 重试用尽后才认输，浏览器回补仍会尝试一次。
    assert api.calls == [0, 100, 100, 100]
    assert downloader.recover_calls == 1
    assert strategy.incomplete_reason
    assert "不完整" in strategy.incomplete_reason
    assert strategy.incomplete_reason in downloader.details()


def test_paginationless_later_page_marks_walk_incomplete_without_retrying(monkeypatch):
    """游客身份第 2 页起只回 ``{"status_code":0}``:不是翻到底,不能报干净成功。

    它是确定性的(游客拿不到后续页),整页重试只会白等退避,所以只请求一次。
    """
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    first_page = [_make_aweme(f"a{index}") for index in range(20)]
    api = _ScriptedAPI(
        {
            0: [_api_page(first_page, has_more=True, max_cursor=100)],
            100: [DouyinAPIClient._normalize_post_page({"status_code": 0}, max_cursor=100)],
        }
    )
    downloader = _FakeDownloader(api, browser_reason="当前版本未内置浏览器组件")
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy, {"uid": "uid-1", "aweme_count": 843})

    assert len(items) == 20
    assert api.calls == [0, 100]
    assert strategy.incomplete_reason
    assert "登录可能已失效" in strategy.incomplete_reason
    assert strategy.incomplete_reason in downloader.details()


def test_profile_count_mismatch_alone_does_not_mark_incomplete():
    api = _ScriptedAPI({0: [_api_page([_make_aweme("a1")], has_more=False, max_cursor=0)]})
    downloader = _FakeDownloader(api)
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy, {"uid": "uid-1", "aweme_count": 164})

    assert [item["aweme_id"] for item in items] == ["a1"]
    # aweme_count 不可靠（经常只返回 20），只能提示不能定性。
    assert strategy.incomplete_reason is None
    assert "164" in downloader.details()


def test_pinned_exclusion_count_is_reported():
    page = _api_page(
        [_make_aweme("a1"), _make_aweme("top-1", is_top=1), _make_aweme("a2")],
        has_more=False,
        max_cursor=0,
    )
    api = _ScriptedAPI({0: [page]})
    downloader = _FakeDownloader(api)
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy, {"uid": "uid-1", "aweme_count": 3})

    assert [item["aweme_id"] for item in items] == ["a1", "a2"]
    assert strategy.pinned_excluded == 1
    details = downloader.details()
    assert "置顶" in details and "1" in details


def test_pinned_setting_enabled_keeps_every_item_and_reports_zero():
    page = _api_page(
        [_make_aweme("a1"), _make_aweme("top-1", is_top=1)],
        has_more=False,
        max_cursor=0,
    )
    api = _ScriptedAPI({0: [page]})
    downloader = _FakeDownloader(api, download_pinned=True)
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy, {"uid": "uid-1", "aweme_count": 2})

    assert [item["aweme_id"] for item in items] == ["a1", "top-1"]
    assert strategy.pinned_excluded == 0
    assert "置顶" not in downloader.details()


def test_browser_recovery_step_is_skipped_when_backend_unavailable(monkeypatch):
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI(
        {
            0: [_api_page([_make_aweme("a1")], has_more=True, max_cursor=100)],
            100: [_failed_page()],
        }
    )
    downloader = _FakeDownloader(api, browser_reason="当前版本未内置浏览器组件")
    strategy = PostUserModeStrategy(downloader)

    _run_collect(strategy)

    assert "尝试浏览器回补" not in downloader.details()


def test_error_status_page_is_not_treated_as_end_of_list(monkeypatch):
    """HTTP 200 + ``status_code=2154`` + 空 ``aweme_list``：raw 非空，旧逻辑当成翻到底。"""
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI(
        {
            0: [_api_page([_make_aweme("a1")], has_more=True, max_cursor=100)],
            100: [_normalized_page({"status_code": 2154, "aweme_list": [], "has_more": 1})],
        }
    )
    downloader = _FakeDownloader(api)
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy)

    assert [item["aweme_id"] for item in items] == ["a1"]
    assert api.calls == [0, 100, 100, 100], "接口报错页要按瞬时失败重试，而不是直接收工"
    assert downloader.recover_calls == 1
    assert strategy.incomplete_reason and "不完整" in strategy.incomplete_reason


def test_null_aweme_list_page_is_not_treated_as_end_of_list(monkeypatch):
    """``{"aweme_list": null}`` 经归一化后 items 也是 []，但它不是可信的空列表。"""
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI(
        {
            0: [_api_page([_make_aweme("a1")], has_more=True, max_cursor=100)],
            100: [
                _normalized_page(
                    {"status_code": 0, "aweme_list": None, "has_more": 1, "max_cursor": 200}
                )
            ],
        }
    )
    downloader = _FakeDownloader(api)
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy)

    assert [item["aweme_id"] for item in items] == ["a1"]
    assert api.calls == [0, 100, 100, 100]
    assert strategy.incomplete_reason and "不完整" in strategy.incomplete_reason


def test_genuinely_empty_last_page_still_ends_the_walk_cleanly():
    """真 ``[]`` + status_code=0 仍是「翻到底了」，不能被新判据误报成失败。"""
    api = _ScriptedAPI(
        {
            0: [_api_page([_make_aweme("a1")], has_more=True, max_cursor=100)],
            100: [_normalized_page({"status_code": 0, "aweme_list": [], "has_more": 0})],
        }
    )
    downloader = _FakeDownloader(api)
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy)

    assert [item["aweme_id"] for item in items] == ["a1"]
    assert api.calls == [0, 100], "可信的空页不该重试"
    assert strategy.incomplete_reason is None


def test_retry_budget_expiry_stops_further_attempts(monkeypatch):
    """墙钟预算用尽后不再发起新尝试，但仍要把这一页记成硬截断。"""
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BUDGET_SECONDS", 0.0)
    api = _ScriptedAPI(
        {
            0: [_api_page([_make_aweme("a1")], has_more=True, max_cursor=100)],
            100: [_failed_page()],
        }
    )
    downloader = _FakeDownloader(api)
    strategy = PostUserModeStrategy(downloader)

    items = _run_collect(strategy)

    assert [item["aweme_id"] for item in items] == ["a1"]
    assert api.calls == [0, 100], "预算耗尽后不应再重试"
    assert strategy.incomplete_reason and "不完整" in strategy.incomplete_reason


def test_retry_backoff_index_never_runs_off_the_table():
    """尝试次数放宽到超过退避表长度时取最后一档，别让下标越界。"""
    backoffs = [
        PostUserModeStrategy._retry_backoff_seconds(attempt)
        for attempt in range(1, post_strategy_module._POST_PAGE_MAX_ATTEMPTS + 2)
    ]

    assert backoffs[:2] == [2.0, 5.0]
    assert backoffs[-1] == 5.0


class _BridgeTransportError(Exception):
    """鸭子类型的 page bridge 传输失败(真实类型 ``core.page_bridge.PageBridgeError``)。"""

    def __init__(self, code: str):
        super().__init__(f"page bridge {code}")
        self.page_bridge_code = code


class _RaisingOnceAPI(_ScriptedAPI):
    """指定 cursor 的第一次请求抛 ``error``,之后回放脚本。"""

    def __init__(self, pages_by_cursor, *, raise_at: int, error: Exception):
        super().__init__(pages_by_cursor)
        self._raise_at = raise_at
        self._error: Optional[Exception] = error

    async def get_user_post(self, _sec_uid, max_cursor=0, count=20):
        if max_cursor == self._raise_at and self._error is not None:
            self.calls.append(max_cursor)
            error, self._error = self._error, None
            raise error
        return await super().get_user_post(_sec_uid, max_cursor, count)


def test_bridge_transport_failure_is_retried_like_a_failed_page(monkeypatch):
    """aweme/post 经 page bridge(2026-09-14 Argus 扩面)后,瞬时的 bridge TIMEOUT
    以异常形式冒出来。它必须与 aiohttp 403 的空 raw 同档走整页重试,而不是直接
    打断整个主页走查、让任务 0 计数失败。"""
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _RaisingOnceAPI(
        {
            0: [_api_page([_make_aweme("a1")], has_more=True, max_cursor=100)],
            100: [_api_page([_make_aweme("a2")], has_more=False, max_cursor=0)],
        },
        raise_at=100,
        error=_BridgeTransportError("TIMEOUT"),
    )
    strategy = PostUserModeStrategy(_FakeDownloader(api))

    items = _run_collect(strategy)

    assert [item["aweme_id"] for item in items] == ["a1", "a2"]
    assert api.calls == [0, 100, 100]
    assert strategy.incomplete_reason is None


def test_login_required_during_post_walk_still_propagates(monkeypatch):
    from core.api_client import LoginRequiredError

    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _RaisingOnceAPI(
        {0: [_api_page([_make_aweme("a1")], has_more=False, max_cursor=0)]},
        raise_at=0,
        error=LoginRequiredError(0, "page bridge: not logged in", "/aweme/v1/web/aweme/post/"),
    )
    strategy = PostUserModeStrategy(_FakeDownloader(api))

    try:
        _run_collect(strategy)
    except LoginRequiredError:
        return
    raise AssertionError("LoginRequiredError must not be swallowed by the page retry")


# ---------------------------------------------------------------------------
# 2026-09-15 用户日志:aweme/post 第 1 次就被 Argus 403,整页重试 3 轮 × HTTP 重试 3 次
# 共 9 次请求,最后提示「请稍后重试或尝试重新登录抖音刷新 Cookie」——用户照做后原样失败。
# ---------------------------------------------------------------------------


def _rejected_page(*, via_bridge: bool, **signing: bool) -> Dict[str, Any]:
    failure = FailedPayload(
        FailedPayload.REJECTED,
        status=403,
        detail="Blocked by ArgusSecurityPlugin Uifid Not Found",
        via_bridge=via_bridge,
        **signing,
    )
    return _normalized_page(failure)


class _AlwaysRaisingAPI:
    def __init__(self, error: Exception):
        self.error = error
        self.calls: List[int] = []

    async def get_user_post(self, _sec_uid, max_cursor=0, count=20):
        self.calls.append(max_cursor)
        raise self.error


def test_rejected_first_page_fails_once_without_retry(monkeypatch):
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI({0: [_rejected_page(via_bridge=True)]})
    strategy = PostUserModeStrategy(_FakeDownloader(api))

    with pytest.raises(PageRequestFailedError) as info:
        _run_collect(strategy)

    assert api.calls == [0], "确定性拒绝不该整页重试"
    message = str(info.value)
    assert "作品列表 第 1 页被抖音拒绝" in message and "HTTP 403" in message
    assert "Cookie" not in message and "可能被限流" not in message


def test_direct_argus_rejection_on_post_says_retry_and_relogin_are_useless(monkeypatch):
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI({0: [_rejected_page(via_bridge=False)]})
    strategy = PostUserModeStrategy(_FakeDownloader(api))

    with pytest.raises(PageRequestFailedError) as info:
        _run_collect(strategy)

    assert api.calls == [0]
    assert "重试或重新登录都无效" in str(info.value)


def test_direct_argus_rejection_on_post_without_uifid_asks_to_log_in_again(monkeypatch):
    """门禁端点直连要签名但 cookie 没有可用的 UIFID：重新登录能拿到，提示登录。"""
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI({0: [_rejected_page(via_bridge=False, uifid_missing=True)]})
    strategy = PostUserModeStrategy(_FakeDownloader(api))

    with pytest.raises(PageRequestFailedError) as info:
        _run_collect(strategy)

    assert api.calls == [0]
    assert "UIFID" in str(info.value) and "重新登录后再试" in str(info.value)


def test_rejected_later_page_keeps_items_and_names_the_rejection(monkeypatch):
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI(
        {
            0: [_api_page([_make_aweme("a1")], has_more=True, max_cursor=100)],
            100: [_rejected_page(via_bridge=True)],
        }
    )
    strategy = PostUserModeStrategy(_FakeDownloader(api))

    items = _run_collect(strategy)

    assert [item["aweme_id"] for item in items] == ["a1"]
    assert api.calls == [0, 100]
    reason = strategy.incomplete_reason or ""
    assert "被抖音拒绝" in reason and "不完整" in reason
    assert "可能被限流" not in reason


def test_bridge_transport_failure_exhausting_retries_names_the_bridge_code(monkeypatch):
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _AlwaysRaisingAPI(_BridgeTransportError("TIMEOUT"))
    strategy = PostUserModeStrategy(_FakeDownloader(api))

    with pytest.raises(PageRequestFailedError) as info:
        _run_collect(strategy)

    assert api.calls == [0, 0, 0], "bridge 传输失败是瞬时的,仍要整页重试"
    message = str(info.value)
    assert "TIMEOUT" in message
    assert "Cookie" not in message and "可能被限流" not in message


def test_failed_first_page_raises_page_request_failed_error(monkeypatch):
    """必须是 ``PageRequestFailedError``:``UserDownloader`` 靠它继续跑剩下的模式。"""
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    api = _ScriptedAPI({0: [_failed_page()]})
    strategy = PostUserModeStrategy(_FakeDownloader(api))

    with pytest.raises(PageRequestFailedError):
        _run_collect(strategy)

    assert api.calls == [0, 0, 0]


class _ScriptedBridge:
    """鸭子类型的 page bridge:按序回放 (http_status, body, text)。"""

    def __init__(self, answers):
        self._answers = list(answers)
        self.calls = 0

    async def fetch(self, path, params, *, method="GET", data=None):
        self.calls += 1
        status, body, text = self._answers.pop(0)
        return type("_Answer", (), {"http_status": status, "body": body, "text": text})()


def test_plain_bridge_429_still_gets_a_page_retry(monkeypatch):
    """真实 client 链路:普通限流 429 等一等就能恢复,不能当成确定性拒绝直接放弃。"""
    monkeypatch.setattr(post_strategy_module, "_POST_PAGE_RETRY_BACKOFF_SECONDS", (0.0, 0.0))
    ok_body = {"status_code": 0, "aweme_list": [_make_aweme("a1")], "has_more": 0}
    bridge = _ScriptedBridge([(429, None, "Too Many Requests"), (200, ok_body, "{}")])
    client = DouyinAPIClient({"msToken": "t"}, page_bridge=bridge)
    strategy = PostUserModeStrategy(_FakeDownloader(client))

    try:
        items = _run_collect(strategy)
    finally:
        asyncio.run(client.close())

    assert [item["aweme_id"] for item in items] == ["a1"]
    assert bridge.calls == 2
