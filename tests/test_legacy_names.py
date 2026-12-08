"""旧版截断掉作品 ID 的文件名：增量下载要认出盘上已有的作品，而不是再下一遍。

0.5.0 及更早的版本把整段 ``{date}_{title}_{id}`` 截到 80 个字符，长标题作品的文件名
没有作品 ID。下面用冻结的旧规则造出这类文件名，两个时期的清洗规则都覆盖。
"""

import json
import re
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from auth import CookieManager
from config import ConfigLoader
from control import QueueManager, RateLimiter, RetryHandler
from core import item_reasons
from core.api_client import DouyinAPIClient
from core.user_downloader import UserDownloader
from core.video_downloader import VideoDownloader
from storage import FileManager

LEGACY_CAP = 80
PUBLISH_TS = 1747303025
LONG_DESC = (
    "（问句思维）“我怎么能忘记呢？”不能先找“我”字 问句有特定的框架，动词提前不能忘~"
    "#零基础英语 #英语语法 #四级英语 #英语口语天天练"
)


def _legacy_sanitize(name, collapse_blank_runs):
    """冻结的旧版 sanitize_filename：早期把空白和下划线一起折叠，后来分开折叠。"""
    name = name.replace("\n", " ").replace("\r", " ")
    name = re.sub(r'[<>:"/\\|?*#\x00-\x1f]', "_", name)
    if collapse_blank_runs:
        name = re.sub(r"[\s_]+", "_", name)
    else:
        name = re.sub(r" +", " ", re.sub(r"_+", "_", name))
    name = name.strip("._- ")
    if len(name) > LEGACY_CAP:
        name = name[:LEGACY_CAP].rstrip("._- ")
    return name or "untitled"


def _publish_date(item):
    return datetime.fromtimestamp(item["create_time"]).strftime("%Y-%m-%d")


def _legacy_stem(item, collapse_blank_runs=False):
    raw = "{0}_{1}_{2}".format(_publish_date(item), item["desc"], item["aweme_id"])
    return _legacy_sanitize(raw, collapse_blank_runs)


def _aweme(aweme_id, desc=LONG_DESC, create_time=PUBLISH_TS):
    return {"aweme_id": aweme_id, "desc": desc, "create_time": create_time}


def _write(path, data=b"media"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _legacy_dir(root, item):
    return root / "作者" / "post" / _legacy_stem(item)


def _downloader(root, downloader_type=VideoDownloader):
    config = ConfigLoader()
    config.update(path=str(root))
    return downloader_type(
        config,
        DouyinAPIClient({}),
        FileManager(str(root)),
        CookieManager(str(root / ".cookies.json")),
        database=None,
        rate_limiter=RateLimiter(max_per_second=5),
        retry_handler=RetryHandler(max_retries=1),
        queue_manager=QueueManager(max_workers=1),
    )


@pytest.mark.parametrize("collapse_blank_runs", [True, False])
async def test_legacy_truncated_video_name_counts_as_downloaded(tmp_path, collapse_blank_runs):
    item = _aweme("7514233556677889900")
    stem = _legacy_stem(item, collapse_blank_runs)
    assert item["aweme_id"][:4] not in stem
    _write(_legacy_dir(tmp_path, item) / f"{stem}.mp4")

    downloader = _downloader(tmp_path)

    assert await downloader._should_download(item["aweme_id"], aweme=item) is False
    assert (
        downloader.pop_item_reason(item["aweme_id"], "skipped")
        == item_reasons.SKIP_LOCAL_FILE_EXISTS
    )


async def test_legacy_name_with_leftover_id_digits_counts_as_downloaded(tmp_path):
    # 截断刚好留下 16 位 ID：正则会把它当成另一个作品的 ID，不能因此认不出本作品。
    item = _aweme("7504479745674743040", desc="a" * 52)
    stem = _legacy_stem(item)
    assert stem.endswith("_" + item["aweme_id"][:16])
    _write(_legacy_dir(tmp_path, item) / f"{stem}.mp4")

    assert await _downloader(tmp_path)._should_download(item["aweme_id"], aweme=item) is False


async def test_legacy_truncated_gallery_names_count_as_downloaded(tmp_path):
    item = _aweme("7499893700321103139")
    folder = _legacy_dir(tmp_path, item)
    stem = _legacy_stem(item)
    _write(folder / f"{stem}_1.webp")
    _write(folder / f"{stem}_2.jpeg")
    _write(folder / f"{stem}_live_1.mp4")

    assert await _downloader(tmp_path)._should_download(item["aweme_id"], aweme=item) is False


async def test_legacy_gallery_name_trimmed_below_cap_counts_as_downloaded(tmp_path):
    # 截断点落在「 #」上，去掉结尾的空格和下划线只剩 78 个字符，加上 _1 又回到 80。
    item = _aweme("7499893700321103141", desc="很" * 67 + " #标签一 #标签二")
    stem = _legacy_stem(item)
    assert len(stem) == 78
    _write(_legacy_dir(tmp_path, item) / f"{stem}_1.webp")

    assert await _downloader(tmp_path)._should_download(item["aweme_id"], aweme=item) is False


async def test_legacy_live_photo_name_alone_counts_as_downloaded(tmp_path):
    # 与按 ID 认文件的口径一致：实况视频本身也是主媒体。
    item = _aweme("7499893700321103140")
    _write(_legacy_dir(tmp_path, item) / f"{_legacy_stem(item)}_live_1.mp4")

    assert await _downloader(tmp_path)._should_download(item["aweme_id"], aweme=item) is False


async def test_legacy_name_still_redownloads_when_primary_media_is_gone(tmp_path):
    item = _aweme("7500409638891326735")
    folder = _legacy_dir(tmp_path, item)
    stem = _legacy_stem(item)
    _write(folder / f"{stem}_cover.jpg")
    _write(folder / f"{stem}.mp4", data=b"")

    assert await _downloader(tmp_path)._should_download(item["aweme_id"], aweme=item) is True


async def test_legacy_name_does_not_cover_other_captions_or_days(tmp_path):
    saved = _aweme("7503808558182812980")
    _write(_legacy_dir(tmp_path, saved) / f"{_legacy_stem(saved)}.mp4")
    other_caption = _aweme("7503808558182812981", desc="同一天的另一条" + LONG_DESC)
    other_day = _aweme("7503808558182812982", create_time=PUBLISH_TS + 86400 * 2)

    downloader = _downloader(tmp_path)

    assert await downloader._should_download(other_caption["aweme_id"], aweme=other_caption)
    assert await downloader._should_download(other_day["aweme_id"], aweme=other_day)


async def test_short_name_without_id_still_redownloads(tmp_path):
    # 其它目录里的短标题不是作品身份凭据。
    item = _aweme("7613345678901234567", desc="短标题")
    _write(tmp_path / "作者" / "post" / "{0}_短标题.mp4".format(_publish_date(item)))

    assert await _downloader(tmp_path)._should_download(item["aweme_id"], aweme=item) is True


async def test_single_link_checks_legacy_name_after_fetching_detail(tmp_path, monkeypatch):
    item = _aweme("7514233556677889900")
    path = _write(_legacy_dir(tmp_path, item) / f"{_legacy_stem(item)}.mp4")
    downloader = _downloader(tmp_path)
    monkeypatch.setattr(downloader.api_client, "get_video_detail", AsyncMock(return_value=item))
    download = AsyncMock(return_value=True)
    monkeypatch.setattr(downloader, "_download_aweme", download)

    result = await downloader.download({"aweme_id": item["aweme_id"]})

    assert (result.skipped, result.success, result.failed) == (1, 0, 0)
    download.assert_not_awaited()
    assert path.read_bytes() == b"media"


@pytest.mark.parametrize(
    "increment,existing,expected",
    [
        (True, b"old video", b"old video"),
        (False, b"old video", b"new video"),
        (True, b"", b"new video"),
    ],
)
async def test_incremental_batch_protects_idless_target(tmp_path, increment, existing, expected):
    item = _aweme("7514233556677889900", desc="短标题")
    item["video"] = {"play_addr": {"url_list": ["https://example.test/video.mp4"]}}
    path = _write(tmp_path / "作者" / "post" / "短标题.mp4", existing)
    downloader = _downloader(tmp_path, UserDownloader)
    downloader.config.update(
        filename_template="{title}",
        folderstyle=False,
        increase={"post": increment},
        music=False,
        cover=False,
        json=False,
    )
    downloader.api_client.get_session = AsyncMock(return_value=object())

    async def write_video(_url, target, _session, **_kwargs):
        target.write_bytes(b"new video")
        return True

    downloader.file_manager.download_file = AsyncMock(side_effect=write_video)
    result = await downloader._download_mode_items("post", [item], "作者")

    assert path.read_bytes() == expected
    assert result.skipped == int(expected == existing)
    assert result.success == int(expected != existing)
    assert downloader.file_manager.download_file.await_count == result.success


async def test_manifest_identifies_existing_primary_after_template_change(tmp_path):
    aweme_id = "7514233556677889900"
    media = _write(tmp_path / "旧目录" / "旧名字_1.webp")
    cover = _write(tmp_path / "旧目录" / "旧名字_cover.jpg")
    paths = [str(p.relative_to(tmp_path)).replace("/", "\\") for p in (media, cover)]
    record = {"aweme_id": aweme_id, "media_type": "gallery", "file_paths": paths}
    (tmp_path / "download_manifest.jsonl").write_text(
        "invalid line\n" + json.dumps(record) + "\n", encoding="utf-8"
    )

    assert await _downloader(tmp_path)._should_download(aweme_id) is False
    media.write_bytes(b"")
    assert await _downloader(tmp_path)._should_download(aweme_id) is True
    media.unlink()
    assert await _downloader(tmp_path)._should_download(aweme_id) is True


async def test_manifest_video_title_can_end_in_cover(tmp_path):
    item_id = "7514233556677889900"
    _write(tmp_path / "作品_cover.mp4")
    record = {"aweme_id": item_id, "file_paths": ["作品_cover.mp4"]}
    _write(tmp_path / "download_manifest.jsonl", json.dumps(record).encode())

    assert await _downloader(tmp_path)._should_download(item_id) is False


async def test_default_work_folder_identifies_idless_media(tmp_path):
    item_id = "7514233556677889900"
    path = _write(tmp_path / "作者" / "post" / f"2025-05-15_短标题_{item_id}" / "短标题.mp4")
    assert await _downloader(tmp_path)._should_download(item_id) is False
    path.unlink()
    for sidecar in ("短标题_cover.jpg", "cover.jpg", "avatar.webp", "music.mp3"):
        _write(path.with_name(sidecar))
    assert await _downloader(tmp_path)._should_download(item_id) is True


async def test_target_match_uses_filesystem_case_rules(tmp_path):
    path = _write(tmp_path / "作者" / "post" / "Title.mp4")
    downloader = _downloader(tmp_path)
    downloader.config.update(filename_template="{title}", folderstyle=False)
    item = _aweme("7514233556677889900", desc="title")
    download = await downloader._should_download(
        item["aweme_id"], aweme=item, author_name="作者", mode="post"
    )
    assert download == (not path.with_name("title.mp4").is_file())


async def test_disk_check_leaves_deleted_directories_absent(tmp_path):
    _write(tmp_path / "另一个作品.mp4")
    downloader = _downloader(tmp_path)
    downloader.config.update(filename_template="{title}", redownload_missing_files=False)
    downloader.database = AsyncMock()
    downloader.database.is_downloaded.return_value = True
    item = _aweme("7514233556677889900", desc="已删除")
    assert not await downloader._should_download(
        item["aweme_id"], aweme=item, author_name="作者", mode="post"
    )
    assert not (tmp_path / "作者").exists()


async def test_same_name_without_identity_does_not_backfill_another_works_comments(tmp_path):
    path = _write(tmp_path / "作者" / "post" / "短标题.mp4")
    comment = _write(path.with_name("短标题_comments.json"), b'{"complete": false}')
    downloader = _downloader(tmp_path, UserDownloader)
    downloader.config.update(
        filename_template="{title}", folderstyle=False, comments={"enabled": True}
    )
    downloader._save_comments = AsyncMock(return_value=True)
    result = await downloader._download_mode_items(
        "post", [_aweme("7514233556677889900", "短标题")], "作者"
    )
    assert result.skipped == 1
    downloader._save_comments.assert_not_awaited()
    assert comment.read_bytes() == b'{"complete": false}'


def test_scan_counts_nonempty_media_and_reports_duration_without_paths(tmp_path, caplog):
    from core.local_media import LocalMediaIndex, logger

    root = tmp_path / "private-library"
    _write(root / "dir" / "7504479745674743040.mp4")
    _write(root / "dir" / "7504479745674743041.mp4", data=b"")
    _write(root / "dir" / "7504479745674743042_cover.jpg")
    logger.addHandler(caplog.handler)
    try:
        assert LocalMediaIndex.scan(root, index_targets=False).ids == {"7504479745674743040"}
    finally:
        logger.removeHandler(caplog.handler)
    assert re.search(r"local_media_scan .*elapsed_ms=\d+.*media_files=1\b", caplog.text)
    assert str(root) not in caplog.text


def test_scan_follows_media_links_without_descending_linked_directories(tmp_path):
    from core.local_media import LocalMediaIndex

    root = tmp_path / "library"
    root.mkdir()
    source = _write(tmp_path / "other" / "7504479745674743041.mp4")
    try:
        (root / "7504479745674743040.mp4").symlink_to(source)
        (root / "external").symlink_to(source.parent, target_is_directory=True)
        (root / "loop").symlink_to(root, target_is_directory=True)
        (root / "7504479745674743042.mp4").symlink_to(tmp_path / "missing")
    except OSError:
        pytest.skip("当前环境无法创建符号链接")
    assert LocalMediaIndex.scan(root, index_targets=True).ids == {"7504479745674743040"}
