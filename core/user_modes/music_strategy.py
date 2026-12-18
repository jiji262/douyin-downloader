from __future__ import annotations

from typing import Any, Dict, List

from core.user_modes.base_strategy import BaseUserModeStrategy, PageRequestFailedError
from utils.logger import setup_logger

logger = setup_logger("MusicUserModeStrategy")

# 2026-12-18 实测 /aweme/v1/web/music/list/ 回 404 "Unsupported path(Janus)"，
# 抖音网页端代码里也已没有作者音乐列表接口；保留模式名以兼容旧配置，直接按下线处理。
MUSIC_MODE_REMOVED_MESSAGE = (
    "抖音已下线作者主页的音乐列表，「音乐」模式已无法使用；单个音乐请改用音乐链接下载"
)


class MusicUserModeStrategy(BaseUserModeStrategy):
    mode_name = "music"

    async def collect_items(self, sec_uid: str, user_info: Dict[str, Any]) -> List[Dict[str, Any]]:
        logger.warning("User music mode retired by Douyin: sec_uid=%s", sec_uid)
        # PageRequestFailedError 让 UserDownloader 保住同勾的其他模式。
        raise PageRequestFailedError(MUSIC_MODE_REMOVED_MESSAGE)
