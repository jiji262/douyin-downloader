"""抖音视频、音乐和直播共用的输出目录与文件名规划。"""

import asyncio
import os
import re
import sys
import threading
import unicodedata
from contextlib import asynccontextmanager
from pathlib import Path
from weakref import WeakSet

from utils.naming import DEFAULT_FILE_TEMPLATE, DEFAULT_FOLDER_TEMPLATE
from utils.naming_limits import PathLimits, fit_names

_COMPANIONS = ("_data.json", "_comments.json", "_cover.jpg", "_avatar.jpg", "_music.mp3")
_GALLERY_IMAGE = re.compile(r"_[1-9]\d*$")
_LIVE_CLIP = re.compile(r"_live_[1-9]\d*$")


def is_companion(name):
    return name.lower().endswith(_COMPANIONS)


def work_stem(path):
    if is_companion(path.name):
        return path.stem.rsplit("_", 1)[0]
    if path.suffix.lower() in {".mov", ".mp4"}:
        return _LIVE_CLIP.sub("", path.stem)
    if path.suffix.lower() in {".mp3", ".m4a"}:
        return path.stem
    return _GALLERY_IMAGE.sub("", path.stem)


def _key(path):
    text = str(path.absolute())
    if sys.platform == "darwin":
        return unicodedata.normalize("NFC", text).casefold()
    return os.path.normcase(text)


# 不同下载任务各有扫描快照，但可能同时往同一目录写文件。
_WRITING = {}
_SCANS = WeakSet()
_SCANS_LOCK = threading.Lock()


class OutputTargets:
    """同一目录、同一文件名前缀下，主媒体、图集和附件共用一个作品 ID。"""

    def __init__(self):
        self.owners = {}
        self.companions = {}
        self.ids = set()
        self.gallery_endings = {}
        self.root = None

    def track(self, root):
        # 扫描在工作线程里开始。同目录的其他任务写完时，更新仍在使用的扫描结果。
        self.root = _key(root)
        with _SCANS_LOCK:
            _SCANS.add(self)

    def add(self, path, stem, owner):
        key = _key(path.parent / stem)
        companion = is_companion(path.name)
        if owner:
            table = self.companions if companion else self.owners
            table.setdefault(key, set()).add(owner)
            self.ids.add(owner)
        if stem == path.stem or companion:
            return
        self.gallery_endings.setdefault(key, set()).add(path.name[len(stem) :])
        # 普通视频的标题也可能恰好以 _live_1 结尾，完整路径同样有人占用。
        if owner and path.suffix.lower() == ".mp4":
            self.owners.setdefault(_key(path.with_suffix("")), set()).add(owner)

    def owners_of(self, path):
        key = _key(path)
        active = _WRITING.get(key)
        if active:
            return (active[0],)
        # 旧版强制重下可能只覆盖视频，残留附件不能改变主媒体归属。
        return self.owners.get(key) or self.companions.get(key, ())

    def claim_existing(self, path, aweme_id):
        # 无清单的旧文件只可让一条作品跳过。临时归属只在本轮有效，不写入清单。
        current = self.owners_of(path)
        if current:
            return aweme_id in current
        self.owners[_key(path)] = {aweme_id}
        return True

    def existing(self, context, is_nonempty):
        directory, stem = context["save_dir"], context["file_stem"]
        endings = (
            (".mp4",)
            if context["media_type"] == "video"
            else self.gallery_endings.get(_key(directory / stem), ())
        )
        # 由目标卷判断不同大小写是否为同一文件。
        return any(is_nonempty(directory / (stem + end)) for end in endings)

    def remember(self, context):
        key = _key(context["save_dir"] / context["file_stem"])
        if self.root is None:
            return
        owner = str(context["aweme_id"])
        with _SCANS_LOCK:
            for scan in _SCANS:
                if scan.root == self.root:
                    scan.owners.setdefault(key, set()).add(owner)
                    scan.ids.add(owner)

    @asynccontextmanager
    async def writing(self, context):
        # 选名和占用之间不能 await，否则并发作品会写同一个 .tmp。
        key = _key(context["save_dir"] / context["file_stem"])
        owner = str(context["aweme_id"])
        # 同一作品被两个任务强制重下时，串行使用同一个临时文件。
        while key in _WRITING:
            current, finished = _WRITING[key]
            if current != owner:
                raise FileExistsError("目标已被另一条作品占用")
            await finished.wait()
        finished = asyncio.Event()
        _WRITING[key] = owner, finished
        try:
            yield
        finally:
            _WRITING.pop(key, None)
            finished.set()


def _directory_budgets(parent, suffixes):
    limits = PathLimits.for_directory(parent)
    roots = dict.fromkeys((parent.absolute(), parent.resolve()))
    return [(root, limits, suffixes) for root in roots]


def _output_budgets(file_manager, config, parent, *, suffixes, with_transcript):
    budgets = _directory_budgets(parent, suffixes)
    transcript_config = config.get("transcript") or {}
    transcript_root = str(transcript_config.get("output_dir", "")).strip()
    if with_transcript and transcript_config.get("enabled") and transcript_root:
        try:
            relative = parent.resolve().relative_to(file_manager.base_path.resolve())
        except (OSError, ValueError):
            # 与 TranscriptManager.resolve_output_dir 一致:镜像失败回到视频目录。
            return budgets
        transcript_parent = (Path(transcript_root) / relative).absolute()
        budgets.extend(_directory_budgets(transcript_parent, (".transcript.json",)))
    return budgets


def plan_output_paths(
    *,
    file_manager,
    config,
    context,
    mode,
    author_name=None,
    author_sec_uid=None,
    collection_dir=None,
    with_transcript=False,
    create=True,
    targets=None,
    suffixes=(".mp4.tmp", ".transcript.json", "_comments.json"),
):
    # author_name 是目录归属的作者，可以和模板里的 {author} 不同（自己的收藏夹
    # 归到 self/，文件名用作品作者）；不传时沿用模板上下文里的作者。
    parent = file_manager.get_save_path(
        author_name=context.get("author", "") if author_name is None else author_name,
        mode=mode,
        folderstyle=False,
        author_sec_uid=author_sec_uid,
        author_dir_style=config.get("author_dir") or "nickname",
        group_by_mode=config.get("group_by_mode", True),
        collection_dir=collection_dir,
        create=create,
    )
    templates = {"file": config.get("filename_template") or DEFAULT_FILE_TEMPLATE}
    if config.get("folderstyle", True):
        templates["folder"] = config.get("folder_template") or DEFAULT_FOLDER_TEMPLATE
    budgets = _output_budgets(
        file_manager,
        config,
        parent,
        suffixes=suffixes,
        with_transcript=with_transcript,
    )
    directory, stem = _choose_names(parent, templates, context, budgets=budgets, targets=targets)
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory, stem


def _choose_names(parent, templates, context, *, budgets, targets):
    def render(file_template):
        names = fit_names(
            {**templates, "file": file_template},
            context,
            lambda names: all(
                limits.fits(root, names, suffixes=endings) for root, limits, endings in budgets
            ),
            fallback="{0}_{1}".format(context.get("date", ""), context.get("id", "")),
        )
        return parent / names.get("folder", ""), names["file"]

    template = templates["file"]
    original = render(template)
    if targets is None or template == DEFAULT_FILE_TEMPLATE:
        return original
    return _available_name(original, context["id"], targets, render=render, template=template)


def _available_name(original, aweme_id, targets, *, render, template):
    directory, stem = original
    owners = targets.owners_of(directory / stem)
    if aweme_id in owners or (not owners and aweme_id not in targets.ids):
        return original
    # 重算长度预算；若原名已被移走，补评论和强制重下仍要认出原来的带 ID 文件。
    seen = {original}
    number = 1
    while True:
        tag = "" if number == 1 else f"_{number}"
        candidate = render(template + tag + "_{id}")
        if candidate in seen:
            if not owners:
                return original
            raise ValueError("保存目录过深，无法为同名作品生成独立文件名")
        seen.add(candidate)
        other = targets.owners_of(candidate[0] / candidate[1])
        if aweme_id in other:
            return candidate
        if not other:
            return candidate if owners else original
        number += 1
