from __future__ import annotations

import asyncio
import sys
import time
from importlib.util import find_spec
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import aiofiles

from core.api_client import DouyinAPIClient
from core.downloader_base import BaseDownloader, DownloadResult
from core.homepage_screenshot import request_homepage_screenshot
from core.metadata import build_author_home_url
from core.user_mode_registry import UserModeRegistry
from core.user_modes.base_strategy import (
    PAGE_SIZE,
    PageRequestFailedError,
    fetch_page_folding_bridge_failure,
    page_failure_advice,
)
from core.user_modes.mix_routing import collection_directories
from core.user_modes.music_strategy import MUSIC_MODE_REMOVED_MESSAGE, MusicUserModeStrategy
from core.user_modes.post_strategy import PostPageAuthor
from utils.logger import setup_logger

logger = setup_logger("UserDownloader")

# 合集归属没确认时 post 整个跳过，任务卡片靠这句告诉用户普通作品一条没下。
_POST_SKIPPED_NOTE = "合集归属未确认，普通作品已跳过"
# 空 200 看不出原因：登录信息失效时会这样，也可能是当前网络被抖音拒绝，所以两种都要提。
_AUTHOR_UNKNOWN_HINT = (
    "抖音没有返回作者资料，请稍后重试；一直失败时可以重新登录抖音，或换个网络再试"
)
_BROWSER_DISABLED_REASON = "已在设置中关闭"
# 打包版用 ``--exclude-module=playwright`` 裁掉了浏览器组件，用户装不上；源码
# 运行（含 CLI）时 playwright 只是没装的可选依赖，装上就能用。两句话不能混。
_BROWSER_BACKEND_MISSING_REASON = "当前版本未内置浏览器组件"
_BROWSER_BACKEND_UNINSTALLED_REASON = "未安装浏览器组件（pip install playwright 后重试）"


def _user_info_summary(user_info: Dict[str, Any]) -> Dict[str, Any]:
    safe_keys = (
        "uid",
        "sec_uid",
        "short_id",
        "unique_id",
        "nickname",
        "aweme_count",
        "favoriting_count",
        "follower_count",
        "following_count",
        "total_favorited",
    )
    return {key: user_info.get(key) for key in safe_keys if key in user_info}


class UserDownloader(BaseDownloader):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mode_registry = UserModeRegistry()
        self._mode_strategy_cache: Dict[str, Any] = {}

    async def download(self, parsed_url: Dict[str, Any]) -> DownloadResult:
        download_started = time.monotonic()
        sec_uid = parsed_url.get("sec_uid")
        if not sec_uid:
            raise RuntimeError("无法从链接中解析出用户 ID，请确认链接是否完整")

        modes = self._configured_modes()
        if not self._validate_mode_scope(sec_uid, modes):
            return DownloadResult()
        if set(modes) == {MusicUserModeStrategy.mode_name}:
            # 只勾了已下线的音乐模式：不取作者资料、不截主页图，直接给出下线说明。
            raise PageRequestFailedError(MUSIC_MODE_REMOVED_MESSAGE)

        sec_uid = await self._resolve_self_alias(sec_uid, modes)

        logger.info(
            "User download started: sec_uid=%s modes=%s number=%s increase=%s",
            sec_uid,
            modes,
            self.config.get("number", {}),
            self.config.get("increase", {}),
        )
        user_info = await self._resolve_user_info_logged(sec_uid, modes)
        self._progress_report_author(
            nickname=user_info.get("nickname"),
            sec_uid=user_info.get("sec_uid") or sec_uid,
        )
        await self._save_author_home_url(sec_uid, user_info, modes)
        await self._save_homepage_screenshot(sec_uid, user_info, modes)
        self._progress_update_step("下载模式", f"模式: {', '.join(modes)}")

        result = await self._download_all_modes(modes, sec_uid, user_info)

        logger.info(
            "User download finished: duration_ms=%s total=%s success=%s failed=%s skipped=%s",
            int((time.monotonic() - download_started) * 1000),
            result.total,
            result.success,
            result.failed,
            result.skipped,
        )
        return result

    async def _download_all_modes(
        self, modes: List[str], sec_uid: str, user_info: Dict[str, Any]
    ) -> DownloadResult:
        """依次跑完每个模式；某个模式翻页失败时保住其余模式的成果。

        让异常穿过 ``download()`` 等于把整个 ``result`` 丢掉：server/jobs.py
        只在正常返回分支写计数（docs/spec/gotchas.md「计数器恒为 0」），用户会
        在 500 个文件已经落盘的情况下看到「失败 · 0 项」。改成记下原因后收工，
        与 post 走查的软信号（``incomplete_reason``）语义一致。
        失败的是第一个模式也照样跑剩下的：一个模式被拒绝 / 限流不代表另一个
        模式也拿不到（2026-09-15 日志里 post 失败让 55 条合集根本没跑）。
        唯一的例外是同勾 mix 与 post：合集归属没确认（扫描硬失败，或软中断留下
        ``incomplete_reason``）时只跳过 post，免得把未知成员误存进作品目录；
        like / music 等与归属无关的模式照常运行，跳过的事实写进 ``incomplete_reason``。
        全部跑完仍一条没拿到才抛第一个硬失败——否则就成了更糟的「成功 0 项」。
        """
        result = DownloadResult()
        seen_aweme_ids: Set[str] = set()
        first_failure: Optional[PageRequestFailedError] = None
        mix_failed = post_skipped = False
        # 合集归属先确定，与界面勾选顺序无关。
        if "mix" in modes:
            modes = ["mix"] + [mode for mode in modes if mode != "mix"]
        for mode in modes:
            if mode == "post" and "mix" in modes and (mix_failed or self._mix_scan_incomplete()):
                logger.warning("User mode skipped: mode=post reason=mix ownership unconfirmed")
                post_skipped = True
                continue
            try:
                mode_result = await self._download_mode_logged(
                    mode, sec_uid, user_info, seen_aweme_ids
                )
            except PageRequestFailedError as exc:
                logger.warning("User mode aborted by a failed page: mode=%s reason=%s", mode, exc)
                first_failure = first_failure or exc
                mix_failed = mix_failed or mode == "mix"
                continue
            if mode_result is not None:
                self._merge_result(result, mode_result)
        return self._settle_modes(result, first_failure, post_skipped)

    def _mix_scan_incomplete(self) -> bool:
        strategy = self._mode_strategy_cache.get("mix")
        return bool(getattr(strategy, "incomplete_reason", None))

    @staticmethod
    def _settle_modes(
        result: DownloadResult,
        first_failure: Optional[PageRequestFailedError],
        post_skipped: bool,
    ) -> DownloadResult:
        if first_failure is not None:
            if result.total <= 0:
                raise first_failure
            # 硬失败的原因要盖过软提示（后者只是「没取全」，前者是「这个模式整个没跑成」）。
            result.incomplete_reason = str(first_failure)
        if post_skipped:
            reasons = [result.incomplete_reason, _POST_SKIPPED_NOTE]
            result.incomplete_reason = "；".join(reason for reason in reasons if reason)
        return result

    async def _resolve_self_alias(self, sec_uid: str, modes: List[str]) -> str:
        """把 ``/user/self`` 里的 ``self`` 换成登录账号真实 sec_uid。

        抖音网页版自己主页的地址栏形态是 ``/user/self``，``self`` 是"当前
        登录者"的别名而不是 sec_uid：直接透传给
        ``/aweme/v1/web/user/profile/other/?sec_user_id=self`` 会拿到
        ``status_code=2 UserId不合法``、``user={}``，旧代码把这个空结果当成
        "用户信息拿不到"，抛出误导性的 Cookie 失效错误。

        收藏夹模式（collect/collectmix）按 cookie 身份分页，不需要真实
        sec_uid，保持 ``self`` 原样走既有分支。
        """
        if sec_uid != "self":
            return sec_uid

        normalized_modes = {str(mode or "").strip() for mode in modes}
        if normalized_modes.issubset(self.SELF_COLLECT_MODES):
            return sec_uid

        self._progress_update_step("识别账号", "解析当前登录账号主页")
        try:
            self_info = await self.api_client.get_self_info()
        except Exception as exc:  # noqa: BLE001 - 任何失败都归为"解析不出账号"
            logger.warning("Resolve /user/self failed: %s", exc)
            self_info = None

        resolved = str((self_info or {}).get("sec_uid") or "").strip()
        if not resolved:
            raise RuntimeError(
                "无法识别当前登录账号，请重新登录抖音，"
                "或改用自己主页的完整链接（形如 https://www.douyin.com/user/MS4w...）"
            )
        logger.info("Resolved /user/self alias: sec_uid=%s", resolved)
        return resolved

    async def _save_author_home_url(
        self,
        sec_uid: str,
        user_info: Dict[str, Any],
        modes: List[str],
    ) -> None:
        if not self._as_bool(self.config.get("author_url", False)):
            return

        normalized_modes = {str(mode or "").strip() for mode in modes}
        if sec_uid == "self" or normalized_modes.issubset(self.SELF_COLLECT_MODES):
            return

        effective_sec_uid = str(user_info.get("sec_uid") or sec_uid).strip()
        author_url = build_author_home_url(effective_sec_uid)
        if not author_url or effective_sec_uid == "self":
            logger.warning("Author homepage URL skipped because sec_uid is unavailable")
            return

        author_name = str(user_info.get("nickname") or "unknown")
        try:
            author_dir = self.file_manager.get_author_dir(
                author_name,
                author_sec_uid=effective_sec_uid,
                author_dir_style=self.config.get("author_dir") or "nickname",
            )
            async with aiofiles.open(
                (author_dir / "author_url.txt").resolve(), "w", encoding="utf-8"
            ) as output:
                await output.write(f"{author_url}\n")
        except Exception as exc:
            logger.warning("Author homepage URL failed for %s: %s", effective_sec_uid, exc)

    async def _save_homepage_screenshot(
        self,
        sec_uid: str,
        user_info: Dict[str, Any],
        modes: List[str],
    ) -> None:
        if not self._as_bool(self.config.get("homepage_screenshot", False)):
            return

        normalized_modes = {str(mode or "").strip() for mode in modes}
        if sec_uid == "self" or normalized_modes.issubset(self.SELF_COLLECT_MODES):
            return

        effective_sec_uid = str(user_info.get("sec_uid") or sec_uid).strip()
        if not effective_sec_uid or effective_sec_uid == "self":
            logger.warning("Homepage screenshot skipped because sec_uid is unavailable")
            return

        author_name = str(user_info.get("nickname") or "unknown")
        try:
            author_dir = self.file_manager.get_author_dir(
                author_name,
                author_sec_uid=effective_sec_uid,
                author_dir_style=self.config.get("author_dir") or "nickname",
            )
            await request_homepage_screenshot(
                self.api_client, author_dir, effective_sec_uid, profile=user_info
            )
        except Exception as exc:
            logger.warning("Homepage screenshot failed for %s: %s", effective_sec_uid, exc)

    def _configured_modes(self) -> List[str]:
        modes_config = self.config.get("mode", ["post"])
        if isinstance(modes_config, str):
            return [modes_config]
        if isinstance(modes_config, list):
            return [str(mode).strip() for mode in modes_config if str(mode).strip()]
        return ["post"]

    async def _resolve_user_info_logged(self, sec_uid: str, modes: List[str]) -> Dict[str, Any]:
        started = time.monotonic()
        user_info = await self._resolve_user_info(sec_uid, modes)
        failure = ""
        if not user_info:
            user_info, failure = await self._recover_user_info(sec_uid)
        if not user_info:
            logger.error(
                "Failed to get user info: sec_uid=%s duration_ms=%s",
                sec_uid,
                int((time.monotonic() - started) * 1000),
            )
            raise RuntimeError(f"获取用户信息失败：{failure}")
        logger.info(
            "User info resolved: duration_ms=%s summary=%s",
            int((time.monotonic() - started) * 1000),
            _user_info_summary(user_info),
        )
        return user_info

    async def _recover_user_info(self, sec_uid: str) -> Tuple[Optional[Dict[str, Any]], str]:
        """资料接口直连拿不到时的两条退路；都不行则返回 ``(None, 原因)``。

        主页下载只用资料里的昵称建目录，作品列表走的是另一条通道：直连一直被回空
        200 时列表照样能读，不该因此一条都不下。
        """
        profile = await fetch_page_folding_bridge_failure(
            self.api_client.get_user_info_via_page, sec_uid
        )
        if profile:
            return profile, ""
        await self.rate_limiter.acquire()
        page = await fetch_page_folding_bridge_failure(
            self.api_client.get_user_post, sec_uid, 0, PAGE_SIZE
        )
        for item in page.get("items") or []:
            author = item.get("author") or {}
            # sec_uid 不对时抖音会回登录账号自己的作品，不能拿它的昵称建目录。
            if author.get("sec_uid") == sec_uid and author.get("nickname"):
                return PostPageAuthor(author, page), ""
        # 页面通道失败折成的空 payload 本身就是 raw，没有外面那层。
        return None, page_failure_advice(page or {"raw": page}) or _AUTHOR_UNKNOWN_HINT

    async def _download_mode_logged(
        self,
        mode: str,
        sec_uid: str,
        user_info: Dict[str, Any],
        seen_aweme_ids: Set[str],
    ) -> Optional[DownloadResult]:
        strategy = self._get_mode_strategy(mode)
        if strategy is None:
            logger.warning("Unsupported user mode: %s", mode)
            return None
        self._progress_update_step("下载模式", f"开始处理 {mode} 作品")
        started = time.monotonic()
        logger.info("User mode started: mode=%s strategy=%s", mode, type(strategy).__name__)
        result = await strategy.download_mode(sec_uid, user_info, seen_aweme_ids=seen_aweme_ids)
        # 列表被限流截断时 failed 恒为 0，任务会被判成 SUCCESS；把策略记下
        # 的原因搬到结果上，让宿主任务有机会告诉用户「这次没取全」。
        incomplete_reason = getattr(strategy, "incomplete_reason", None)
        if incomplete_reason:
            result.incomplete_reason = str(incomplete_reason)
            logger.warning(
                "User mode returned an incomplete listing: mode=%s reason=%s",
                mode,
                incomplete_reason,
            )
        logger.info(
            "User mode finished: mode=%s duration_ms=%s total=%s success=%s "
            "failed=%s skipped=%s unique_seen=%s",
            mode,
            int((time.monotonic() - started) * 1000),
            result.total,
            result.success,
            result.failed,
            result.skipped,
            len(seen_aweme_ids),
        )
        return result

    @staticmethod
    def _merge_result(target: DownloadResult, source: DownloadResult) -> None:
        target.total += source.total
        target.success += source.success
        target.failed += source.failed
        target.skipped += source.skipped
        if source.incomplete_reason and not target.incomplete_reason:
            target.incomplete_reason = source.incomplete_reason

    def _validate_mode_scope(self, sec_uid: str, modes: List[str]) -> bool:
        normalized_modes = {str(mode or "").strip() for mode in modes}
        has_collect_mode = bool(normalized_modes & self.SELF_COLLECT_MODES)
        has_regular_mode = bool(normalized_modes - self.SELF_COLLECT_MODES)

        if has_collect_mode and sec_uid != "self":
            # Desktop "我的内容 / 下载本收藏夹" sends the real self sec_uid
            # together with a ``collects_id`` filter — by the time the
            # request reaches here the sidecar has already verified via
            # the cookie scope (``_resolve_viewer_sec_uid``) that the
            # caller is the logged-in user, so a real sec_uid + collect
            # mode + collects_id is the legit my-content path. Without
            # this branch ``download()`` would short-circuit and produce
            # an empty DownloadResult, which the JobManager renders as
            # the silent "已完成 0 项" failure.
            collects_id = (str(self.config.get("collects_id") or "")).strip()
            if not collects_id:
                logger.error(
                    "Modes collect/collectmix only support "
                    "/user/self?showTab=favorite_collection or "
                    "my-content 下载本收藏夹 (collects_id required)"
                )
                return False
        if has_collect_mode and has_regular_mode:
            logger.error("Modes collect/collectmix cannot be combined with post/like/mix/music")
            return False
        return True

    def _filter_pinned_items(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if self._download_pinned_enabled():
            return items
        return [item for item in items if not self._is_pinned_aweme(item)]

    def _download_pinned_enabled(self) -> bool:
        return self._as_bool(self.config.get("download_pinned", False))

    @staticmethod
    def _is_pinned_aweme(item: Dict[str, Any]) -> bool:
        value = item.get("is_top")
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    async def _resolve_user_info(self, sec_uid: str, modes: List[str]) -> Optional[Dict[str, Any]]:
        normalized_modes = {str(mode or "").strip() for mode in modes}
        if sec_uid == "self" and normalized_modes.issubset(self.SELF_COLLECT_MODES):
            self._progress_update_step("获取作者信息", "使用当前登录账号收藏夹上下文")
            return {
                "uid": "self",
                "sec_uid": "self",
                "nickname": "self",
            }

        # Desktop my-content "下载本收藏夹" path: real sec_uid + collect
        # mode + collects_id filter. The cookie scope upstream already
        # guarantees this is the viewer themselves, so we can skip the
        # network round-trip via ``api_client.get_user_info``.
        if (
            normalized_modes.issubset(self.SELF_COLLECT_MODES)
            and (str(self.config.get("collects_id") or "")).strip()
        ):
            self._progress_update_step("获取作者信息", "使用当前登录账号收藏夹上下文")
            return {
                "uid": sec_uid,
                "sec_uid": sec_uid,
                "nickname": "self",
            }

        self._progress_update_step("获取作者信息", f"sec_uid={sec_uid}")
        return await self.api_client.get_user_info(sec_uid)

    def _get_mode_strategy(self, mode: str):
        normalized_mode = (mode or "").strip()

        # The "collect" strategy supports an optional ``collects_id`` filter
        # that constrains paging to a single folder (desktop "我的收藏 / 下载
        # 本收藏夹"). When the filter is set we bypass the cache so the next
        # call with a different (or absent) filter doesn't reuse a stale
        # strategy bound to the previous folder. The no-filter path keeps
        # caching to preserve the existing CLI behaviour.
        if normalized_mode == "collect":
            return self._make_collect_strategy()

        if normalized_mode in self._mode_strategy_cache:
            return self._mode_strategy_cache[normalized_mode]

        strategy_cls = self.mode_registry.get(normalized_mode)
        if strategy_cls is None:
            return None

        strategy = strategy_cls(self)
        self._mode_strategy_cache[normalized_mode] = strategy
        return strategy

    def _make_collect_strategy(self):
        """Construct the collect strategy, threading ``collects_id`` from
        the per-job config when present. Caches only the no-filter path
        (matching the historic CLI behaviour) so a subsequent call with a
        different filter doesn't pick up a stale binding.
        """
        strategy_cls = self.mode_registry.get("collect")
        if strategy_cls is None:
            return None

        raw_filter = self.config.get("collects_id")
        collects_id = (str(raw_filter).strip() if raw_filter is not None else "") or None

        if collects_id is None:
            cached = self._mode_strategy_cache.get("collect")
            if cached is not None:
                return cached
            strategy = strategy_cls(self)
            self._mode_strategy_cache["collect"] = strategy
            return strategy

        # Filtered path is request-scoped — never cached.
        return strategy_cls(self, collects_id=collects_id)

    async def _flush_completed_awemes(self, rows: List[Dict[str, Any]]) -> None:
        # 收尾可能正在等待数据库写锁。事务完成后再向上层传播取消。
        write = asyncio.create_task(self.database.add_aweme_batch(rows))
        cancelled = False
        while not write.done():
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                cancelled = True
        write.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _download_mode_items(
        self,
        mode: str,
        items: List[Dict[str, Any]],
        author_name: str,
        seen_aweme_ids: Optional[Set[str]] = None,
        *,
        author_sec_uid: Optional[str] = None,
    ) -> DownloadResult:
        if seen_aweme_ids is None:
            seen_aweme_ids = set()
        deduped_items: List[Dict[str, Any]] = []
        local_seen: Set[str] = set()

        for item in items:
            aweme_id = str(item.get("aweme_id") or "").strip()
            if not aweme_id:
                continue
            if aweme_id in seen_aweme_ids or aweme_id in local_seen:
                continue
            local_seen.add(aweme_id)
            seen_aweme_ids.add(aweme_id)
            deduped_items.append(item)

        result = DownloadResult()
        result.total = len(deduped_items)
        self._progress_set_item_total(result.total, "作品待下载")
        self._progress_update_step("下载作品", f"待处理 {result.total} 条")

        # Accumulate per-aweme DB records and flush in a single transaction
        # at the end — avoids one fsync per item across the whole batch.
        db_batch: Optional[List[Dict[str, Any]]] = [] if self.database else None
        increase_config = self.config.get("increase", {})
        force_download = (
            isinstance(increase_config, dict)
            and mode in increase_config
            and not bool(increase_config.get(mode))
        )

        async def _process_aweme(item: Dict[str, Any]):
            aweme_id = item.get("aweme_id")
            collection_dir = (
                collection_directories(self).get(str(aweme_id)) if mode == "mix" else None
            )
            collection_options = {"collection_dir": collection_dir} if collection_dir else {}
            if not await self._should_download(
                str(aweme_id or ""),
                force=force_download,
                aweme=item,
                author_name=author_name,
                mode=mode,
                author_sec_uid=author_sec_uid,
                **collection_options,
            ):
                saved = await self._collect_comments_for_existing_aweme(
                    item,
                    author_name,
                    mode,
                    author_sec_uid=author_sec_uid,
                    **collection_options,
                )
                status = "success" if saved else "skipped"
                self._progress_advance_item(status, str(aweme_id or "unknown"))
                return {"status": status, "aweme_id": aweme_id}

            success = await self._download_aweme_assets(
                item,
                author_name,
                mode=mode,
                db_batch=db_batch,
                author_sec_uid=author_sec_uid,
                **collection_options,
            )
            status = "success" if success else "failed"
            self._progress_advance_item(status, str(aweme_id or "unknown"))
            return {
                "status": status,
                "aweme_id": aweme_id,
            }

        try:
            download_results = await self.queue_manager.download_batch(
                _process_aweme, deduped_items
            )
        finally:
            # 队列取消也保留已经落盘的作品和规格。
            if db_batch:
                await self._flush_completed_awemes(db_batch)

        # download_batch 按 items 顺序回结果，异常条目只剩异常对象，靠 zip 找回 id。
        for item, entry in zip(deduped_items, download_results):
            status = entry.get("status") if isinstance(entry, dict) else None
            if status == "success":
                result.success += 1
            elif status == "failed":
                result.failed += 1
            elif status == "skipped":
                result.skipped += 1
            else:
                result.failed += 1
                self._settle_crashed_item(item, entry)

        return result

    # 向后兼容：旧测试仍直接调用 post 下载入口。
    async def _download_user_post(self, sec_uid: str, user_info: Dict[str, Any]) -> DownloadResult:
        strategy = self._get_mode_strategy("post")
        if strategy is None:
            return DownloadResult()
        return await strategy.download_mode(sec_uid, user_info, seen_aweme_ids=set())

    async def _recover_user_post_with_browser(
        self,
        sec_uid: str,
        user_info: Dict[str, Any],
        aweme_list: List[Dict[str, Any]],
        *,
        item_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]] = None,
    ) -> None:
        unavailable_reason = self._browser_recovery_unavailable_reason()
        if unavailable_reason:
            self._progress_update_step("拉取作品列表", f"浏览器回补不可用（{unavailable_reason}）")
            logger.warning("Browser fallback skipped: %s", unavailable_reason)
            return

        browser_cfg = self.config.get("browser_fallback", {}) or {}
        number_limit = self.config.get("number", {}).get("post", 0)
        # 在分页受限场景下，user_info.aweme_count 常常不可靠（经常只返回 20）
        # 媒体筛选需要先拿到详情才能判断，不能用原始 ID 数提前截断。
        expected_count = 0 if item_filter else int(number_limit or 0)
        if self._post_recovery_limit_reached(aweme_list, number_limit, item_filter):
            logger.info(
                "Browser fallback skipped: number limit reached existing=%s limit=%s",
                len(aweme_list),
                number_limit,
            )
            return

        fallback_started = time.monotonic()
        logger.info(
            "Browser fallback started: existing=%s expected_count=%s headless=%s "
            "max_scrolls=%s idle_rounds=%s timeout_s=%s",
            len(aweme_list),
            expected_count,
            bool(browser_cfg.get("headless", False)),
            int(browser_cfg.get("max_scrolls", 240) or 240),
            int(browser_cfg.get("idle_rounds", 8) or 8),
            int(browser_cfg.get("wait_timeout_seconds", 600) or 600),
        )
        try:
            browser_aweme_ids = await self.api_client.collect_user_post_ids_via_browser(
                sec_uid,
                expected_count=expected_count,
                headless=bool(browser_cfg.get("headless", False)),
                max_scrolls=int(browser_cfg.get("max_scrolls", 240) or 240),
                idle_rounds=int(browser_cfg.get("idle_rounds", 8) or 8),
                wait_timeout_seconds=int(browser_cfg.get("wait_timeout_seconds", 600) or 600),
            )
        except Exception:
            logger.exception(
                "Browser fallback failed: duration_ms=%s",
                int((time.monotonic() - fallback_started) * 1000),
            )
            return

        browser_aweme_items: Dict[str, Dict[str, Any]] = {}
        browser_post_stats: Dict[str, int] = {}
        if hasattr(self.api_client, "pop_browser_post_aweme_items"):
            try:
                browser_aweme_items = self.api_client.pop_browser_post_aweme_items() or {}
            except Exception as exc:
                logger.debug("Fetch browser post items skipped: %s", exc)
        if hasattr(self.api_client, "pop_browser_post_stats"):
            try:
                browser_post_stats = self.api_client.pop_browser_post_stats() or {}
            except Exception as exc:
                logger.debug("Fetch browser post stats skipped: %s", exc)

        if not browser_aweme_ids:
            logger.warning(
                "Browser fallback returned no aweme_id: duration_ms=%s stats=%s",
                int((time.monotonic() - fallback_started) * 1000),
                browser_post_stats,
            )
            return

        existing_ids = {str(item.get("aweme_id")) for item in aweme_list if item.get("aweme_id")}
        missing_ids = [aweme_id for aweme_id in browser_aweme_ids if aweme_id not in existing_ids]
        if not missing_ids:
            logger.info(
                "Browser fallback found no missing items: browser_ids=%s existing=%s "
                "duration_ms=%s",
                len(browser_aweme_ids),
                len(existing_ids),
                int((time.monotonic() - fallback_started) * 1000),
            )
            return

        logger.warning(
            "Recovering aweme details from browser list, missing count=%s",
            len(missing_ids),
        )
        detail_failed = 0
        detail_success = 0
        reused_from_browser_items = 0
        total_missing = len(missing_ids)
        for index, aweme_id in enumerate(missing_ids, start=1):
            if self._post_recovery_limit_reached(aweme_list, number_limit, item_filter):
                break

            if index == 1 or index == total_missing or index % 5 == 0:
                self._progress_update_step("浏览器回补", f"补全详情 {index}/{total_missing}")

            detail = browser_aweme_items.get(str(aweme_id))
            if not detail:
                try:
                    await self.rate_limiter.acquire()
                    detail = await self.api_client.get_video_detail(aweme_id, suppress_error=True)
                except Exception as exc:
                    detail_failed += 1
                    logger.warning(
                        "Browser fallback detail fetch failed for aweme_id=%s: %s",
                        aweme_id,
                        exc,
                    )
                    continue
                if detail:
                    detail_success += 1
            else:
                reused_from_browser_items += 1
            if not detail:
                detail_failed += 1
                continue
            author = detail.get("author", {}) if isinstance(detail, dict) else {}
            detail_sec_uid = author.get("sec_uid") if isinstance(author, dict) else None
            if detail_sec_uid and str(detail_sec_uid) != str(sec_uid):
                logger.warning(
                    "Skip aweme_id=%s due to mismatched sec_uid (%s)",
                    aweme_id,
                    detail_sec_uid,
                )
                continue
            aweme_list.append(detail)

        self._progress_update_step(
            "浏览器回补",
            f"回补完成，复用 {reused_from_browser_items}，补拉成功 {detail_success}，失败 {detail_failed}",
        )
        logger.warning(
            "Browser fallback summary: duration_ms=%s merged_ids=%s selected_ids=%s "
            "post_items=%s post_pages=%s reused=%s detail_success=%s detail_failed=%s",
            int((time.monotonic() - fallback_started) * 1000),
            browser_post_stats.get("merged_ids", 0),
            browser_post_stats.get("selected_ids", len(browser_aweme_ids)),
            browser_post_stats.get("post_items", len(browser_aweme_items)),
            browser_post_stats.get("post_pages", 0),
            reused_from_browser_items,
            detail_success,
            detail_failed,
        )
        if detail_failed > 0:
            logger.warning(
                "Browser fallback detail fetch failed: %s/%s",
                detail_failed,
                total_missing,
            )

    def _browser_recovery_unavailable_reason(self) -> Optional[str]:
        """浏览器回补不可用时给出人话原因，可用时返回 None。"""
        browser_cfg = self.config.get("browser_fallback", {}) or {}
        if not browser_cfg.get("enabled", True):
            return _BROWSER_DISABLED_REASON
        if self._browser_backend_missing():
            return self._browser_backend_missing_reason()
        return None

    @staticmethod
    def _browser_backend_missing_reason() -> str:
        if getattr(sys, "frozen", False):
            return _BROWSER_BACKEND_MISSING_REASON
        return _BROWSER_BACKEND_UNINSTALLED_REASON

    def _browser_backend_missing(self) -> bool:
        """真实 api_client 的回补依赖 playwright，发行版构建用
        ``--exclude-module=playwright`` 把它裁掉了，运行时只会 ImportError
        后返回空列表。测试 / 自定义客户端自带采集实现，不受此限。
        """
        if not isinstance(self.api_client, DouyinAPIClient):
            return False
        return find_spec("playwright") is None

    @staticmethod
    def _post_recovery_limit_reached(
        items: List[Dict[str, Any]],
        number_limit: Any,
        item_filter: Optional[Callable[[List[Dict[str, Any]]], List[Dict[str, Any]]]],
    ) -> bool:
        limit = int(number_limit or 0)
        if limit <= 0:
            return False
        eligible_items = item_filter(items) if item_filter else items
        return len(eligible_items) >= limit
