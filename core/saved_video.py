"""抖音主视频的本次选流结果和落盘规格。"""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from core.ffmpeg import resolve_ffmpeg_path

_PROBE_TIMEOUT_SECONDS = 5
_PARTIAL_TOTAL = re.compile(r"bytes 0+-0+/([0-9]+)", re.IGNORECASE)
_DIMENSIONS = re.compile(r", (\d+)x(\d+)(?=[ ,])")
_FPS = re.compile(r", (\d+(?:\.\d+)?) fps(?:,|$)")
_ROTATED = re.compile(
    r"^(?P<indent> +)Side data:[ \t]*\n(?:(?P=indent)  [^\n]*\n)*?"
    r"(?P=indent)  displaymatrix: rotation of "
    r"-?(?:90|270)(?:\.0+)? degrees[ \t]*$",
    re.MULTILINE,
)


def probe_total(status: int, headers: Mapping[str, str]) -> int:
    if headers.get("Content-Encoding", "").strip().lower() not in ("", "identity"):
        return 0
    if status == 206:
        match = _PARTIAL_TOTAL.fullmatch(headers.get("Content-Range", "").strip())
        return int(match[1]) if match else 0
    length = headers.get("Content-Length", "").strip()
    return int(length) if status == 200 and length.isascii() and length.isdigit() else 0


@dataclass
class VideoChoice:
    """每条作品独享，按成功的候选位置区分源版本与播放版本的镜像。"""

    source_first: bool = False
    playback_reason: Optional[str] = None
    saved_from: Optional[str] = None
    source_bytes: Optional[int] = None

    def record_winner(self, index: int) -> None:
        self.saved_from = "source" if self.source_first and index == 0 else "playback"
        if self.source_first and index > 0:
            self.playback_reason = "source_failed"

    def result(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"source": self.saved_from}
        if self.saved_from == "playback" and self.playback_reason:
            result["reason"] = self.playback_reason
        return result


def _stream_specs(stderr: str) -> Dict[str, Any]:
    # 只读取 map 选中的第一条非封面视频流；copy 输出保留媒体流参数。
    output = stderr.replace("\r\n", "\n").rpartition("Output #0, null, to 'pipe:':")[2]
    stream = re.search(r"^  Stream #0:0[^\n]*: Video: ([^\n]+)", output, re.MULTILINE)
    if not stream:
        return {}
    line = stream[1]
    result = {}
    dimensions = _DIMENSIONS.search(line)
    if dimensions and all(int(value) > 0 for value in dimensions.groups()):
        width, height = map(int, dimensions.groups())
        if _ROTATED.search(output[stream.end() :]):
            width, height = height, width
        result.update(width=width, height=height)
    fps = _FPS.search(line)
    if fps and float(fps[1]) > 0:
        result["fps"] = float(fps[1])
    return result


def inspect_saved_video(path: Path, choice: VideoChoice) -> Dict[str, Any]:
    """在工作线程运行。探测失败仍保留已知来源和真实字节数。"""
    result = choice.result()
    try:
        result["size_bytes"] = path.stat().st_size
        executable = resolve_ffmpeg_path()
        if executable:
            probe = subprocess.run(
                [
                    executable,
                    "-nostdin",
                    "-hide_banner",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-f",
                    "mov",
                    "-i",
                    str(path),
                    "-map",
                    "0:V:0",
                    "-frames:v",
                    "0",
                    "-c",
                    "copy",
                    "-f",
                    "null",
                    "pipe:",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=_PROBE_TIMEOUT_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if probe.returncode == 0:
                result.update(_stream_specs(probe.stderr.decode("utf-8", errors="replace")))
    except (OSError, subprocess.TimeoutExpired):
        pass
    if result.get("reason") == "playback_larger" and (
        choice.source_bytes is None or result.get("size_bytes", 0) <= choice.source_bytes
    ):
        result.pop("reason")
    return result
