"""日常（Story25）作品的 App 接口详情兜底。

网页 ``aweme/detail`` 对日常作品恒回 ``filter_reason=story_25_filter``（游客和登录态
都一样，换 aid 也没用，2026-11-28 实测），只有 App 接口给详情。这里匿名注册一台
设备，再用 X-Gorgon 签名请求 App 的作品详情。

- 只在网页端明确回 ``story_25_filter`` 时由 ``DouyinAPIClient.get_video_detail`` 调用。
- 用独立的无 cookie 会话：用户的网页登录 cookie 不会发到 App 接口的域名。
- 任何失败都回 ``None``、不抛异常；协议变了最坏是日常仍下不了，与改动前一样。
- 设备按进程缓存，懒注册；详情回空 body（请求被拒）时换一台重试一次。
"""

from __future__ import annotations

import binascii
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode

import aiohttp
from yarl import URL

from utils.logger import setup_logger
from utils.xgorgon import x_gorgon

logger = setup_logger("DouyinMobile")

STORY_FILTER_REASON = "story_25_filter"

_REGISTER_URL = "https://log.snssdk.com/service/2/device_register/"
_DETAIL_URL = "https://api.amemv.com/aweme/v1/aweme/detail/"
# 单个请求的总时限。预览卡片整体只有 10 秒，网页详情已经用掉约 1 秒。
_REQUEST_TIMEOUT_SECONDS = 5
# 详情回空 body = 请求被拒（签名或设备），换一台再试一次；内容本身不可见时不重试。
_MAX_DEVICE_ATTEMPTS = 2
# 响应 body 的读取上限（解压后）。2026-11-28 实测注册约 1.6 KB、普通作品详情约 72 KB。
_REGISTER_MAX_BYTES = 64 * 1024
_DETAIL_MAX_BYTES = 4 * 1024 * 1024
_HTTP_OK = 200
_MILLIS_PER_SECOND = 1000
_OPENUDID_BYTES = 8

_APP_ID = 1128
_APP_VERSION_CODE = 390500
_APP_VERSION_NAME = "39.5.0"
_CHANNEL = "wandoujia_aweme"
_OS_VERSION = "13"
_OS_API = 33
_DEVICE_MODEL = "Pixel 6"
_DEVICE_BRAND = "google"
_DPI = 420
_USER_AGENT = (
    f"com.ss.android.ugc.aweme/{_APP_VERSION_CODE} (Linux; U; Android {_OS_VERSION}; zh_CN; "
    f"{_DEVICE_MODEL}; Build/TQ3A.230805.001; Cronet/TTNetVersion:6b6f6e6e 2024-04-10 "
    "QuicVersion:47946d2a 2024-03-28)"
)
_APP_QUERY = {
    "aid": str(_APP_ID),
    "app_name": "aweme",
    "version_code": str(_APP_VERSION_CODE),
    "version_name": _APP_VERSION_NAME,
    "device_platform": "android",
    "os": "android",
    "os_version": _OS_VERSION,
    "ssmix": "a",
    "language": "zh",
    "channel": _CHANNEL,
    "device_type": _DEVICE_MODEL,
    "device_brand": _DEVICE_BRAND,
    "resolution": "1080*2400",
    "dpi": str(_DPI),
    "host_abi": "arm64-v8a",
    "manifest_version_code": str(_APP_VERSION_CODE),
    "update_version_code": str(_APP_VERSION_CODE),
    "ac": "wifi",
    "app_type": "normal",
}
_SDK_HEADERS = {"sdk-version": "2", "passport-sdk-version": "203226"}


@dataclass(frozen=True)
class MobileDevice:
    device_id: str
    install_id: str
    cdid: str
    openudid: str


_cached_device: Optional[MobileDevice] = None


def reset_device_cache() -> None:
    global _cached_device
    _cached_device = None


def _timestamps() -> Tuple[int, str]:
    now = time.time()
    return int(now), str(int(now * _MILLIS_PER_SECOND))


def _signed_headers(query: str, khronos: int, body: str = "") -> Dict[str, str]:
    headers = {
        "User-Agent": _USER_AGENT,
        "X-Gorgon": x_gorgon(query, khronos, body=body),
        "X-Khronos": str(khronos),
        **_SDK_HEADERS,
    }
    if body:
        headers["Content-Type"] = "application/json; charset=utf-8"
        headers["X-SS-STUB"] = hashlib.md5(body.encode("utf-8")).hexdigest().upper()
    return headers


def _exact_url(base: str, query: str) -> URL:
    """X-Gorgon 签的是查询串的原始字节。yarl 默认会重新编码（把 %2A 还原成 *），
    服务器验签对不上就回 200 + 空 body，所以必须原样发送。"""
    return URL(f"{base}?{query}", encoded=True)


async def _read_capped(response: aiohttp.ClientResponse, limit: int) -> Optional[bytes]:
    """读完 body；超过 ``limit`` 字节就放弃并回 None，异常大的响应不进内存。"""
    received = bytearray()
    while True:
        chunk = await response.content.read(limit + 1 - len(received))
        if not chunk:
            return bytes(received)
        received.extend(chunk)
        if len(received) > limit:
            return None


def _json_object(body: Optional[bytes]) -> Optional[Dict[str, Any]]:
    if not body:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _register_body(cdid: str, openudid: str, khronos: int) -> str:
    header = {
        "display_name": "抖音",
        "aid": _APP_ID,
        "channel": _CHANNEL,
        "package": "com.ss.android.ugc.aweme",
        "app_version": _APP_VERSION_NAME,
        "version_code": _APP_VERSION_CODE,
        "manifest_version_code": _APP_VERSION_CODE,
        "update_version_code": _APP_VERSION_CODE,
        "os": "Android",
        "os_version": _OS_VERSION,
        "os_api": _OS_API,
        "device_model": _DEVICE_MODEL,
        "device_brand": _DEVICE_BRAND,
        "cpu_abi": "arm64-v8a",
        "density_dpi": _DPI,
        "resolution": "1080x2400",
        "language": "zh",
        "region": "CN",
        "tz_name": "Asia/Shanghai",
        "cdid": cdid,
        "openudid": openudid,
        "clientudid": str(uuid.uuid4()),
        "req_id": str(uuid.uuid4()),
    }
    payload = {"magic_tag": "ss_app_log", "header": header, "_gen_time": khronos}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


async def _register_device(session: aiohttp.ClientSession, proxy: str) -> Optional[MobileDevice]:
    cdid = str(uuid.uuid4())
    openudid = binascii.hexlify(os.urandom(_OPENUDID_BYTES)).decode("ascii")
    khronos, rticket = _timestamps()
    query = urlencode(
        {
            **_APP_QUERY,
            "cpu_support64": "true",
            "cdid": cdid,
            "openudid": openudid,
            "ts": str(khronos),
            "_rticket": rticket,
        }
    )
    body = _register_body(cdid, openudid, khronos)
    # 不跟随跳转：跨域 307/308 会把带设备标识的请求体再发给别的主机。
    async with session.post(
        _exact_url(_REGISTER_URL, query),
        data=body.encode("utf-8"),
        headers=_signed_headers(query, khronos, body),
        proxy=proxy or None,
        allow_redirects=False,
    ) as response:
        status = response.status
        raw = await _read_capped(response, _REGISTER_MAX_BYTES) if status == _HTTP_OK else None
    data = _json_object(raw) or {}
    device_id = str(data.get("device_id_str") or "")
    install_id = str(data.get("install_id_str") or "")
    if not device_id.strip("0") or not install_id.strip("0"):
        logger.warning("Story fallback: device_register returned no ids (status=%s)", status)
        return None
    logger.info("Story fallback: registered an anonymous app device")
    return MobileDevice(device_id, install_id, cdid, openudid)


async def _device(session: aiohttp.ClientSession, proxy: str) -> Optional[MobileDevice]:
    global _cached_device
    if _cached_device is None:
        _cached_device = await _register_device(session, proxy)
    return _cached_device


def _evict(device: MobileDevice) -> None:
    global _cached_device
    if _cached_device == device:
        _cached_device = None


async def _request_detail(
    session: aiohttp.ClientSession, device: MobileDevice, aweme_id: str, proxy: str
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """返回 (详情, 设备是否还能用)。200 却回空 body / 非 JSON 视为请求被拒，换设备重试；
    非 200（限流、服务端错误、跳转）不是设备被拒的证据，不换设备。"""
    khronos, rticket = _timestamps()
    query = urlencode(
        {
            **_APP_QUERY,
            "aweme_id": aweme_id,
            "is_guest_mode": "0",
            "minor_status": "0",
            "device_id": device.device_id,
            "iid": device.install_id,
            "cdid": device.cdid,
            "openudid": device.openudid,
            "ts": str(khronos),
            "_rticket": rticket,
        }
    )
    # 不跟随跳转：别的主机给的「详情」不可信。
    async with session.get(
        _exact_url(_DETAIL_URL, query),
        headers=_signed_headers(query, khronos),
        proxy=proxy or None,
        allow_redirects=False,
    ) as response:
        status = response.status
        if status != _HTTP_OK:
            logger.warning("Story fallback: app detail HTTP %s", status)
            return None, True
        body = await _read_capped(response, _DETAIL_MAX_BYTES)
    if body is None:
        logger.warning("Story fallback: app detail body exceeds %d bytes", _DETAIL_MAX_BYTES)
        return None, True
    data = _json_object(body)
    if data is None:
        logger.warning("Story fallback: app detail returned an empty body")
        return None, False
    detail = data.get("aweme_detail")
    if data.get("status_code") or not isinstance(detail, dict):
        logger.info(
            "Story fallback: app detail unavailable status_code=%s", data.get("status_code")
        )
        return None, True
    if str(detail.get("aweme_id") or "") != str(aweme_id):
        logger.warning("Story fallback: app detail returned a different aweme")
        return None, True
    return detail, True


async def fetch_story_detail(aweme_id: str, *, proxy: str = "") -> Optional[Dict[str, Any]]:
    """取日常作品的 App 详情；失败回 None，从不抛异常。"""
    timeout = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_SECONDS)
    try:
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(), timeout=timeout
        ) as session:
            for _attempt in range(_MAX_DEVICE_ATTEMPTS):
                device = await _device(session, proxy)
                if device is None:
                    return None
                detail, device_ok = await _request_detail(session, device, aweme_id, proxy)
                if detail is not None or device_ok:
                    return detail
                _evict(device)
    except Exception as exc:  # 兜底路径：网络 / 协议任何异常都不能打断主流程
        # 只记异常类型：异常文本可能带原始请求 URL，里面有设备标识（device_id / iid 等）。
        logger.warning("Story fallback failed for aweme %s: %s", aweme_id, type(exc).__name__)
    return None
