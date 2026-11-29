"""本工具做不到、Douzy 桌面版能做到时给用户的提示。CLI 专属，不进与桌面版共享的代码。

一次运行共用一个 ``DesktopHints``：桌面版最多提一次，之后同类情况只说事实。
"""

import re
from typing import Optional
from urllib.parse import urlsplit

DESKTOP_DOWNLOAD_URL = "https://godouzy.com/#get"

# 与桌面版 core/platform.py 的判定一致：TikTok、YouTube 认域名及其子域，Telegram 和 X
# 只认这几个 host。只比 host，不做子串匹配，否则 netflix.com 也会被认成 x.com。
_SUFFIX_HOSTS = (
    ("tiktok.com", "TikTok"),
    ("youtube.com", "YouTube"),
    ("youtu.be", "YouTube"),
)
_EXACT_HOSTS = {
    "t.me": "Telegram",
    "telegram.me": "Telegram",
    "x.com": "X",
    "www.x.com": "X",
    "mobile.x.com": "X",
    "twitter.com": "X",
    "www.twitter.com": "X",
    "mobile.twitter.com": "X",
}
_URL_IN_TEXT = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_DEFAULT_SCHEME = "https://"

_OTHER_PLATFORM = "这是 {platform} 链接，本工具只支持抖音。"
_OTHER_PLATFORM_DESKTOP = (
    "Douzy 桌面版可以保存 TikTok、YouTube、Telegram 和 X 的内容：" + DESKTOP_DOWNLOAD_URL
)
_SIGNATURE_REJECTED = "抖音改了请求签名校验，命令行版暂时下不了这类内容。"
_SIGNATURE_REJECTED_DESKTOP = "Douzy 桌面版用另一种方式签名，可以试试：" + DESKTOP_DOWNLOAD_URL


def other_platform(text: str) -> Optional[str]:
    """链接（或含链接的分享文案）属于 TikTok、YouTube、X、Telegram 时返回平台名。"""
    host = _host_of(text)
    for domain, name in _SUFFIX_HOSTS:
        if host == domain or host.endswith("." + domain):
            return name
    return _EXACT_HOSTS.get(host)


def _host_of(text: str) -> str:
    candidate = (text or "").strip()
    match = _URL_IN_TEXT.search(candidate)
    if match:
        candidate = match.group(0)
    elif "://" not in candidate:
        candidate = _DEFAULT_SCHEME + candidate
    try:
        return (urlsplit(candidate).hostname or "").lower()
    except ValueError:
        return ""


class DesktopHints:
    """签名失效的提示每次运行只给一次；桌面版只在第一条提示里出现。"""

    def __init__(self) -> None:
        self._desktop_shown = False
        self._signature_shown = False

    def other_platform(self, platform: str) -> str:
        fact = _OTHER_PLATFORM.format(platform=platform)
        return self._with_desktop(fact, _OTHER_PLATFORM_DESKTOP)

    def signature_rejected(self) -> Optional[str]:
        if self._signature_shown:
            return None
        self._signature_shown = True
        return self._with_desktop(_SIGNATURE_REJECTED, _SIGNATURE_REJECTED_DESKTOP)

    def _with_desktop(self, fact: str, desktop: str) -> str:
        if self._desktop_shown:
            return fact
        self._desktop_shown = True
        return fact + desktop
