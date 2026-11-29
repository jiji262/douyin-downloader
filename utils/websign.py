"""抖音网页 ArgusSecurityPlugin 门禁要的 ``x-secsdk-web-signature``，纯 Python 版。

桌面版的门禁端点走 page bridge，由页面 SDK 自己补签名；没有 bridge（CLI）时，
``DouyinAPIClient`` 的直连请求用这里补。2026-11-28 用登录态 cookie 实测：
签名接在查询串最后、``uifid`` 放请求头才会放行，只放一边都会 403；
``x-secsdk-web-expire`` 头不需要，也不用清洗 cookie。

签名 = md5(``{uifid}_{timestamp}_{盐}_{签名前的完整查询串}``)。盐取自页面
secsdk-strategy 的字符串表（出处 Evil0ctal/Douyin_TikTok_Download_API d9f7188），
随时可能被轮换；轮换后直连会回到 403，与没有这个模块时一样。
"""

from __future__ import annotations

import hashlib
import time
from typing import Mapping, Optional
from urllib.parse import quote

SECSDK_SALT = "A96D855A08C0A9707F8BEF0D9A527E4E"
# 页面 SDK 用 UIFID_TEMP；部分导出的 cookie 只有 UIFID。
UIFID_COOKIE_KEYS = ("UIFID_TEMP", "UIFID")
# verifyFp / fp 都取这个 cookie，与页面里的取值一致。
VERIFY_FP_COOKIE_KEY = "s_v_web_id"
SIGNATURE_PARAM = "x-secsdk-web-signature"


def uifid_from_cookies(cookies: Mapping[str, str]) -> str:
    for key in UIFID_COOKIE_KEYS:
        value = str(cookies.get(key) or "").strip()
        if value:
            return value
    return ""


def web_signature(uifid: str, timestamp: str, query: str) -> str:
    raw = f"{uifid}_{timestamp}_{SECSDK_SALT}_{query}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def sign_web_url(
    url: str,
    *,
    uifid: str,
    verify_fp: str = "",
    timestamp: Optional[int] = None,
) -> str:
    """给已带 a_bogus 的完整 URL 补 verifyFp / fp / timestamp，签名接在最后。

    签名覆盖签名参数之前的整段查询串，所以调用方必须原样发送返回的 URL
    （aiohttp 要用 ``yarl.URL(..., encoded=True)``，否则可能被重新转义）。
    """
    ts = str(int(time.time()) if timestamp is None else timestamp)
    extra = []
    if verify_fp:
        fp = quote(verify_fp, safe="")
        extra += [f"verifyFp={fp}", f"fp={fp}"]
    extra.append(f"timestamp={ts}")
    signed = f"{url}&{'&'.join(extra)}"
    query = signed.split("?", 1)[1]
    return f"{signed}&{SIGNATURE_PARAM}={web_signature(uifid, ts, query)}"
