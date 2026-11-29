import asyncio

import pytest

from core.user_modes import post_strategy as post_strategy_module
from core.user_modes.collect_mix_strategy import CollectMixUserModeStrategy
from core.user_modes.collect_strategy import CollectUserModeStrategy
from core.user_modes.like_strategy import LikeUserModeStrategy
from core.user_modes.mix_strategy import MixUserModeStrategy
from core.user_modes.music_strategy import MusicUserModeStrategy
from core.user_modes.post_strategy import PostUserModeStrategy


class _NoopRateLimiter:
    async def acquire(self):
        return


def _make_aweme(aweme_id: str):
    return {
        "aweme_id": aweme_id,
        "create_time": 1700000000,
        "video": {"play_addr": {"url_list": ["https://example.com/video.mp4"]}},
    }


def test_like_strategy_collects_items_from_api():
    class _API:
        async def get_user_like(self, _sec_uid, max_cursor=0, count=20):
            if max_cursor > 0:
                return {"items": [], "has_more": False, "max_cursor": max_cursor}
            return {"items": [_make_aweme("111")], "has_more": False, "max_cursor": 0}

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"like": 0},
                        "increase": {"like": False},
                    }.get(key, default)
                },
            )()
            self.database = None
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = LikeUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))
    assert [item["aweme_id"] for item in items] == ["111"]


def test_like_strategy_increment_scans_all_pages_without_database_checkpoint():
    class _API:
        def __init__(self):
            self.calls = []

        async def get_user_like(self, _sec_uid, max_cursor=0, count=20):
            self.calls.append(max_cursor)
            if max_cursor == 0:
                return {
                    "items": [_make_aweme("new-1"), _make_aweme("old-1")],
                    "has_more": True,
                    "max_cursor": 1,
                }
            return {
                "items": [_make_aweme("older-1")],
                "has_more": False,
                "max_cursor": max_cursor,
            }

    class _Database:
        async def get_latest_aweme_time(self, _author_id):
            raise AssertionError("disk-based incremental mode must not query history timestamps")

        async def is_downloaded(self, aweme_id):
            raise AssertionError("disk-based incremental mode must not query download history")

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"like": 0},
                        "increase": {"like": True},
                    }.get(key, default)
                },
            )()
            self.database = _Database()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    downloader = _Downloader()
    strategy = LikeUserModeStrategy(downloader)
    items = asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))

    assert [item["aweme_id"] for item in items] == ["new-1", "old-1", "older-1"]
    assert downloader.api_client.calls == [0, 1]


def test_user_mode_media_filter_applies_before_number_limit():
    class _Downloader:
        def __init__(self):
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"like": 2},
                        "media_types": ["gallery"],
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items

        def _limit_count(self, items, mode):
            limit = self.config.get("number", {}).get(mode, 0)
            return items[:limit] if limit > 0 else items

        @staticmethod
        def _detect_media_type(item):
            return "gallery" if item.get("image_post_info") else "video"

    strategy = LikeUserModeStrategy(_Downloader())
    items = strategy.apply_filters(
        [
            _make_aweme("video-1"),
            {**_make_aweme("gallery-1"), "image_post_info": {"images": [{}]}},
            {**_make_aweme("gallery-2"), "image_post_info": {"images": [{}]}},
        ]
    )

    assert [item["aweme_id"] for item in items] == ["gallery-1", "gallery-2"]


def test_post_strategy_media_filter_count_continues_paging_after_raw_limit():
    class _API:
        def __init__(self):
            self.calls = []

        async def get_user_post(self, _sec_uid, max_cursor=0, count=20):
            self.calls.append(max_cursor)
            if max_cursor == 0:
                return {
                    "items": [
                        _make_aweme("video-1"),
                        {**_make_aweme("gallery-1"), "image_post_info": {"images": [{}]}},
                    ],
                    "has_more": True,
                    "max_cursor": 1,
                    "status_code": 0,
                }
            return {
                "items": [{**_make_aweme("gallery-2"), "image_post_info": {"images": [{}]}}],
                "has_more": False,
                "max_cursor": max_cursor,
                "status_code": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"post": 2},
                        "increase": {"post": False},
                        "media_types": ["gallery"],
                        "browser_fallback": {"enabled": False},
                    }.get(key, default)
                },
            )()
            self._progress_update_step = lambda *_args, **_kwargs: None

        def _filter_pinned_items(self, items):
            return items

        def _filter_by_time(self, items):
            return items

        def _limit_count(self, items, mode):
            limit = self.config.get("number", {}).get(mode, 0)
            return items[:limit] if limit > 0 else items

        @staticmethod
        def _detect_media_type(item):
            return "gallery" if item.get("image_post_info") else "video"

    downloader = _Downloader()
    strategy = PostUserModeStrategy(downloader)

    collected = asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))
    filtered = strategy.apply_filters(collected)

    assert [item["aweme_id"] for item in filtered] == ["gallery-1", "gallery-2"]
    assert downloader.api_client.calls == [0, 1]


def test_post_strategy_logs_each_page_response_summary(monkeypatch):
    messages = []
    monkeypatch.setattr(
        post_strategy_module.logger,
        "info",
        lambda message, *args: messages.append(message % args),
    )

    class _API:
        async def get_user_post(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [_make_aweme("one")],
                "has_more": True,
                "max_cursor": 99,
                "status_code": 0,
                "source": "api",
                "risk_flags": {"login_tip": False, "verify_page": False},
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self._progress_update_step = lambda *_args, **_kwargs: None

    strategy = PostUserModeStrategy(_Downloader())
    page = asyncio.run(
        strategy._request_post_page(
            "private-sec-uid",
            0,
            page_number=1,
            collected_count=0,
        )
    )

    assert page is not None
    joined = "\n".join(messages)
    assert "User post page response:" in joined
    assert "page=1" in joined
    assert "request_cursor=0" in joined
    assert "item_count=1" in joined
    assert "has_more=True" in joined
    assert "next_cursor=99" in joined
    assert "source=api" in joined
    assert "private-sec-uid" not in joined


def test_post_strategy_calls_browser_recover_when_pagination_restricted():
    class _API:
        async def get_user_post(self, _sec_uid, max_cursor=0, count=20):
            if max_cursor == 0:
                return {
                    "items": [_make_aweme("111")],
                    "has_more": True,
                    "max_cursor": 123,
                    "status_code": 0,
                }
            return {"items": [], "has_more": False, "max_cursor": max_cursor, "status_code": 0}

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"post": 0},
                        "increase": {"post": False},
                        "browser_fallback": {"enabled": True},
                    }.get(key, default)
                },
            )()
            self.recovered_called = False
            self._progress_update_step = lambda *_args, **_kwargs: None
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

        async def _recover_user_post_with_browser(self, sec_uid, user_info, aweme_list):
            self.recovered_called = True
            aweme_list.append(_make_aweme("222"))

    downloader = _Downloader()
    strategy = PostUserModeStrategy(downloader)
    items = asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))

    assert downloader.recovered_called is True
    assert [item["aweme_id"] for item in items] == ["111", "222"]


def test_post_strategy_calls_browser_recover_when_cursor_stalls():
    class _API:
        async def get_user_post(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [_make_aweme("333")],
                "has_more": True,
                "max_cursor": max_cursor,
                "status_code": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"post": 0},
                        "increase": {"post": False},
                        "browser_fallback": {"enabled": True},
                    }.get(key, default)
                },
            )()
            self.recovered_called = False
            self._progress_update_step = lambda *_args, **_kwargs: None
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

        async def _recover_user_post_with_browser(self, sec_uid, user_info, aweme_list):
            self.recovered_called = True
            aweme_list.append(_make_aweme("444"))

    downloader = _Downloader()
    strategy = PostUserModeStrategy(downloader)
    items = asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))

    assert downloader.recovered_called is True
    assert [item["aweme_id"] for item in items] == ["333", "444"]


def test_mix_strategy_filters_partial_aweme_items_without_metadata_inflation():
    class _API:
        async def get_user_mix(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [
                    {"aweme_id": "111"},
                    {"mix_info": {"mix_id": "mix-only-meta"}},
                ],
                "has_more": False,
                "max_cursor": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"mix": 0},
                        "increase": {"mix": False},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = MixUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))
    assert items == [{"aweme_id": "111"}]


def test_mix_strategy_expansion_does_not_apply_number_limit_early():
    class _API:
        async def get_user_mix(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [{"mix_info": {"mix_id": "mix-1"}}],
                "has_more": False,
                "max_cursor": 0,
            }

        async def get_mix_aweme(self, _mix_id, cursor=0, count=20):
            return {
                "items": [{"aweme_id": "m-1"}, {"aweme_id": "m-2"}],
                "has_more": False,
                "max_cursor": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"mix": 1},
                        "increase": {"mix": False},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = MixUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))
    assert [item["aweme_id"] for item in items] == ["m-1", "m-2"]


def test_music_strategy_filters_partial_aweme_items_without_metadata_inflation():
    class _API:
        async def get_user_music(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [
                    {"aweme_id": "222"},
                    {"music_info": {"id": "music-only-meta"}},
                ],
                "has_more": False,
                "max_cursor": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"music": 0},
                        "increase": {"music": False},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = MusicUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))
    assert items == [{"aweme_id": "222"}]


def test_music_strategy_expansion_does_not_apply_number_limit_early():
    class _API:
        async def get_user_music(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [{"music_info": {"id": "music-1"}}],
                "has_more": False,
                "max_cursor": 0,
            }

        async def get_music_aweme(self, _music_id, cursor=0, count=20):
            return {
                "items": [{"aweme_id": "mu-1"}, {"aweme_id": "mu-2"}],
                "has_more": False,
                "max_cursor": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"music": 1},
                        "increase": {"music": False},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = MusicUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))
    assert [item["aweme_id"] for item in items] == ["mu-1", "mu-2"]


def test_collect_strategy_expands_collect_folders_and_deduplicates_aweme():
    class _API:
        async def get_user_collects(self, _sec_uid, max_cursor=0, count=20):
            if max_cursor > 0:
                return {"items": [], "has_more": False, "max_cursor": max_cursor}
            return {
                "items": [
                    {"collects_id_str": "collect-1"},
                    {"collects_id_str": "collect-2"},
                ],
                "has_more": False,
                "max_cursor": 0,
            }

        async def get_collect_aweme(self, collects_id, max_cursor=0, count=20):
            assert max_cursor == 0
            if collects_id == "collect-1":
                return {
                    "items": [{"aweme_id": "c-1"}, {"aweme_id": "dup"}],
                    "has_more": False,
                    "max_cursor": 0,
                }
            return {
                "items": [{"aweme_id": "dup"}, {"aweme_id": "c-2"}],
                "has_more": False,
                "max_cursor": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"collect": 0},
                        "increase": {"collect": False},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = CollectUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("self", {"uid": "self"}))
    assert [item["aweme_id"] for item in items] == ["c-1", "dup", "c-2"]


def test_collect_strategy_expansion_does_not_apply_number_limit_or_increase_early():
    class _Database:
        async def get_latest_aweme_time(self, _author_id):
            return 1700000000

    class _API:
        async def get_user_collects(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [
                    {"collects_id_str": "collect-1"},
                    {"collects_id_str": "collect-2"},
                ],
                "has_more": False,
                "max_cursor": 0,
            }

        async def get_collect_aweme(self, collects_id, max_cursor=0, count=20):
            if collects_id == "collect-1":
                return {
                    "items": [{"aweme_id": "c-1", "create_time": 1700000001}],
                    "has_more": False,
                    "max_cursor": 0,
                }
            return {
                "items": [{"aweme_id": "c-2", "create_time": 1700000002}],
                "has_more": False,
                "max_cursor": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = _Database()
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"collect": 1},
                        "increase": {"collect": True},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = CollectUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("self", {"uid": "self"}))
    assert [item["aweme_id"] for item in items] == ["c-1", "c-2"]


def test_collect_mix_strategy_expands_collected_mix_items():
    class _API:
        async def get_user_collect_mix(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [
                    {"mix_info": {"mix_id": "mix-1"}},
                    {"mix_id": "mix-2"},
                ],
                "has_more": False,
                "max_cursor": 0,
            }

        async def get_mix_aweme(self, mix_id, cursor=0, count=20):
            if mix_id == "mix-1":
                return {
                    "items": [{"aweme_id": "mix-aweme-1"}],
                    "has_more": False,
                    "max_cursor": 0,
                }
            return {
                "items": [{"aweme_id": "mix-aweme-2"}],
                "has_more": False,
                "max_cursor": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"collectmix": 0},
                        "increase": {"collectmix": False},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = CollectMixUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("self", {"uid": "self"}))
    assert [item["aweme_id"] for item in items] == ["mix-aweme-1", "mix-aweme-2"]


def test_collect_mix_strategy_keeps_direct_aweme_items_and_expands_remaining_metadata():
    class _API:
        async def get_user_collect_mix(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [
                    {"aweme_id": "mix-preview-1"},
                    {"mix_info": {"mix_id": "mix-1"}},
                ],
                "has_more": False,
                "max_cursor": 0,
            }

        async def get_mix_aweme(self, mix_id, cursor=0, count=20):
            assert mix_id == "mix-1"
            return {
                "items": [{"aweme_id": "mix-aweme-1"}],
                "has_more": False,
                "max_cursor": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"collectmix": 0},
                        "increase": {"collectmix": False},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = CollectMixUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("self", {"uid": "self"}))
    assert [item["aweme_id"] for item in items] == ["mix-preview-1", "mix-aweme-1"]


def test_collect_mix_strategy_expansion_does_not_apply_number_limit_or_increase_early():
    class _Database:
        async def get_latest_aweme_time(self, _author_id):
            return 1700000000

    class _API:
        async def get_user_collect_mix(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [
                    {"mix_info": {"mix_id": "mix-1"}},
                    {"mix_info": {"mix_id": "mix-2"}},
                ],
                "has_more": False,
                "max_cursor": 0,
            }

        async def get_mix_aweme(self, mix_id, cursor=0, count=20):
            if mix_id == "mix-1":
                return {
                    "items": [{"aweme_id": "mix-aweme-1", "create_time": 1700000001}],
                    "has_more": False,
                    "max_cursor": 0,
                }
            return {
                "items": [{"aweme_id": "mix-aweme-2", "create_time": 1700000002}],
                "has_more": False,
                "max_cursor": 0,
            }

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = _Database()
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"collectmix": 1},
                        "increase": {"collectmix": True},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = CollectMixUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("self", {"uid": "self"}))
    assert [item["aweme_id"] for item in items] == ["mix-aweme-1", "mix-aweme-2"]


def test_collect_strategy_extract_collects_id_prefers_string_id_over_lossy_int():
    """``collects_id`` arrives as int64 and is rounded once JSON passes
    through the Electron page bridge; ``collects_id_str`` keeps every digit."""
    extract = CollectUserModeStrategy._extract_collects_id
    assert (
        extract({"collects_id": 7288947735614046000, "collects_id_str": "7288947735614046258"})
        == "7288947735614046258"
    )
    assert (
        extract(
            {
                "collects_info": {
                    "collects_id": 7288947735614046000,
                    "collects_id_str": "7288947735614046258",
                }
            }
        )
        == "7288947735614046258"
    )
    # Numeric-only payloads still work.
    assert extract({"collects_id": 123}) == "123"
    assert extract({"collects_info": {"collects_id": 456}}) == "456"
    assert extract({}) == ""
    assert extract(None) == ""


def _mix_expansion_downloader(get_mix_aweme):
    class _API:
        async def get_user_mix(self, _sec_uid, max_cursor=0, count=20):
            return {
                "items": [{"mix_info": {"mix_id": "mix-1"}}],
                "has_more": False,
                "max_cursor": 0,
            }

    _API.get_mix_aweme = get_mix_aweme

    class _Downloader:
        def __init__(self):
            self.api_client = _API()
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"mix": 0},
                        "increase": {"mix": False},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    return _Downloader()


def test_mix_expansion_surfaces_bridge_transport_failure_as_page_failure():
    """``get_mix_aweme`` 走 page bridge 后可能直接抛传输异常(TIMEOUT 等)。
    以前被 ``except Exception: break`` 吞成「合集没有作品」→ 任务成功 0 项；
    现在必须按硬失败上抛,和空页判定同档。"""
    import pytest

    from core.user_modes.base_strategy import PageRequestFailedError

    async def _get_mix_aweme(self, _mix_id, cursor=0, count=20):
        raise RuntimeError("page bridge TIMEOUT: in-page fetch timed out")

    strategy = MixUserModeStrategy(_mix_expansion_downloader(_get_mix_aweme))
    with pytest.raises(PageRequestFailedError, match="mix-1 第 1 页请求失败"):
        asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))


def test_mix_expansion_lets_login_required_propagate():
    """bridge 的 NOT_LOGGED_IN 映射成 ``LoginRequiredError``,上层靠它判定
    Cookie 失效;不能被包装成普通页失败。"""
    import pytest

    from core.api_client import LoginRequiredError

    async def _get_mix_aweme(self, _mix_id, cursor=0, count=20):
        raise LoginRequiredError(0, "page bridge: not logged in", "/aweme/v1/web/mix/aweme/")

    strategy = MixUserModeStrategy(_mix_expansion_downloader(_get_mix_aweme))
    with pytest.raises(LoginRequiredError):
        asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))


class _BridgeTransportError(Exception):
    """鸭子类型的 page bridge 传输失败(真实类型 ``core.page_bridge.PageBridgeError``)。"""

    def __init__(self, code):
        super().__init__(f"page bridge {code}")
        self.page_bridge_code = code


def test_mix_list_walk_folds_bridge_transport_failure_into_page_failure():
    """``mix/list`` 在 2026-09-14 进了 Argus 名单、改走 bridge。列表主循环遇到
    bridge TIMEOUT 要与 aiohttp 403 的空 raw 同档,抛 ``PageRequestFailedError``
    交给 ``UserDownloader`` 按模式兜底,不能让原始异常把整个主页任务打成 0 计数。"""
    import pytest

    from core.user_modes.base_strategy import PageRequestFailedError

    async def _unused(self, _mix_id, cursor=0, count=20):
        raise AssertionError("expansion must not run when the list walk failed")

    downloader = _mix_expansion_downloader(_unused)

    async def _get_user_mix(_sec_uid, max_cursor=0, count=20):
        raise _BridgeTransportError("TIMEOUT")

    downloader.api_client.get_user_mix = _get_user_mix
    strategy = MixUserModeStrategy(downloader)
    with pytest.raises(PageRequestFailedError, match="第 1 页请求失败"):
        asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))


def test_mix_list_walk_lets_login_required_propagate():
    import pytest

    from core.api_client import LoginRequiredError

    async def _unused(self, _mix_id, cursor=0, count=20):
        raise AssertionError("expansion must not run when the list walk failed")

    downloader = _mix_expansion_downloader(_unused)

    async def _get_user_mix(_sec_uid, max_cursor=0, count=20):
        raise LoginRequiredError(0, "page bridge: not logged in", "/aweme/v1/web/mix/list/")

    downloader.api_client.get_user_mix = _get_user_mix
    strategy = MixUserModeStrategy(downloader)
    with pytest.raises(LoginRequiredError):
        asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))


@pytest.mark.parametrize(
    ("error", "folded"),
    [
        (_BridgeTransportError("TIMEOUT"), True),
        (_BridgeTransportError("PAGE_LOAD_FAILED"), True),
        # bridge 服务没起来是确定性故障,折成「请求失败」只会误导用户去重试 / 重新登录。
        (_BridgeTransportError("UNAVAILABLE"), False),
        # 非 bridge 异常(CLI 永远只有这类)行为不变。
        (RuntimeError("boom"), False),
    ],
)
def test_fetch_page_folding_bridge_failure_only_folds_transient_bridge_errors(error, folded):
    from core.user_modes.base_strategy import fetch_page_folding_bridge_failure

    async def _fetcher(*_args, **_kwargs):
        raise error

    if folded:
        assert asyncio.run(fetch_page_folding_bridge_failure(_fetcher, "sec", 0, 20)) == {}
    else:
        with pytest.raises(type(error)):
            asyncio.run(fetch_page_folding_bridge_failure(_fetcher, "sec", 0, 20))


# ---------------------------------------------------------------------------
# 失败页带出原因:确定性拒绝 / bridge 传输失败的文案不能再叫用户「稍后重试或重新登录」
# ---------------------------------------------------------------------------


def test_folded_bridge_failure_carries_the_bridge_code():
    from core.api_client import FailedPayload
    from core.user_modes.base_strategy import fetch_page_folding_bridge_failure

    async def _fetcher(*_args, **_kwargs):
        raise _BridgeTransportError("PAGE_LOAD_FAILED")

    folded = asyncio.run(fetch_page_folding_bridge_failure(_fetcher, "sec", 0, 20))

    assert isinstance(folded, FailedPayload)
    assert folded.kind == FailedPayload.BRIDGE_ERROR
    assert folded.detail == "PAGE_LOAD_FAILED"


def _rejected_mix_list_downloader(*, via_bridge, **signing):
    from core.api_client import DouyinAPIClient, FailedPayload

    async def _unused(self, _mix_id, cursor=0, count=20):
        raise AssertionError("expansion must not run when the list walk failed")

    downloader = _mix_expansion_downloader(_unused)

    async def _get_user_mix(_sec_uid, max_cursor=0, count=20):
        failure = FailedPayload(
            FailedPayload.REJECTED,
            status=403,
            detail="Blocked by ArgusSecurityPlugin Uifid Not Found",
            via_bridge=via_bridge,
            **signing,
        )
        return DouyinAPIClient._normalize_paged_response(failure, item_keys=["mix_infos"])

    downloader.api_client.get_user_mix = _get_user_mix
    return downloader


def test_mix_list_rejection_names_the_rejection_instead_of_rate_limit():
    from core.user_modes.base_strategy import PageRequestFailedError

    strategy = MixUserModeStrategy(_rejected_mix_list_downloader(via_bridge=True))
    with pytest.raises(PageRequestFailedError) as info:
        asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))

    message = str(info.value)
    assert "合集列表 第 1 页被抖音拒绝" in message
    assert "HTTP 403" in message
    assert "可能被限流" not in message and "重新登录" not in message


def _direct_rejection_message(**signing):
    from core.user_modes.base_strategy import PageRequestFailedError

    strategy = MixUserModeStrategy(_rejected_mix_list_downloader(via_bridge=False, **signing))
    with pytest.raises(PageRequestFailedError) as info:
        asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))
    return str(info.value)


def test_direct_argus_rejection_says_retry_and_relogin_are_useless():
    """没走签名的端点被门禁（桌面版直连，或刚进门禁名单）：body 同样是 Uifid Not Found，
    但换 cookie 也没用，不能叫用户重新登录。"""
    message = _direct_rejection_message()
    assert "重试或重新登录都无效" in message and "当前运行方式不支持" in message


def test_direct_argus_rejection_without_uifid_asks_to_log_in_again():
    """门禁端点直连（CLI）但 cookie 没有可用的 UIFID：请求没签上名，重新登录就能过。"""
    message = _direct_rejection_message(uifid_missing=True)
    assert "UIFID" in message and "重新登录后再试" in message
    assert "都无效" not in message


def test_direct_argus_rejection_of_the_signature_says_an_update_is_needed():
    """签了名仍被拒：盐或算法变了，换 cookie 也没用。"""
    message = _direct_rejection_message(websign_rejected=True)
    assert "重试或重新登录都无效" in message and "需要更新程序" in message


def test_mix_list_bridge_transport_failure_names_the_bridge_code():
    from core.user_modes.base_strategy import PageRequestFailedError

    async def _unused(self, _mix_id, cursor=0, count=20):
        raise AssertionError("expansion must not run when the list walk failed")

    downloader = _mix_expansion_downloader(_unused)

    async def _get_user_mix(_sec_uid, max_cursor=0, count=20):
        raise _BridgeTransportError("TIMEOUT")

    downloader.api_client.get_user_mix = _get_user_mix
    strategy = MixUserModeStrategy(downloader)
    with pytest.raises(PageRequestFailedError) as info:
        asyncio.run(strategy.collect_items("sec_uid_x", {"uid": "uid-1"}))

    message = str(info.value)
    assert "TIMEOUT" in message
    assert "可能被限流" not in message and "重新登录" not in message


def _series_only_client(monkeypatch, fetched_mix_ids):
    """真实 ``DouyinAPIClient``：mix/list 空、合集全在 series/list（橙子说漫形态）。"""

    from core.api_client import DouyinAPIClient

    client = DouyinAPIClient({"msToken": "t"})

    async def _fake_request_json(path, params, suppress_error=False, **_kwargs):
        if path == "/aweme/v1/web/mix/list/":
            return {"status_code": 0, "mix_infos": None, "has_more": 0, "cursor": 0}
        if path == "/aweme/v1/web/series/list/":
            return {
                "status_code": 0,
                "series_infos": [
                    {
                        "series_id": "7678767724759091209",
                        "series_name": "山海小司命",
                        "stats": {"updated_to_episode": 11},
                    }
                ],
                "has_more": 0,
                "cursor": 0,
            }
        raise AssertionError(f"unexpected path {path}")

    async def _fake_get_mix_aweme(mix_id, cursor=0, count=20):  # noqa: ARG001
        fetched_mix_ids.append(mix_id)
        return {"items": [_make_aweme("A1")], "has_more": False, "max_cursor": 0, "raw": {"x": 1}}

    monkeypatch.setattr(client, "_request_json", _fake_request_json)
    client.get_mix_aweme = _fake_get_mix_aweme
    return client


def test_mix_mode_downloads_series_sourced_compilations(monkeypatch):
    """合集下载模式端到端：series 来源的合集也要被展开成作品。"""

    fetched: list[str] = []
    client = _series_only_client(monkeypatch, fetched)

    class _Downloader:
        def __init__(self):
            self.api_client = client
            self.rate_limiter = _NoopRateLimiter()
            self.database = None
            self.config = type(
                "Cfg",
                (),
                {
                    "get": lambda _self, key, default=None: {
                        "number": {"mix": 0},
                        "increase": {"mix": False},
                    }.get(key, default)
                },
            )()
            self._filter_by_time = lambda items: items
            self._limit_count = lambda items, _mode: items

    strategy = MixUserModeStrategy(_Downloader())
    items = asyncio.run(strategy.collect_items("SEC_AUTHOR", {}))

    assert fetched == ["7678767724759091209"]
    assert [item["aweme_id"] for item in items] == ["A1"]
    assert strategy.incomplete_reason is None
