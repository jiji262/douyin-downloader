"""门禁端点直连（无 page bridge，即 CLI）时的 x-secsdk-web-signature。

签名写法是 2026-11-28 用登录态 cookie 实测出来的：签名接在查询串最后，
``uifid`` 放请求头；只放一边都会被 ArgusSecurityPlugin 拒绝。
"""

from __future__ import annotations

import hashlib
import json
from urllib.parse import parse_qsl, urlsplit

import pytest

from core import item_reasons
from core.api_client import DouyinAPIClient
from utils.websign import SECSDK_SALT, sign_web_url, uifid_from_cookies, web_signature


def test_web_signature_is_md5_of_uifid_timestamp_salt_and_query():
    expected = hashlib.md5(f"u1_1700000000_{SECSDK_SALT}_a=1&b=2".encode()).hexdigest()
    assert web_signature("u1", "1700000000", "a=1&b=2") == expected


def test_uifid_prefers_temp_cookie_and_falls_back_to_uifid():
    assert uifid_from_cookies({"UIFID_TEMP": " t ", "UIFID": "u"}) == "t"
    assert uifid_from_cookies({"UIFID": "u"}) == "u"
    assert uifid_from_cookies({"UIFID_TEMP": "", "msToken": "x"}) == ""


def test_sign_web_url_appends_fp_timestamp_then_signature_last():
    url = "https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id=1&uifid=u1&a_bogus=ab/c="
    signed = sign_web_url(url, uifid="u1", verify_fp="verify_x", timestamp=1700000000)

    unsigned, _, signature = signed.rpartition("&x-secsdk-web-signature=")
    assert unsigned == f"{url}&verifyFp=verify_x&fp=verify_x&timestamp=1700000000"
    assert signature == web_signature("u1", "1700000000", unsigned.split("?", 1)[1])


def test_sign_web_url_skips_fp_when_cookie_is_missing():
    signed = sign_web_url("https://h/p?a=1", uifid="u1", timestamp=5)
    assert signed.startswith("https://h/p?a=1&timestamp=5&x-secsdk-web-signature=")


class _Response:
    status = 200

    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    async def read(self):
        return self._body

    async def json(self, content_type=None):
        return json.loads(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return None


class _CapturingSession:
    closed = False

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((str(url), kwargs))
        return _Response(self.payload)

    post = get

    async def close(self):
        return None


def _client(cookies, payload=None):
    client = DouyinAPIClient({"msToken": "token-1", **cookies})
    session = _CapturingSession(payload or {"status_code": 0, "aweme_detail": {"aweme_id": "1"}})
    client._session = session
    return client, session


@pytest.mark.asyncio
async def test_gated_request_without_bridge_is_websigned():
    client, session = _client({"UIFID_TEMP": "uifid-1", "s_v_web_id": "verify_x"})

    assert await client.get_video_detail("7000000000000000001") == {"aweme_id": "1"}

    url, kwargs = session.calls[0]
    unsigned, _, signature = url.rpartition("&x-secsdk-web-signature=")
    query = dict(parse_qsl(urlsplit(unsigned).query))
    assert query["uifid"] == "uifid-1"
    assert query["verifyFp"] == query["fp"] == "verify_x"
    assert signature == web_signature("uifid-1", query["timestamp"], unsigned.split("?", 1)[1])
    assert kwargs["headers"]["uifid"] == "uifid-1"
    # 跳转会把自定义的 uifid 头带去新主机
    assert kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_gated_request_without_uifid_cookie_keeps_todays_request_shape():
    client, session = _client({})

    await client.get_video_detail("7000000000000000001")

    url, kwargs = session.calls[0]
    query = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    assert query["uifid"] == ""
    assert "x-secsdk-web-signature" not in url
    assert "timestamp" not in query
    assert "uifid" not in kwargs["headers"]
    assert "allow_redirects" not in kwargs


@pytest.mark.asyncio
async def test_ungated_request_is_not_websigned_even_with_uifid_cookie():
    client, session = _client({"UIFID_TEMP": "uifid-1"}, {"status_code": 0, "user": {}})

    await client.get_user_info("sec-1")

    url, kwargs = session.calls[0]
    assert "x-secsdk-web-signature" not in url
    assert "uifid" not in kwargs["headers"]
    assert "allow_redirects" not in kwargs


class _Content:
    """aiohttp ``StreamReader`` 的最小替身:一次给完。"""

    def __init__(self, body: bytes):
        self._body = body

    async def read(self, _size: int = -1) -> bytes:
        chunk, self._body = self._body, b""
        return chunk


class _ErrorResponse(_Response):
    def __init__(self, status: int, body: str):
        super().__init__({})
        self.status = status
        self.content = _Content(body.encode("utf-8"))


class _ErrorSession(_CapturingSession):
    def __init__(self, status: int, body: str):
        super().__init__({})
        self._error = (status, body)

    def get(self, url, **kwargs):
        self.calls.append((str(url), kwargs))
        return _ErrorResponse(*self._error)

    post = get


class _ScriptedSession(_CapturingSession):
    """按顺序给出响应（每个都是新建的）。"""

    def __init__(self, *responses):
        super().__init__({})
        self._responses = list(responses)

    def get(self, url, **kwargs):
        self.calls.append((str(url), kwargs))
        return self._responses.pop(0)()

    post = get


def _failing_client(monkeypatch, cookies, status, body):
    async def _no_sleep(_delay):
        return None

    monkeypatch.setattr("core.api_client.asyncio.sleep", _no_sleep)
    client = DouyinAPIClient({"msToken": "token-1", **cookies})
    client._session = _ErrorSession(status, body)
    return client


_SIGN_INVALID = "Blocked by ArgusSecurityPlugin Sign Invalid"
_UIFID_NOT_FOUND = "Blocked by ArgusSecurityPlugin Uifid Not Found"
_AWEME = "7000000000000000001"


@pytest.mark.asyncio
async def test_rejected_websign_is_recorded_on_the_client(monkeypatch):
    """签了名仍被 Argus 拒(且不是缺 UIFID):签名本身不再被接受。只记事实,提示由调用方决定。"""
    body = "Blocked by ArgusSecurityPlugin Sign Invalid"
    client = _failing_client(monkeypatch, {"UIFID_TEMP": "uifid-1"}, 403, body)
    assert client.websign_rejected is False

    assert await client.get_video_detail("7000000000000000001") is None

    assert client.websign_rejected is True
    assert client.detail_signature_rejected("7000000000000000001") is True
    assert client.detail_signature_rejected("7000000000000000002") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cookies", "status", "body"),
    [
        # 缺 UIFID 是 cookie 问题,重新登录能好,不算签名被拒
        ({"UIFID_TEMP": "uifid-1"}, 403, "Blocked by ArgusSecurityPlugin Uifid Not Found"),
        # 没签名就发出去了,谈不上签名被拒
        ({}, 403, "Blocked by ArgusSecurityPlugin Uifid Not Found"),
        ({}, 403, "Blocked by ArgusSecurityPlugin Signature Not Found"),
        # 「缺 UIFID」排在日志只截的前 80 字之后也要认出来
        (
            {"UIFID_TEMP": "uifid-1"},
            403,
            "Blocked by ArgusSecurityPlugin " + "x" * 80 + " Uifid Not Found",
        ),
        # 普通 403 是限速,不是 Argus 拒绝
        ({"UIFID_TEMP": "uifid-1"}, 403, "rate limited"),
    ],
)
async def test_other_failures_are_not_recorded_as_websign_rejected(
    monkeypatch, cookies, status, body
):
    client = _failing_client(monkeypatch, cookies, status, body)

    assert await client.get_video_detail("7000000000000000001") is None

    assert client.websign_rejected is False
    assert client.detail_signature_rejected("7000000000000000001") is False


@pytest.mark.asyncio
async def test_rejection_recovered_by_the_next_aid_is_not_recorded(monkeypatch):
    """一个 aid 被拒、另一个拿到了详情：签名还能用，之后的失败不该提示更新程序。"""
    client = _failing_client(monkeypatch, {"UIFID_TEMP": "uifid-1"}, 403, _SIGN_INVALID)
    client._session = _ScriptedSession(
        lambda: _ErrorResponse(403, _SIGN_INVALID),
        lambda: _Response({"status_code": 0, "aweme_detail": {"aweme_id": "1"}}),
    )

    assert await client.get_video_detail(_AWEME) == {"aweme_id": "1"}

    assert client.websign_rejected is False
    assert client.detail_signature_rejected(_AWEME) is False


@pytest.mark.asyncio
async def test_rejection_with_an_empty_answer_from_the_other_aid_is_not_a_signature_failure(
    monkeypatch,
):
    """另一个 aid 正常应答但详情为空（删除 / 不可见）：签名没问题，用通用原因。"""
    client = _failing_client(monkeypatch, {"UIFID_TEMP": "uifid-1"}, 403, _SIGN_INVALID)
    client._session = _ScriptedSession(
        lambda: _ErrorResponse(403, _SIGN_INVALID),
        lambda: _Response({"status_code": 0, "aweme_detail": None}),
    )

    assert await client.get_video_detail(_AWEME) is None

    assert client.websign_rejected is False
    assert client.detail_failure_reason(_AWEME) == item_reasons.FAIL_DETAIL_UNAVAILABLE


@pytest.mark.asyncio
async def test_a_later_lookup_does_not_inherit_the_earlier_rejection(monkeypatch):
    client = _failing_client(monkeypatch, {"UIFID_TEMP": "uifid-1"}, 403, _SIGN_INVALID)
    assert await client.get_video_detail(_AWEME) is None
    assert client.detail_failure_reason(_AWEME) == item_reasons.FAIL_SIGNATURE_REJECTED

    client._session = _CapturingSession({"status_code": 0, "aweme_detail": None})
    assert await client.get_video_detail(_AWEME) is None

    assert client.detail_signature_rejected(_AWEME) is False
    assert client.detail_failure_reason(_AWEME) == item_reasons.FAIL_DETAIL_UNAVAILABLE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cookies", "websign", "body", "expected"),
    [
        ({"UIFID_TEMP": "uifid-1"}, True, _SIGN_INVALID, (True, False)),
        ({"UIFID_TEMP": "uifid-1"}, True, _UIFID_NOT_FOUND, (False, True)),
        ({}, True, _UIFID_NOT_FOUND, (False, True)),
        # 没走签名的端点被门禁（桌面版直连、或刚进门禁名单）：body 一样，但重新登录没用
        ({"UIFID_TEMP": "uifid-1"}, False, _UIFID_NOT_FOUND, (False, False)),
    ],
)
async def test_direct_rejection_says_whether_signing_was_the_problem(
    monkeypatch, cookies, websign, body, expected
):
    client = _failing_client(monkeypatch, cookies, 403, body)

    failure = await client._request_json("/aweme/v1/web/aweme/detail/", {}, websign=websign)

    assert (failure.websign_rejected, failure.uifid_missing) == expected
