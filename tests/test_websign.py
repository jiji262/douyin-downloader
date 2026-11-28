"""门禁端点直连（无 page bridge，即 CLI）时的 x-secsdk-web-signature。

签名写法是 2026-11-28 用登录态 cookie 实测出来的：签名接在查询串最后，
``uifid`` 放请求头；只放一边都会被 ArgusSecurityPlugin 拒绝。
"""

from __future__ import annotations

import hashlib
import json
from urllib.parse import parse_qsl, urlsplit

import pytest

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


@pytest.mark.asyncio
async def test_ungated_request_is_not_websigned_even_with_uifid_cookie():
    client, session = _client({"UIFID_TEMP": "uifid-1"}, {"status_code": 0, "user": {}})

    await client.get_user_info("sec-1")

    url, kwargs = session.calls[0]
    assert "x-secsdk-web-signature" not in url
    assert "uifid" not in kwargs["headers"]
