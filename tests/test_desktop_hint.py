"""CLI 做不到、Douzy 桌面版能做到时的提示：平台识别与「一次运行只提一次桌面版」。"""

import pytest

from cli.desktop_hint import DesktopHints, other_platform

TIKTOK_FIRST = (
    "这是 TikTok 链接，本工具只支持抖音。"
    "Douzy 桌面版可以保存 TikTok、YouTube、Telegram 和 X 的内容：https://godouzy.com/#get"
)
SIGNATURE_FIRST = (
    "抖音改了请求签名校验，命令行版暂时下不了这类内容。"
    "Douzy 桌面版用另一种方式签名，可以试试：https://godouzy.com/#get"
)


@pytest.mark.parametrize(
    ("text", "platform"),
    [
        ("https://www.tiktok.com/@bob/video/7300000000000000000", "TikTok"),
        ("https://vm.tiktok.com/ZMabc/", "TikTok"),
        ("www.tiktok.com/@bob/video/1", "TikTok"),
        ("HTTPS://WWW.TIKTOK.COM/@bob", "TikTok"),
        ("看看这个 https://vt.tiktok.com/ZSabc/ 复制打开", "TikTok"),
        ("https://www.youtube.com/watch?v=abc", "YouTube"),
        ("https://m.youtube.com/shorts/abc", "YouTube"),
        ("https://youtu.be/abc", "YouTube"),
        ("https://x.com/someone/status/1", "X"),
        ("https://mobile.twitter.com/someone/status/1", "X"),
        ("https://twitter.com/someone", "X"),
        ("https://t.me/channel/12", "Telegram"),
        ("https://telegram.me/channel", "Telegram"),
    ],
)
def test_other_platform_recognises_the_desktop_platforms(text, platform):
    assert other_platform(text) == platform


@pytest.mark.parametrize(
    "text",
    [
        # 只比 host：子串、仿冒域名、userinfo 里的域名都不算
        "https://www.netflix.com/title/1",
        "https://x.com.evil.com/a/status/1",
        "https://tiktok.com.evil.com/@bob",
        "https://tiktok.com@evil.example/",
        "https://example.com/youtube.com/watch",
        "https://sub.t.me/channel/1",
        "https://www.douyin.com/video/7300000000000000000",
        "https://example.com/video/1",
        "not a url at all",
        "",
        "https://[bad",
    ],
)
def test_other_platform_ignores_everything_else(text):
    assert other_platform(text) is None


def test_desktop_is_mentioned_once_per_run():
    hints = DesktopHints()

    assert hints.other_platform("TikTok") == TIKTOK_FIRST
    assert hints.other_platform("X") == "这是 X 链接，本工具只支持抖音。"
    assert hints.signature_rejected() == "抖音改了请求签名校验，命令行版暂时下不了这类内容。"
    assert hints.signature_rejected() is None


def test_signature_hint_comes_with_the_desktop_when_it_is_the_first():
    hints = DesktopHints()

    assert hints.signature_rejected() == SIGNATURE_FIRST
    assert hints.signature_rejected() is None
    assert hints.other_platform("YouTube") == "这是 YouTube 链接，本工具只支持抖音。"
