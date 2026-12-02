"""保存结果以实际成功的媒体文件为准。"""

from unittest.mock import AsyncMock, Mock

import pytest

from tests.test_original_quality_promotion import (
    _aweme,
    _build_video_downloader,
    _FakeResponse,
    _prepare,
)


@pytest.mark.parametrize("content_range", [None, "junk/70000000", "bytes 4-1/70000000"])
async def test_partial_response_requires_valid_total(tmp_path, content_range):
    downloader = _build_video_downloader(tmp_path)
    headers = {"Content-Length": "1"}
    if content_range:
        headers["Content-Range"] = content_range
    session = _prepare(downloader, session_response=_FakeResponse(headers=headers))
    aweme = _aweme(gear_size=None)
    gears = downloader._build_video_url_candidates(aweme)
    assert await downloader._maybe_promote_original_candidate(aweme, gears, session) == gears


@pytest.mark.parametrize(
    ("source_size", "source_works", "expected"),
    [
        (100, True, "source"),
        (100, False, "source_failed"),
        (1, False, "playback_larger"),
        (37, True, "playback"),
        (None, False, "source_unavailable"),
    ],
)
async def test_record_matches_winning_download(
    tmp_path, monkeypatch, source_size, source_works, expected
):
    downloader = _build_video_downloader(tmp_path)
    downloader.database = AsyncMock()
    reporter = Mock()
    downloader.progress_reporter = reporter
    source_url = "https://cdn.example/source"
    probe = (source_url, source_size) if source_size else None
    monkeypatch.setattr(downloader, "_probe_original_play_source", AsyncMock(return_value=probe))
    monkeypatch.setattr(downloader.api_client, "get_session", AsyncMock())

    async def save(url, path, session, **kwargs):
        if url == source_url and not source_works:
            return False
        path.write_bytes(b"test media without stream information")
        return True

    monkeypatch.setattr(downloader, "_download_with_retry", save)
    aweme = _aweme(gear_size=37)
    aweme["aweme_id"] = int(aweme["aweme_id"])
    assert await downloader._download_aweme_assets(aweme, "作者")
    record = downloader.database.add_aweme.await_args.args[0]
    facts = record["saved_video"]
    assert facts["source"] == ("source" if expected == "source" else "playback")
    assert facts.get("reason") == (None if expected in ("source", "playback") else expected)
    assert facts["size_bytes"] == len(b"test media without stream information")
    assert "width" not in facts and "fps" not in facts
    reporter.on_video_saved.assert_called_once_with(_aweme()["aweme_id"], facts)


async def test_archive_result_follows_last_save_and_survives_cache_updates(tmp_path):
    from storage.database import Database

    db = Database(str(tmp_path / "history.db"))
    await db.initialize()
    try:
        record = {"aweme_id": "1", "aweme_type": "video", "file_path": "/out", "job_id": "first"}
        facts = {"source": "playback", "width": 3378, "height": 1900, "fps": 59.94}
        await db.add_aweme(dict(record, saved_video=facts))
        await db.add_aweme({"aweme_id": "1", "aweme_type": "video", "title": "刷新"})
        assert (await db.get_aweme_history())["items"][0]["saved_video"] == facts
        await db.add_aweme_batch([dict(record, job_id="second")])
        assert not (await db.get_aweme_history())["items"][0].get("saved_video")
    finally:
        await db.close()


def test_specs_come_from_the_finished_video(tmp_path):
    import subprocess

    from core.ffmpeg import resolve_ffmpeg_path
    from core.saved_video import VideoChoice, inspect_saved_video

    ffmpeg = resolve_ffmpeg_path()
    if not ffmpeg:
        pytest.skip("ffmpeg unavailable")
    path = tmp_path / "portrait.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=96x160:rate=60000/1001",
            "-frames:v",
            "6",
            "-c:v",
            "mpeg4",
            str(path),
        ],
        check=True,
        timeout=10,
    )
    saved = inspect_saved_video(path, VideoChoice(saved_from="playback"))
    assert (saved["width"], saved["height"], saved["fps"]) == (96, 160, 59.94)
    assert saved["size_bytes"] == path.stat().st_size


@pytest.mark.parametrize(
    ("dimensions", "extra", "expected"),
    [
        ("0x1080", "", {}),
        (
            "160x96",
            "    Metadata:\n      handler_name : displaymatrix: rotation of 90.00 degrees",
            {"width": 160, "height": 96},
        ),
        (
            "160x96",
            "      Side data:\n        displaymatrix: rotation of 90.00 degrees",
            {"width": 96, "height": 160},
        ),
        (
            "160x96",
            "    Side data:\n      displaymatrix: rotation of -90.00 degrees",
            {"width": 96, "height": 160},
        ),
    ],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_only_valid_stream_dimensions_and_display_matrix_are_used(
    dimensions, extra, expected, newline
):
    from core.saved_video import _stream_specs

    stderr = f"Output #0, null, to 'pipe:':\n  Stream #0:0: Video: h264, yuv420p, {dimensions}, 30 fps,\n{extra}"
    assert _stream_specs((stderr + "\n").replace("\n", newline)) == dict(expected, fps=30.0)


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (200, {"Content-Length": "123", "Content-Encoding": "gzip"}, 0),
        (206, {"Content-Range": "bytes 0-0/123", "Content-Encoding": "br"}, 0),
        (206, {"Content-Range": "bytes 00-00/00123", "Content-Encoding": "identity"}, 123),
        (206, {"Content-Range": "bytes 0-01/123"}, 0),
    ],
)
async def test_source_probe_compares_unencoded_whole_files(tmp_path, status, headers, expected):
    downloader = _build_video_downloader(tmp_path)
    session = _prepare(downloader, session_response=_FakeResponse(status=status, headers=headers))
    result = await downloader._probe_original_play_source("media", session)
    assert (result[1] if result else 0) == expected
    assert session.calls[0][1]["headers"]["Accept-Encoding"] == "identity"
