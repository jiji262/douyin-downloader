import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

main_module = importlib.import_module("cli.main")


@pytest.mark.parametrize(
    "configured_ids,extra_ids,expected_ids",
    [
        ("12345", ["67890"], ["12345", "67890"]),
        ("12345", ["123"], ["12345", "123"]),
        ("12345", ["12345"], ["12345"]),
        ("12345", ["67890", "67890", "12345"], ["12345", "67890"]),
        (["12345", "67890"], ["67890", "123"], ["12345", "67890", "123"]),
        ([], ["12345", "12345"], ["12345"]),
    ],
    ids=["scalar", "scalar-prefix", "scalar-duplicate", "repeated-flags", "list", "empty"],
)
@pytest.mark.asyncio
async def test_main_async_appends_cli_urls(
    monkeypatch, tmp_path, configured_ids, extra_ids, expected_ids
):
    def url(aweme_id):
        return f"https://www.douyin.com/video/{aweme_id}"

    links = (
        url(configured_ids)
        if isinstance(configured_ids, str)
        else [url(aweme_id) for aweme_id in configured_ids]
    )
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        yaml.safe_dump({"link": links, "path": str(tmp_path), "database": False}),
        encoding="utf-8",
    )
    download = AsyncMock(return_value=None)
    monkeypatch.setattr(main_module, "download_url", download)
    monkeypatch.setattr(main_module, "CookieManager", MagicMock())
    monkeypatch.setattr(main_module, "display", MagicMock())
    monkeypatch.setattr(main_module, "set_console_log_level", lambda _level: None)
    for key in ("DOUYIN_COOKIE", "DOUYIN_PATH", "DOUYIN_THREAD", "DOUYIN_PROXY"):
        monkeypatch.delenv(key, raising=False)

    args = SimpleNamespace(
        config=str(config_path),
        url=[url(aweme_id) for aweme_id in extra_ids],
        path=None,
        thread=None,
        hot_board=None,
        search=None,
        serve=False,
        verbose=False,
        show_warnings=False,
    )
    await main_module.main_async(args)

    assert [call.args[0] for call in download.await_args_list] == [
        url(aweme_id) for aweme_id in expected_ids
    ]


class _FakeCookieManager:
    def get_cookies(self):
        return {"msToken": "token-1"}


class _FakeAPIClient:
    def __init__(self, _cookies, proxy=None):
        self.proxy = proxy
        self.resolved_urls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def resolve_short_url(self, short_url: str):
        self.resolved_urls.append(short_url)
        return "https://www.douyin.com/video/7604129988555574538"


class _FakeDownloader:
    async def download(self, parsed):
        return SimpleNamespace(total=1, success=1, failed=0, skipped=0, parsed=parsed)


@pytest.mark.asyncio
async def test_download_url_resolves_short_link_before_parsing(monkeypatch, tmp_path):
    config = main_module.ConfigLoader()
    config.update(path=str(tmp_path))

    parsed_inputs = []

    def _fake_parse(url: str):
        parsed_inputs.append(url)
        return {"type": "video", "aweme_id": "7604129988555574538"}

    fake_downloader = _FakeDownloader()

    monkeypatch.setattr(main_module, "DouyinAPIClient", _FakeAPIClient)
    monkeypatch.setattr(main_module.URLParser, "parse", _fake_parse)
    monkeypatch.setattr(
        main_module.DownloaderFactory,
        "create",
        lambda *_args, **_kwargs: fake_downloader,
    )

    result = await main_module.download_url(
        "https://v.douyin.com/short-link/",
        config,
        _FakeCookieManager(),
        database=None,
        progress_reporter=None,
    )

    assert result is not None
    assert result.success == 1
    assert parsed_inputs == ["https://www.douyin.com/video/7604129988555574538"]


@pytest.mark.asyncio
async def test_download_url_passes_proxy_to_api_client(monkeypatch, tmp_path):
    config = main_module.ConfigLoader()
    config.update(path=str(tmp_path), proxy="http://127.0.0.1:8899")

    captured = {}

    class _ProxyAPIClient(_FakeAPIClient):
        def __init__(self, cookies, proxy=None):
            captured["cookies"] = cookies
            captured["proxy"] = proxy
            super().__init__(cookies, proxy=proxy)

    monkeypatch.setattr(main_module, "DouyinAPIClient", _ProxyAPIClient)
    monkeypatch.setattr(
        main_module.URLParser,
        "parse",
        lambda _url: {"type": "video", "aweme_id": "7604129988555574538"},
    )
    monkeypatch.setattr(
        main_module.DownloaderFactory,
        "create",
        lambda *_args, **_kwargs: _FakeDownloader(),
    )

    result = await main_module.download_url(
        "https://www.douyin.com/video/7604129988555574538",
        config,
        _FakeCookieManager(),
        database=None,
        progress_reporter=None,
    )

    assert result is not None
    assert result.success == 1
    assert captured["proxy"] == "http://127.0.0.1:8899"


@pytest.mark.asyncio
async def test_discovery_subcommand_passes_proxy_to_api_client(monkeypatch, tmp_path):
    """--hot-board / --search 与下载共用 DouyinAPIClient,同样必须透传代理。

    与桌面仓的同名测试有意分叉:本仓的 _run_discovery_subcommand 多一个
    cookie_manager 参数(重登录流程),直接注入 fake 即可。
    """
    config = main_module.ConfigLoader()
    config.update(path=str(tmp_path), proxy="http://127.0.0.1:8899")

    captured = {}

    class _ProxyAPIClient(_FakeAPIClient):
        def __init__(self, cookies, proxy=None):
            captured["proxy"] = proxy
            super().__init__(cookies, proxy=proxy)

    async def _fake_dump_hot_board(_api_client, base_path, limit=0):
        return {"count": 0, "path": str(base_path)}

    from core import discovery

    monkeypatch.setattr(main_module, "DouyinAPIClient", _ProxyAPIClient)
    monkeypatch.setattr(discovery, "dump_hot_board", _fake_dump_hot_board)

    args = SimpleNamespace(hot_board=0, search=None, search_max=None)
    await main_module._run_discovery_subcommand(args, config, _FakeCookieManager())

    assert captured["proxy"] == "http://127.0.0.1:8899"


@pytest.mark.asyncio
async def test_download_url_gates_lvdetail_before_building_a_downloader(monkeypatch, tmp_path):
    """放映厅版权影视：CLI 必须给出真实原因，而不是
    "No downloader found for type: lvdetail"。

    门禁要早于 DownloaderFactory.create —— 工厂对这个类型返回 None，
    真让它走到那一步，用户看到的就是一条毫无信息量的内部错误。
    """
    config = main_module.ConfigLoader()
    config.update(path=str(tmp_path))

    created = []
    errors = []

    monkeypatch.setattr(main_module, "DouyinAPIClient", _FakeAPIClient)
    monkeypatch.setattr(
        main_module.DownloaderFactory,
        "create",
        lambda *a, **kw: created.append(a) or None,
    )
    monkeypatch.setattr(main_module.display, "print_error", lambda msg: errors.append(msg))

    result = await main_module.download_url(
        "https://www.douyin.com/lvdetail/6828500371023856142",
        config,
        _FakeCookieManager(),
        database=None,
        progress_reporter=None,
    )

    assert result is None
    assert created == []
    assert errors == [main_module.UNSUPPORTED_URL_TYPE_DETAIL["lvdetail"]]


@pytest.mark.asyncio
async def test_download_url_warns_when_comments_are_incomplete(monkeypatch, tmp_path):
    # 评论没取全不计入失败数；CLI 要单独提示，否则只看得到「失败 0」。
    config = main_module.ConfigLoader()
    config.update(path=str(tmp_path))
    note = "2 个作品的评论没取全（评论接口请求失败，可能被抖音限流或登录失效）"

    class _CommentsGapDownloader(_FakeDownloader):
        def comments_incomplete_note(self):
            return note

    warnings = []
    monkeypatch.setattr(main_module, "DouyinAPIClient", _FakeAPIClient)
    monkeypatch.setattr(
        main_module.URLParser,
        "parse",
        lambda _url: {"type": "video", "aweme_id": "7604129988555574538"},
    )
    monkeypatch.setattr(
        main_module.DownloaderFactory,
        "create",
        lambda *_args, **_kwargs: _CommentsGapDownloader(),
    )
    monkeypatch.setattr(main_module.display, "print_warning", warnings.append)

    result = await main_module.download_url(
        "https://www.douyin.com/video/7604129988555574538",
        config,
        _FakeCookieManager(),
        database=None,
        progress_reporter=None,
    )

    assert result.failed == 0
    assert warnings == [note]


# ---------------------------------------------------------------------------
# 本工具做不到、桌面版能做到时的提示（cli/desktop_hint.py）：一次运行只提一次桌面版
# ---------------------------------------------------------------------------

VIDEO_URL = "https://www.douyin.com/video/7604129988555574538"
DESKTOP_FOR_OTHER_PLATFORMS = (
    "Douzy 桌面版可以保存 TikTok、YouTube、Telegram 和 X 的内容：https://godouzy.com/#get"
)
SIGNATURE_HINT = (
    "抖音改了请求签名校验，命令行版暂时下不了这类内容。"
    "Douzy 桌面版用另一种方式签名，可以试试：https://godouzy.com/#get"
)


def _hint_config(tmp_path):
    config = main_module.ConfigLoader()
    config.update(path=str(tmp_path))
    return config


@pytest.mark.asyncio
async def test_download_url_points_other_platform_links_to_the_desktop(monkeypatch, tmp_path):
    created, errors = [], []
    monkeypatch.setattr(main_module, "DouyinAPIClient", _FakeAPIClient)
    monkeypatch.setattr(main_module.DownloaderFactory, "create", lambda *a, **kw: created.append(a))
    monkeypatch.setattr(main_module.display, "print_error", errors.append)
    hints = main_module.DesktopHints()
    urls = (
        "https://www.tiktok.com/@bob/video/7300000000000000000",
        "https://x.com/someone/status/1",
        "https://example.com/x",
    )

    for url in urls:
        result = await main_module.download_url(
            url, _hint_config(tmp_path), _FakeCookieManager(), desktop_hints=hints
        )
        assert result is None

    assert created == []
    assert errors == [
        "这是 TikTok 链接，本工具只支持抖音。" + DESKTOP_FOR_OTHER_PLATFORMS,
        "这是 X 链接，本工具只支持抖音。",
        "Failed to parse URL: https://example.com/x",
    ]


class _WebsignRejectedAPIClient(_FakeAPIClient):
    websign_rejected = True


class _OutcomeDownloader:
    def __init__(self, outcome):
        self.outcome = outcome

    async def download(self, parsed):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _outcome(*, success=0, failed=0, incomplete_reason=None):
    return SimpleNamespace(
        total=success + failed,
        success=success,
        failed=failed,
        skipped=0,
        incomplete_reason=incomplete_reason,
    )


async def _download_video(monkeypatch, tmp_path, client_cls, outcome, hints):
    monkeypatch.setattr(main_module, "DouyinAPIClient", client_cls)
    monkeypatch.setattr(
        main_module.DownloaderFactory, "create", lambda *_a, **_k: _OutcomeDownloader(outcome)
    )
    return await main_module.download_url(
        VIDEO_URL, _hint_config(tmp_path), _FakeCookieManager(), desktop_hints=hints
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        _outcome(failed=1),
        _outcome(incomplete_reason="作品 第 1 页被抖音拒绝"),
        _outcome(),  # 一条都没拿到
        RuntimeError("user info unavailable"),
    ],
)
async def test_download_url_explains_a_rejected_signature_once_per_run(
    monkeypatch, tmp_path, outcome
):
    warnings = []
    monkeypatch.setattr(main_module.display, "print_warning", warnings.append)
    monkeypatch.setattr(main_module.display, "print_error", lambda _message: None)
    hints = main_module.DesktopHints()

    for _ in range(2):
        await _download_video(monkeypatch, tmp_path, _WebsignRejectedAPIClient, outcome, hints)

    assert warnings == [SIGNATURE_HINT]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_cls", "outcome"),
    [
        # 换 aid 后拿到了详情：签名被拒过一次，但这条链接没缺东西
        (_WebsignRejectedAPIClient, _outcome(success=1)),
        # 失败与签名无关
        (_FakeAPIClient, _outcome(failed=1)),
    ],
)
async def test_download_url_keeps_quiet_when_the_signature_is_not_the_cause(
    monkeypatch, tmp_path, client_cls, outcome
):
    warnings = []
    monkeypatch.setattr(main_module.display, "print_warning", warnings.append)

    await _download_video(monkeypatch, tmp_path, client_cls, outcome, main_module.DesktopHints())

    assert warnings == []


@pytest.mark.asyncio
async def test_main_async_shares_one_hint_state_across_urls(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    from agent_mode.logging_guard import snapshot_logging

    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "config.yml"
    config_path.write_text("database: false\npath: %s\n" % (tmp_path / "out"), encoding="utf-8")
    seen = []

    async def fake_download_url(*_args, **kwargs):
        seen.append(kwargs.get("desktop_hints"))
        return None

    monkeypatch.setattr(main_module, "download_url", fake_download_url)
    monkeypatch.setattr(main_module, "display", MagicMock())
    args = SimpleNamespace(
        config=str(config_path),
        url=["https://www.tiktok.com/@bob", "https://x.com/someone/status/1"],
        path=None,
        thread=None,
        hot_board=None,
        search=None,
        serve=False,
        verbose=False,
        show_warnings=False,
    )

    restore = snapshot_logging()  # main_async 会调全局的控制台日志级别
    try:
        await main_module.main_async(args)
    finally:
        restore()

    assert len(seen) == 2
    assert isinstance(seen[0], main_module.DesktopHints)
    assert seen[0] is seen[1]
