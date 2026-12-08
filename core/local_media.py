"""每个抖音下载任务重新扫描当前保存目录，只认非空主媒体。"""

import json
import os
import re
import stat
import sys
import time
import unicodedata
from pathlib import Path
from typing import Dict, Iterator, Optional

from utils.legacy_names import LegacyNameIndex
from utils.logger import setup_logger

logger = setup_logger("LocalMedia")

_AWEME_ID = re.compile(r"(?<!\d)(\d{15,20})(?!\d)")
_FULL_ID_SUFFIX = re.compile(r"(?<!\d)(\d{19})(?:_(?:live_)?\d+)?$")
_WORK_FOLDER = re.compile(r"\d{4}-\d{2}-\d{2}_.+_(\d{19})$")
_GALLERY_SUFFIX = re.compile(r"_(live_)?[1-9]\d*$")
_IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"}
_AUDIO = {".mp3", ".m4a"}
_MEDIA = _IMAGES | _AUDIO | {".mp4", ".mov"}


def _path_key(path: Path) -> Path:
    if sys.platform == "darwin":
        return Path(unicodedata.normalize("NFC", str(path)))
    return path


def _apply_manifest_line(line: bytes, owners: Dict[Path, Optional[str]]) -> None:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return
    if not isinstance(record, dict) or not isinstance(record.get("file_paths"), list):
        return
    owner = str(record.get("aweme_id") or "")
    if not owner.isascii() or not owner.isdigit():
        return
    for raw in record["file_paths"]:
        if isinstance(raw, str):
            key = _path_key(Path(raw.replace("\\", "/")))
            if key in owners:
                owners[key] = owner


def _read_manifest(root: Path, owners: Dict[Path, Optional[str]]) -> None:
    """仅为扫描到的文件补 ID，同一路径取最后一次写入的作品。"""
    manifest = root / "download_manifest.jsonl"
    try:
        if not owners or not manifest.is_file():
            return
        with manifest.open("rb") as stream:
            for line in stream:
                _apply_manifest_line(line, owners)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Cannot read download manifest: %s", exc)


def _nonempty_file(path: Path) -> bool:
    try:
        info = path.stat()
        return stat.S_ISREG(info.st_mode) and info.st_size > 0
    except OSError:
        return False


def _is_primary_entry(entry: os.DirEntry) -> bool:
    name = entry.name.lower()
    stem, dot, extension = name.rpartition(".")
    suffix = dot + extension
    if suffix not in _MEDIA or not stem:
        return False
    if name.startswith(".") and Path(name).suffix != suffix:
        return False
    role = stem.rsplit("_", 1)[-1]
    if suffix in _IMAGES and role in {"cover", "avatar"}:
        return False
    if suffix in _AUDIO and role == "music":
        return False
    if suffix == ".mov" and not re.search(r"_live_\d+$", stem):
        return False
    info = entry.stat()
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def _scan_entries(entries, pending):
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
            elif _is_primary_entry(entry):
                yield Path(entry.path)
        except OSError:
            continue


def _primary_files(root: Path) -> Iterator[Path]:
    pending = [os.fspath(root)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                yield from _scan_entries(entries, pending)
        except OSError:
            continue


class LocalMediaIndex:
    def __init__(self):
        self.ids = set()
        self.legacy_names = LegacyNameIndex()
        self.gallery_endings = {}

    @classmethod
    def scan(cls, root: Path, *, index_targets: bool):
        started = time.perf_counter()
        media_files = 0
        index = cls()
        owners = {}
        for path in _primary_files(root):
            media_files += 1
            rel = _path_key(path.relative_to(root))
            if index_targets:
                index._index_gallery(path)
            file_id = _FULL_ID_SUFFIX.search(rel.stem)
            folder_id = _WORK_FOLDER.fullmatch(rel.parent.name)
            if file_id and folder_id and file_id.group(1) == folder_id.group(1):
                index.ids.add(file_id.group(1))
            else:
                owners[rel] = None

        _read_manifest(root, owners)
        for rel, owner in owners.items():
            if owner:
                index.ids.add(owner)
                continue
            index.ids.update(_AWEME_ID.findall(rel.name))
            # 仅认紧邻媒体的默认作品目录，不把作者目录或纯数字合集名当成作品。
            folder = _WORK_FOLDER.fullmatch(rel.parent.name)
            if folder and len(rel.parts) >= 3 and not _FULL_ID_SUFFIX.search(rel.stem):
                index.ids.add(folder.group(1))
            index.legacy_names.add(rel.stem)
        logger.info(
            "local_media_scan elapsed_ms=%d media_files=%d",
            (time.perf_counter() - started) * 1000,
            media_files,
        )
        return index

    def _index_gallery(self, path: Path) -> None:
        match = _GALLERY_SUFFIX.search(path.stem)
        if not match:
            return
        allowed = {".mp4", ".mov"} if match.group(1) else _IMAGES
        if path.suffix.lower() in allowed:
            stem = path.stem[: match.start()]
            key = str(_path_key(path.parent / stem)).casefold()
            self.gallery_endings.setdefault(key, set()).add(path.name[len(stem) :])

    def has_target(self, context) -> bool:
        directory = context["save_dir"]
        stem = context["file_stem"]
        if context["media_type"] == "video":
            return _nonempty_file(directory / (stem + ".mp4"))
        key = str(_path_key(directory / stem)).casefold()
        # 折叠后的名称只用于缩小候选，最终由目标卷自己的大小写规则决定。
        return any(
            _nonempty_file(directory / (stem + end)) for end in self.gallery_endings.get(key, ())
        )
