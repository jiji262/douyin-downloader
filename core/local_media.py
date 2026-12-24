"""扫描抖音下载任务的保存目录，只认非空主媒体；下载清单在同一进程里增量读取。"""

import json
import os
import re
import stat
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import Dict, Iterator, Optional, Union

from core.output_naming import OutputTargets, is_companion, work_stem
from utils.legacy_names import LegacyNameIndex
from utils.logger import setup_logger

logger = setup_logger("LocalMedia")

_AWEME_ID = re.compile(r"(?<!\d)(\d{15,20})(?!\d)")
_FULL_ID_SUFFIX = re.compile(r"(?<!\d)(\d{19})(?:_(?:live_)?\d+)?$")
_WORK_FOLDER = re.compile(r"\d{4}-\d{2}-\d{2}_.+_(\d{19})$")
_IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif"}
_AUDIO = {".mp3", ".m4a"}
_MEDIA = _IMAGES | _AUDIO | {".mp4", ".mov"}
_MANIFEST_HEAD_BYTES = 4096  # 开头这段变了说明清单被整体改写，要从头读


def _path_key(path: Path) -> Path:
    if sys.platform == "darwin":
        return Path(unicodedata.normalize("NFC", str(path)))
    return path


def _posix_text(raw: str) -> str:
    """清单路径 → 与 ``_path_key(Path(...))`` 同样规范化的 / 分隔文本；少见写法交给 Path。"""
    text = raw.replace("\\", "/")
    if "//" in text or "/./" in text or text.startswith("./") or text.endswith(("/", "/.")):
        text = Path(text).as_posix()
    if sys.platform == "darwin":
        return unicodedata.normalize("NFC", text)
    return text


def _fold_case(text: str) -> str:
    return text.lower() if os.name == "nt" else text


def _text_key(raw: str) -> str:
    """两条路径的键相等，当且仅当按本平台 Path 规则相等（WindowsPath 按小写比较）。"""
    return _fold_case(_posix_text(raw))


def _stem(name: str) -> str:
    # 与 PurePath.stem 相同：开头或结尾的点不算后缀分隔。
    index = name.rfind(".")
    return name[:index] if 0 < index < len(name) - 1 else name


def _own_id(stem: str, folder: str) -> Optional[str]:
    """文件名结尾和所在作品目录给出同一个作品 ID 时，不必再查清单。"""
    file_id = _FULL_ID_SUFFIX.search(stem)
    folder_id = _WORK_FOLDER.fullmatch(folder)
    if file_id and folder_id and file_id.group(1) == folder_id.group(1):
        return file_id.group(1)
    return None


def _is_primary_name(name: str) -> bool:
    name = name.lower()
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
    return suffix != ".mov" or bool(re.search(r"_live_\d+$", stem))


def _claimable_keys(raw_paths) -> Iterator[str]:
    """清单也保留附件归属，用于避让同名作品，不作为主媒体已下载的依据。"""
    for raw in raw_paths:
        if not isinstance(raw, str):
            continue
        text = _posix_text(raw)
        parent, _, name = text.rpartition("/")
        companion = is_companion(name)
        if not companion and not _is_primary_name(name):
            continue
        # Windows 按小写比较路径而 live_ 区分大小写：按全大写判断，盘上改了大小写的仍可认领。
        stem = _stem(name).upper() if os.name == "nt" else _stem(name)
        if companion:
            stem = stem.rsplit("_", 1)[0]
        if not _own_id(stem, parent.rpartition("/")[2]):
            yield _fold_case(text)


def _apply_manifest_line(line: bytes, claims: Dict[str, str]) -> None:
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return
    if not isinstance(record, dict) or not isinstance(record.get("file_paths"), list):
        return
    owner = str(record.get("aweme_id") or "")
    if not owner.isascii() or not owner.isdigit():
        return
    for key in _claimable_keys(record["file_paths"]):
        claims[key] = owner


class _ManifestProgress:
    """一份清单读到了哪儿，以及其中可认领的路径 → 作品 ID（后写的覆盖先写的）。"""

    def __init__(self) -> None:
        self.claims: Dict[str, str] = {}
        self.offset = 0  # 已读完整行的末尾；没写完的末行下次重读
        self.head = b""
        self.seen = None  # 上次读完时的 (st_dev, st_ino, st_size, st_mtime_ns)

    def continues(self, stream, info: os.stat_result) -> bool:
        """清单是否只在上次读到的位置之后追加过（或根本没变）。"""
        if self.seen is None:
            return False
        dev, ino, size, mtime_ns = self.seen
        if (info.st_dev, info.st_ino) != (dev, ino) or info.st_size < self.offset:
            return False
        if info.st_size == size and info.st_mtime_ns != mtime_ns:
            return False
        if stream.read(len(self.head)) != self.head:
            return False
        stream.seek(max(self.offset - 1, 0))
        return not self.offset or stream.read(1) == b"\n"

    def consume(self, stream) -> int:
        """从 offset 读到文件尾并返回读了多少字节。"""
        stream.seek(0)
        self.head = stream.read(_MANIFEST_HEAD_BYTES)
        stream.seek(self.offset)
        start = position = self.offset
        for line in stream:
            position += len(line)
            _apply_manifest_line(line, self.claims)
            if line.endswith(b"\n"):
                self.offset = position
        info = os.fstat(stream.fileno())
        self.seen = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        return position - start


class _ManifestCache:
    """清单只追加、移走的作品也留着记录，可大到整份解析近一分钟。按路径记住读到哪儿，下个任务
    只读新增行；被改写、截短或删掉时整份重读。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._progress: Dict[str, _ManifestProgress] = {}

    def claim(self, manifest: Path, owners: Dict[Path, Optional[str]]) -> int:
        """给扫描结果填上清单认领的作品 ID，返回本次读的字节数；rel 已规范化，不走 _text_key。"""
        keyed = {_fold_case(rel.as_posix()): rel for rel in owners}
        name = os.fspath(manifest)
        with self._lock:
            if not manifest.is_file():
                self._progress.pop(name, None)
                return 0
            with manifest.open("rb") as stream:
                progress = self._progress.get(name)
                if progress is None or not progress.continues(stream, os.fstat(stream.fileno())):
                    progress = self._progress[name] = _ManifestProgress()
                read = progress.consume(stream)
            for key, rel in keyed.items():
                owner = progress.claims.get(key)
                if owner:
                    owners[rel] = owner
        return read


_MANIFESTS = _ManifestCache()


def _read_manifest(root: Path, owners: Dict[Path, Optional[str]]) -> int:
    """仅为扫描到的文件补 ID，同一路径取最后一次写入的作品；返回本次读的字节数。"""
    try:
        return _MANIFESTS.claim(root / "download_manifest.jsonl", owners)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Cannot read download manifest: %s", exc)
    return 0


def is_nonempty_file(path: Union[Path, os.DirEntry]) -> bool:
    try:
        info = path.stat()
        return stat.S_ISREG(info.st_mode) and info.st_size > 0
    except OSError:
        return False


def _scan_entries(entries, pending, include_companions):
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
            elif (
                _is_primary_name(entry.name) or (include_companions and is_companion(entry.name))
            ) and is_nonempty_file(entry):
                yield Path(entry.path)
        except OSError:
            continue


def _primary_files(root: Path, *, include_companions=False) -> Iterator[Path]:
    pending = [os.fspath(root)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                yield from _scan_entries(entries, pending, include_companions)
        except OSError:
            continue


class LocalMediaIndex:
    def __init__(self):
        self.ids = set()
        self.legacy_names = LegacyNameIndex()
        self.targets = OutputTargets()

    @classmethod
    def scan(cls, root: Path, *, index_targets: bool):
        started = time.perf_counter()
        media_files = 0
        index = cls()
        if index_targets:
            index.targets.track(root)
        owners = {}
        for path in _primary_files(root, include_companions=index_targets):
            rel = _path_key(path.relative_to(root))
            if index_targets and is_companion(path.name):
                owners[rel] = None
                continue
            media_files += 1
            own_id = _own_id(rel.stem, rel.parent.name)
            if own_id:
                index._record_id(own_id, rel)
                if index_targets:
                    index._index_target(path, own_id)
            else:
                owners[rel] = None

        manifest_started = time.perf_counter()
        manifest_bytes = _read_manifest(root, owners) if owners else 0
        manifest_ms = (time.perf_counter() - manifest_started) * 1000
        index._add_owners(owners, root if index_targets else None)
        logger.info(
            "local_media_scan elapsed_ms=%d media_files=%d unidentified=%d "
            "manifest_ms=%d manifest_read_bytes=%d",
            (time.perf_counter() - started) * 1000,
            media_files,
            len(owners),
            manifest_ms,
            manifest_bytes,
        )
        return index

    def _record_id(self, aweme_id: str, rel: Path) -> None:
        self.ids.add(aweme_id)

    def _add_owners(self, owners: Dict[Path, Optional[str]], root) -> None:
        for rel, owner in owners.items():
            if root is not None:
                self._index_target(root / rel, owner)
                if is_companion(rel.name):
                    continue
            if owner:
                self._record_id(owner, rel)
                continue
            for aweme_id in _AWEME_ID.findall(rel.name):
                self._record_id(aweme_id, rel)
            # 仅认紧邻媒体的默认作品目录，不把作者目录或纯数字合集名当成作品。
            folder = _WORK_FOLDER.fullmatch(rel.parent.name)
            if folder and len(rel.parts) >= 3 and not _FULL_ID_SUFFIX.search(rel.stem):
                self._record_id(folder.group(1), rel)
            self.legacy_names.add(rel)

    def _index_target(self, path: Path, owner: Optional[str]) -> None:
        stem = work_stem(path)
        if not owner:
            suffix = _FULL_ID_SUFFIX.search(stem)
            owner = suffix.group(1) if suffix else None
        self.targets.add(path, stem, owner)
