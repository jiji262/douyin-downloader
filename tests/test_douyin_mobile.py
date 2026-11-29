"""日常（Story25）作品的 App 接口详情兜底。"""

from __future__ import annotations

import hashlib
import json
import logging

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from core import douyin_mobile
from utils.xgorgon import x_gorgon

STORY_ID = "7712098280662909291"


def _raw_query(request) -> str:
    """请求行里原样收到的查询串（未解码），服务器验 X-Gorgon 用的就是它。"""
    return request.raw_path.partition("?")[2]


class _FakeApp:
    """模拟设备注册与 App 作品详情；按脚本依次给出详情响应。"""

    def __init__(self, detail_script):
        self.detail_script = list(detail_script)
        self.registers = []
        self.details = []

    async def register(self, request):
        body = await request.read()
        self.registers.append(
            {"headers": dict(request.headers), "raw_query": _raw_query(request), "body": body}
        )
        n = len(self.registers)
        return web.json_response({"device_id_str": f"10{n}", "install_id_str": f"20{n}"})

    async def detail(self, request):
        self.details.append(
            {
                "headers": dict(request.headers),
                "query": dict(request.query),
                "raw_query": _raw_query(request),
            }
        )
        step = self.detail_script.pop(0) if self.detail_script else "ok"
        if step == "empty":
            return web.Response(body=b"")
        if step == "unavailable":
            return web.json_response({"status_code": 2053, "status_msg": "作品不可见"})
        if step == "mismatch":
            return web.json_response({"status_code": 0, "aweme_detail": {"aweme_id": "1"}})
        if step == "throttled":
            return web.json_response({"status_code": 2154}, status=429)
        if step == "server_error":
            return web.Response(status=503, text="<html>busy</html>")
        return web.json_response(
            {
                "status_code": 0,
                "aweme_detail": {"aweme_id": request.query["aweme_id"], "is_story": 1},
            }
        )


@pytest.fixture(autouse=True)
def _reset_device_cache():
    douyin_mobile.reset_device_cache()
    yield
    douyin_mobile.reset_device_cache()


async def _serve(monkeypatch, fake, trap=None):
    app = web.Application()
    app.router.add_post("/service/2/device_register/", fake.register)
    app.router.add_get("/aweme/v1/aweme/detail/", fake.detail)
    if trap is not None:
        app.router.add_route("*", "/trap", trap)
    server = TestServer(app)
    await server.start_server()
    base = str(server.make_url("")).rstrip("/")
    monkeypatch.setattr(douyin_mobile, "_REGISTER_URL", f"{base}/service/2/device_register/")
    monkeypatch.setattr(douyin_mobile, "_DETAIL_URL", f"{base}/aweme/v1/aweme/detail/")
    return server


@pytest.mark.asyncio
async def test_story_detail_registers_once_and_reuses_the_device(monkeypatch):
    fake = _FakeApp(["ok", "ok"])
    server = await _serve(monkeypatch, fake)
    try:
        first = await douyin_mobile.fetch_story_detail(STORY_ID)
        second = await douyin_mobile.fetch_story_detail(STORY_ID)
    finally:
        await server.close()

    assert first == {"aweme_id": STORY_ID, "is_story": 1}
    assert second == first
    assert len(fake.registers) == 1
    assert [d["query"]["device_id"] for d in fake.details] == ["101", "101"]
    assert fake.details[0]["query"]["iid"] == "201"


@pytest.mark.asyncio
async def test_requests_are_signed_and_never_carry_cookies(monkeypatch):
    fake = _FakeApp(["ok"])
    server = await _serve(monkeypatch, fake)
    try:
        await douyin_mobile.fetch_story_detail(STORY_ID)
    finally:
        await server.close()

    register = fake.registers[0]
    assert register["headers"]["X-SS-STUB"] == hashlib.md5(register["body"]).hexdigest().upper()
    assert json.loads(register["body"])["magic_tag"] == "ss_app_log"
    for headers in [register["headers"], fake.details[0]["headers"]]:
        assert "cookie" not in {name.lower() for name in headers}
        assert headers["X-Gorgon"].startswith("0404")
        assert headers["X-Khronos"].isdigit()


@pytest.mark.asyncio
async def test_signature_covers_the_exact_query_bytes_sent(monkeypatch):
    """客户端不能改写签过名的查询串：yarl 默认会把 %2A 还原成 *，服务器验签失败就回空 body。"""
    fake = _FakeApp(["ok"])
    server = await _serve(monkeypatch, fake)
    try:
        await douyin_mobile.fetch_story_detail(STORY_ID)
    finally:
        await server.close()

    register, detail = fake.registers[0], fake.details[0]
    for sent, body in [(register, register["body"].decode("utf-8")), (detail, "")]:
        assert "resolution=1080%2A2400" in sent["raw_query"]
        khronos = int(sent["headers"]["X-Khronos"])
        assert sent["headers"]["X-Gorgon"] == x_gorgon(sent["raw_query"], khronos, body=body)


@pytest.mark.asyncio
async def test_empty_detail_swaps_the_device_once(monkeypatch):
    fake = _FakeApp(["empty", "ok"])
    server = await _serve(monkeypatch, fake)
    try:
        detail = await douyin_mobile.fetch_story_detail(STORY_ID)
    finally:
        await server.close()

    assert detail == {"aweme_id": STORY_ID, "is_story": 1}
    assert len(fake.registers) == 2
    assert [d["query"]["device_id"] for d in fake.details] == ["101", "102"]


@pytest.mark.asyncio
async def test_two_empty_details_give_up(monkeypatch):
    fake = _FakeApp(["empty", "empty"])
    server = await _serve(monkeypatch, fake)
    try:
        assert await douyin_mobile.fetch_story_detail(STORY_ID) is None
    finally:
        await server.close()

    assert len(fake.details) == 2


@pytest.mark.parametrize("step", ["unavailable", "mismatch"])
@pytest.mark.asyncio
async def test_unavailable_content_does_not_burn_a_new_device(monkeypatch, step):
    fake = _FakeApp([step])
    server = await _serve(monkeypatch, fake)
    try:
        assert await douyin_mobile.fetch_story_detail(STORY_ID) is None
    finally:
        await server.close()

    assert len(fake.registers) == 1
    assert len(fake.details) == 1


@pytest.mark.asyncio
async def test_registration_without_ids_returns_none(monkeypatch):
    async def _bad_register(_request):
        return web.json_response({"device_id": 0})

    fake = _FakeApp([])
    fake.register = _bad_register
    server = await _serve(monkeypatch, fake)
    try:
        assert await douyin_mobile.fetch_story_detail(STORY_ID) is None
    finally:
        await server.close()

    assert fake.details == []


@pytest.mark.parametrize("step", ["register", "detail"])
@pytest.mark.asyncio
async def test_redirects_are_not_followed(monkeypatch, step):
    """跳转目标可能是别的主机：注册请求体带设备标识，详情也不能信跳转后的内容。"""
    trap_hits = []

    async def _trap(request):
        trap_hits.append(request.method)
        return web.json_response({"device_id_str": "9", "install_id_str": "9"})

    async def _redirect(_request):
        raise web.HTTPTemporaryRedirect("/trap")

    fake = _FakeApp([])
    setattr(fake, step, _redirect)
    server = await _serve(monkeypatch, fake, trap=_trap)
    try:
        assert await douyin_mobile.fetch_story_detail(STORY_ID) is None
    finally:
        await server.close()

    assert trap_hits == []
    # 详情被跳转不说明设备被拒，不能再注册一台
    assert len(fake.registers) <= 1


@pytest.mark.parametrize("step", ["throttled", "server_error"])
@pytest.mark.asyncio
async def test_http_errors_keep_the_device(monkeypatch, step):
    """限流、服务端错误不是设备被拒：不换设备、不清缓存，这次就算没取到。"""
    fake = _FakeApp([step])
    server = await _serve(monkeypatch, fake)
    try:
        assert await douyin_mobile.fetch_story_detail(STORY_ID) is None
    finally:
        await server.close()

    assert len(fake.registers) == 1
    assert len(fake.details) == 1
    assert douyin_mobile._cached_device is not None


@pytest.mark.asyncio
async def test_oversized_detail_is_dropped_without_burning_a_device(monkeypatch):
    monkeypatch.setattr(douyin_mobile, "_DETAIL_MAX_BYTES", 32)
    fake = _FakeApp(["ok"])
    server = await _serve(monkeypatch, fake)
    try:
        assert await douyin_mobile.fetch_story_detail(STORY_ID) is None
    finally:
        await server.close()

    assert len(fake.registers) == 1
    assert len(fake.details) == 1


@pytest.mark.asyncio
async def test_network_failure_returns_none_instead_of_raising(monkeypatch):
    monkeypatch.setattr(
        douyin_mobile, "_REGISTER_URL", "http://127.0.0.1:9/service/2/device_register/"
    )
    monkeypatch.setattr(douyin_mobile, "_DETAIL_URL", "http://127.0.0.1:9/aweme/v1/aweme/detail/")

    assert await douyin_mobile.fetch_story_detail(STORY_ID) is None


@pytest.mark.asyncio
async def test_failure_log_keeps_device_ids_out(monkeypatch, caplog):
    """异常文本可能带请求 URL（含 device_id / iid），日志只留异常类型。"""

    async def _boom(_session, _proxy):
        raise RuntimeError("GET https://api.amemv.com/x?device_id=123&iid=456")

    monkeypatch.setattr(douyin_mobile, "_device", _boom)
    monkeypatch.setattr(logging.getLogger("DouyinMobile"), "propagate", True)
    with caplog.at_level("WARNING", logger="DouyinMobile"):
        assert await douyin_mobile.fetch_story_detail(STORY_ID) is None

    assert "RuntimeError" in caplog.text
    assert "device_id=123" not in caplog.text
