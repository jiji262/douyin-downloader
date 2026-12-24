"""同一天同名的抖音作品应分别落盘，重跑仍按作品去重。"""

import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from config import ConfigLoader
from control import QueueManager
from core.api_client import DouyinAPIClient
from core.user_downloader import UserDownloader
from storage import FileManager

FIRST = "7514233556677889900"
SECOND = "7514233556677889901"
PUBLISHED = int(datetime(2026, 12, 24, 12).timestamp())
STEM = "2026-12-24_日常"


def _video(aid, title="日常"):
    return {
        "aweme_id": aid,
        "desc": title,
        "author": {"nickname": "作者"},
        "create_time": PUBLISHED,
        "video": {"play_addr": {"url_list": [f"https://example.test/{aid}"]}},
    }


async def _write_media(url, target, _session, **_options):
    await asyncio.sleep(0)
    target.write_bytes(url.rsplit("/", 1)[-1].encode())
    return target


def _downloader(root, *, workers=1, increment=True, **options):
    config = ConfigLoader()
    config.update(
        path=str(root),
        filename_template="{date}_{title}",
        folderstyle=False,
        increase={"post": increment},
        json=True,
    )
    config.update(**options)
    api = DouyinAPIClient({})
    api.get_session = AsyncMock(return_value=object())
    files = FileManager(str(root))
    files.download_file = AsyncMock(side_effect=_write_media)
    return UserDownloader(config, api, files, None, queue_manager=QueueManager(max_workers=workers))


async def _posts(downloader, *items):
    return await downloader._download_mode_items("post", list(items), "作者")


def _manifest(root):
    lines = (root / "download_manifest.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


async def test_same_day_same_title_saves_both_and_rerun_skips_both(tmp_path):
    items = [_video(FIRST), _video(SECOND)]
    result = await _posts(_downloader(tmp_path), *items)
    assert (result.success, result.skipped, result.failed) == (2, 0, 0)

    directory = tmp_path / "作者" / "post"
    for aid, name in [(FIRST, STEM), (SECOND, f"{STEM}_{SECOND}")]:
        assert (directory / f"{name}.mp4").read_bytes() == aid.encode()
        data = json.loads((directory / f"{name}_data.json").read_text(encoding="utf-8"))
        assert data["aweme_id"] == aid

    again = await _posts(_downloader(tmp_path), *reversed(items))
    assert (again.success, again.skipped) == (0, 2)
    assert len(_manifest(tmp_path)) == 2


@pytest.mark.parametrize("increment", [True, False])
async def test_later_job_keeps_first_works_files(tmp_path, increment):
    await _posts(_downloader(tmp_path), _video(FIRST))
    result = await _posts(_downloader(tmp_path, increment=increment), _video(SECOND))
    assert result.success == 1
    directory = tmp_path / "作者" / "post"
    assert (directory / f"{STEM}.mp4").read_bytes() == FIRST.encode()
    assert (directory / f"{STEM}_{SECOND}.mp4").read_bytes() == SECOND.encode()


@pytest.mark.parametrize("increment", [True, False])
async def test_concurrent_same_title_claims_separate_paths(tmp_path, increment):
    ready = asyncio.Event()
    downloader = _downloader(tmp_path, workers=2, increment=increment)

    async def overlap(url, target, session, **kwargs):
        if downloader.file_manager.download_file.await_count == 2:
            ready.set()
        await asyncio.wait_for(ready.wait(), timeout=3)
        return await _write_media(url, target, session, **kwargs)

    downloader.file_manager.download_file.side_effect = overlap
    result = await _posts(downloader, _video(FIRST), _video(SECOND))
    assert result.success == 2
    files = list(tmp_path.rglob("*.mp4"))
    assert {path.read_bytes() for path in files} == {FIRST.encode(), SECOND.encode()}
    for row in _manifest(tmp_path):
        path = tmp_path / row["file_paths"][0]
        assert path.read_bytes() == row["aweme_id"].encode()


@pytest.mark.parametrize("legacy", [False, True])
async def test_one_unidentified_file_cannot_suppress_two_works(tmp_path, legacy):
    title = "长" * 100 if legacy else "日常"
    stem = ("2026-12-24_" + title)[:80]
    folder = tmp_path / "作者" / "post"
    folder.mkdir(parents=True)
    old = folder / f"{stem}.mp4"
    old.write_bytes(b"old")
    options = {"filename_template": "{date}_{title}_{id}"} if legacy else {}
    result = await _posts(
        _downloader(tmp_path, **options), _video(FIRST, title), _video(SECOND, title)
    )
    assert (result.success, result.skipped) == (1, 1)
    assert old.read_bytes() == b"old"
    assert next(folder.glob(f"*_{SECOND}.mp4")).read_bytes() == SECOND.encode()


async def test_comment_backfill_uses_disambiguated_name_even_if_original_is_gone(tmp_path):
    await _posts(_downloader(tmp_path), _video(FIRST), _video(SECOND))
    folder = tmp_path / "作者" / "post"
    (folder / f"{STEM}.mp4").unlink()
    original = folder / f"{STEM}_comments.json"
    original.write_bytes(b'{"complete":false,"comments":[]}')
    downloader = _downloader(tmp_path, comments={"enabled": True})
    downloader.api_client.get_aweme_comments = AsyncMock(
        return_value={"items": [{"cid": "1", "text": "评论"}], "has_more": False}
    )
    result = await _posts(downloader, _video(SECOND))
    assert result.success == 1
    assert original.read_bytes() == b'{"complete":false,"comments":[]}'
    comments = folder / f"{STEM}_{SECOND}_comments.json"
    assert json.loads(comments.read_text(encoding="utf-8"))["aweme_id"] == SECOND


async def test_id_suffix_already_belongs_to_a_third_work(tmp_path):
    third = "7514233556677889902"
    await _posts(_downloader(tmp_path), _video(FIRST), _video(third, f"日常_{SECOND}"))
    result = await _posts(_downloader(tmp_path), _video(SECOND))
    assert result.success == 1
    paths = list(tmp_path.rglob("*.mp4"))
    assert {path.read_bytes() for path in paths} == {
        FIRST.encode(),
        SECOND.encode(),
        third.encode(),
    }


async def test_two_jobs_with_overlapping_scans_and_staggered_writes(tmp_path):
    later = _downloader(tmp_path)
    await later._ensure_local_aweme_index()
    await _posts(_downloader(tmp_path), _video(FIRST))
    result = await _posts(later, _video(SECOND))
    assert (result.success, result.skipped) == (1, 0)
    assert {p.read_bytes() for p in tmp_path.rglob("*.mp4")} == {FIRST.encode(), SECOND.encode()}


async def test_gallery_and_live_images_use_the_same_distinct_stem(tmp_path):
    def gallery(aid):
        return {
            **_video(aid),
            "images": [
                {
                    "url_list": [f"https://example.test/{aid}.jpg"],
                    "video_play_addr": {"url_list": [f"https://example.test/{aid}.mp4"]},
                }
            ],
        }

    options = {"folderstyle": True, "folder_template": "{title}"}
    for aid in (FIRST, SECOND):
        result = await _posts(_downloader(tmp_path, **options), gallery(aid))
        assert result.success == 1
    directory = tmp_path / "作者" / "post" / "日常"
    for aid, name in [(FIRST, STEM), (SECOND, f"{STEM}_{SECOND}")]:
        assert (directory / f"{name}_1.jpg").read_bytes() == f"{aid}.jpg".encode()
        assert (directory / f"{name}_live_1.mp4").read_bytes() == f"{aid}.mp4".encode()


async def test_collision_after_long_title_truncation_reserves_space_for_suffix(tmp_path):
    prefix = "日常" * 150
    items = [_video(FIRST, prefix + "甲"), _video(SECOND, prefix + "乙")]
    result = await _posts(_downloader(tmp_path), *items)
    assert result.success == 2
    files = list(tmp_path.rglob("*.mp4"))
    assert {p.read_bytes() for p in files} == {FIRST.encode(), SECOND.encode()}
    assert any(p.stem.endswith("_" + SECOND) for p in files)


async def test_sidecar_only_downloads_reserve_names_but_not_primary_media(tmp_path):
    for aid in (FIRST, SECOND):
        result = await _posts(_downloader(tmp_path, video=False), _video(aid))
        assert result.success == 1
    data_files = list(tmp_path.rglob("*_data.json"))
    assert {json.loads(p.read_text(encoding="utf-8"))["aweme_id"] for p in data_files} == {
        FIRST,
        SECOND,
    }
    result = await _posts(_downloader(tmp_path), _video(SECOND))
    assert result.success == 1
    assert next(tmp_path.rglob("*.mp4")).stem == f"{STEM}_{SECOND}"


async def test_video_named_like_a_live_photo_keeps_full_name_ownership(tmp_path):
    title = "日常_live_1"
    await _posts(_downloader(tmp_path, json=False), _video(FIRST, title))
    result = await _posts(_downloader(tmp_path, json=False), _video(SECOND, title))
    assert result.success == 1
    assert {p.read_bytes() for p in tmp_path.rglob("*.mp4")} == {FIRST.encode(), SECOND.encode()}


async def test_one_old_gallery_cannot_match_both_truncated_and_custom_names(tmp_path):
    title = "长" * 69
    folder = tmp_path / "作者" / "post"
    folder.mkdir(parents=True)
    old = folder / f"2026-12-24_{title}_1.jpg"
    old.write_bytes(b"old")
    items = [
        {**_video(aid, title), "images": [{"url_list": [f"https://example.test/{aid}.jpg"]}]}
        for aid in (FIRST, SECOND)
    ]
    result = await _posts(_downloader(tmp_path), *items)
    assert (result.success, result.skipped) == (1, 1)
    assert old.read_bytes() == b"old"


async def test_force_preserves_separate_existing_video_and_gallery_with_same_stem(tmp_path):
    folder = tmp_path / "作者" / "post"
    folder.mkdir(parents=True)
    records = []
    for aid, name in [(FIRST, STEM + ".mp4"), (SECOND, STEM + "_1.jpg")]:
        path = folder / name
        path.write_bytes(b"old")
        records.append({"aweme_id": aid, "file_paths": [path.relative_to(tmp_path).as_posix()]})
    manifest = tmp_path / "download_manifest.jsonl"
    manifest.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    gallery = {**_video(SECOND), "images": [{"url_list": ["https://example.test/pic.jpg"]}]}
    result = await _posts(
        _downloader(tmp_path, json=False, increment=False), _video(FIRST), gallery
    )
    assert result.success == 2
    assert len(list(folder.iterdir())) == 2
    assert (folder / (STEM + "_1.jpg")).read_bytes() == b"pic.jpg"
    assert (folder / (STEM + ".mp4")).read_bytes() == FIRST.encode()


async def test_two_forced_jobs_for_same_id_do_not_write_one_temp_file_at_once(tmp_path):
    active = set()
    overlap = []

    async def write(url, target, session, **options):
        if target in active:
            overlap.append(target)
        active.add(target)
        await asyncio.sleep(0.02)
        active.discard(target)
        return await _write_media(url, target, session, **options)

    jobs = [_downloader(tmp_path, increment=False) for _ in range(2)]
    for downloader in jobs:
        downloader.file_manager.download_file.side_effect = write
        await downloader._ensure_local_aweme_index()
    results = await asyncio.gather(*(_posts(job, _video(FIRST)) for job in jobs))
    assert all(result.success == 1 for result in results)
    assert not overlap
    assert len(list(tmp_path.rglob("*.mp4"))) == 1


@pytest.mark.parametrize("increment", [True, False])
async def test_older_json_cannot_claim_a_video_later_replaced_by_another_work(tmp_path, increment):
    await _posts(_downloader(tmp_path), _video(FIRST))
    # 模拟旧版关闭 JSON 后强制下载，同名视频换了作品，附件仍是原来的。
    media = next(tmp_path.rglob("*.mp4"))
    media.write_bytes(SECOND.encode())
    updated = {"aweme_id": SECOND, "file_paths": [media.relative_to(tmp_path).as_posix()]}
    with (tmp_path / "download_manifest.jsonl").open("a", encoding="utf-8") as manifest:
        manifest.write(json.dumps(updated) + "\n")
    result = await _posts(_downloader(tmp_path, increment=increment), _video(FIRST))
    assert result.success == 1
    assert media.read_bytes() == SECOND.encode()
    assert media.with_name(f"{STEM}_{FIRST}.mp4").read_bytes() == FIRST.encode()
