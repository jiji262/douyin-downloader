"""下载清单只追加、会比盘上的作品多得多（作品移走后记录还在）。

同一进程里下一个任务只读新增的行；清单被改写、截短或删掉时整份重读。
"""

import json
import unicodedata
from pathlib import Path

import pytest

import core.local_media as local_media
from core.local_media import LocalMediaIndex

FIRST = "7514233556677889900"
SECOND = "7514233556677889901"
THIRD = "7514233556677889902"
OWNERLESS = "作者/post/短标题.mp4"
OTHER = "作者/post/另一个.mp4"


def _write(path, data=b"media"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _line(aweme_id, *paths):
    record = {"aweme_id": aweme_id, "file_paths": [p.replace("/", "\\") for p in paths]}
    return json.dumps(record, ensure_ascii=False) + "\n"


def _scan(root):
    return LocalMediaIndex.scan(root, index_targets=False).ids


@pytest.fixture
def parsed_lines(monkeypatch):
    calls = []
    original = local_media.json.loads

    def counting(data, *args, **kwargs):
        calls.append(data)
        return original(data, *args, **kwargs)

    monkeypatch.setattr(local_media.json, "loads", counting)
    return calls


def test_next_scan_skips_manifest_lines_already_read(tmp_path, parsed_lines):
    _write(tmp_path / OWNERLESS)
    moved_away = "".join(
        _line(str(7400000000000000000 + i), f"别人/post/{i}.mp4") for i in range(50)
    )
    (tmp_path / "download_manifest.jsonl").write_text(
        moved_away + _line(FIRST, OWNERLESS), encoding="utf-8"
    )

    assert _scan(tmp_path) == {FIRST}
    parsed_lines.clear()
    assert _scan(tmp_path) == {FIRST}
    assert parsed_lines == []


def test_appended_lines_are_read_and_latest_record_wins(tmp_path, parsed_lines):
    _write(tmp_path / OWNERLESS)
    manifest = tmp_path / "download_manifest.jsonl"
    manifest.write_text(_line(FIRST, OWNERLESS), encoding="utf-8")
    assert _scan(tmp_path) == {FIRST}

    _write(tmp_path / OTHER)
    with manifest.open("a", encoding="utf-8") as stream:
        stream.write(_line(SECOND, OWNERLESS) + _line(THIRD, OTHER))
    parsed_lines.clear()

    assert _scan(tmp_path) == {SECOND, THIRD}
    assert len(parsed_lines) == 2


def test_rewritten_truncated_or_deleted_manifest_is_read_again(tmp_path):
    _write(tmp_path / OWNERLESS)
    manifest = tmp_path / "download_manifest.jsonl"
    manifest.write_text(_line(FIRST, OWNERLESS), encoding="utf-8")
    assert _scan(tmp_path) == {FIRST}

    # 同样长度原地改写，也要按新内容认。
    manifest.write_text(_line(SECOND, OWNERLESS), encoding="utf-8")
    assert _scan(tmp_path) == {SECOND}

    manifest.write_text("", encoding="utf-8")
    assert _scan(tmp_path) == set()

    manifest.write_text(_line(THIRD, OWNERLESS), encoding="utf-8")
    assert _scan(tmp_path) == {THIRD}
    manifest.unlink()
    assert _scan(tmp_path) == set()


def test_unfinished_last_line_is_read_again_once_completed(tmp_path):
    _write(tmp_path / OWNERLESS)
    _write(tmp_path / OTHER)
    manifest = tmp_path / "download_manifest.jsonl"
    pending = _line(SECOND, OTHER)
    manifest.write_text(_line(FIRST, OWNERLESS) + pending[:20], encoding="utf-8")
    assert _scan(tmp_path) == {FIRST}

    with manifest.open("a", encoding="utf-8") as stream:
        stream.write(pending[20:])
    assert _scan(tmp_path) == {FIRST, SECOND}


@pytest.mark.parametrize(
    "left,right",
    [
        ("作者\\post\\短标题.mp4", "作者/post/短标题.mp4"),
        ("作者//post/短标题.mp4", "作者/post/短标题.mp4"),
        ("./作者/post/短标题.mp4", "作者/post/短标题.mp4"),
        ("作者/post/.隐藏.mp4", "作者/post/.隐藏.mp4"),
        ("作者/post/Title.mp4", "作者/post/title.mp4"),
        (unicodedata.normalize("NFD", "作者/post/Café.mp4"), "作者/post/Café.mp4"),
    ],
)
def test_manifest_paths_match_like_platform_paths(left, right):
    def as_path(text):
        return local_media._path_key(Path(text.replace("\\", "/")))

    expected = as_path(left) == as_path(right)
    assert (local_media._text_key(left) == local_media._text_key(right)) is expected


def test_live_photo_renamed_in_other_case_is_claimed_like_platform_paths(tmp_path):
    # 盘上改成大写 LIVE 后扫描时不自带 ID；Windows 按小写比较路径，仍由清单认领。
    folder = f"作者/post/2026-11-20_标题_{FIRST}"
    on_disk = f"{folder}/2026-11-20_标题_{FIRST}_LIVE_1.mov"
    recorded = f"{folder}/2026-11-20_标题_{FIRST}_live_1.mov"
    _write(tmp_path / on_disk)
    (tmp_path / "download_manifest.jsonl").write_text(_line(SECOND, recorded), encoding="utf-8")

    same_path = local_media._path_key(Path(on_disk)) == local_media._path_key(Path(recorded))
    assert (SECOND in _scan(tmp_path)) is same_path
