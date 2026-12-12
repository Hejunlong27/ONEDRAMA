"""媒体探测（ffprobe 封装）。

★ 这是基础项目 MoneyPrinterTurbo 的一个 P0 缺口：全仓库没有 ffprobe，
媒体元数据完全依赖 MoviePy 推算，无法独立判定产物是否合格。

规范要求（§11.2 / §12.3 / §12.4）：
- 音频完成后**必须**用 ffprobe 读实际时长，禁止按字数推算时间线。
- 最终成片必须用 ffprobe 校验分辨率/帧率/时长/音轨。
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT_FFPROBE = "ffprobe"


class ProbeError(RuntimeError):
    """ffprobe 执行失败或产物不可解析。"""


@dataclass(slots=True)
class MediaInfo:
    path: Path
    duration_seconds: float | None
    codec_name: str | None
    sample_rate: int | None
    channels: int | None
    width: int | None
    height: int | None
    fps: float | None
    size_bytes: int
    container: str | None
    has_audio: bool
    has_video: bool

    @property
    def resolution(self) -> str | None:
        if self.width and self.height:
            return f"{self.width}x{self.height}"
        return None


def _parse_fraction(value: str | None) -> float | None:
    if not value or value in ("0/0", "N/A"):
        return None
    if "/" in value:
        num, _, den = value.partition("/")
        try:
            d = float(den)
            return float(num) / d if d else None
        except ValueError:
            return None
    try:
        return float(value)
    except ValueError:
        return None


def probe(path: str | Path, ffprobe_bin: str = DEFAULT_FFPROBE) -> MediaInfo:
    """读取媒体文件的真实元数据。文件不存在或不合法时抛 ProbeError。"""
    p = Path(path)
    if not p.exists():
        raise ProbeError(f"file not found: {p}")
    if p.stat().st_size == 0:
        raise ProbeError(f"file is empty: {p}")

    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(p),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except FileNotFoundError as exc:  # ffprobe 未安装
        raise ProbeError(f"ffprobe not found: {ffprobe_bin}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(f"ffprobe timed out on {p}") from exc

    if proc.returncode != 0:
        raise ProbeError(f"ffprobe failed ({proc.returncode}): {proc.stderr.strip()[:300]}")

    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ProbeError(f"ffprobe returned unparsable output for {p}") from exc

    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    video = next((s for s in streams if s.get("codec_type") == "video"), None)

    duration = None
    for src in (fmt.get("duration"), (video or {}).get("duration"), (audio or {}).get("duration")):
        try:
            duration = float(src)
            break
        except (TypeError, ValueError):
            continue

    sample_rate = None
    channels = None
    if audio:
        try:
            sample_rate = int(audio.get("sample_rate"))
        except (TypeError, ValueError):
            sample_rate = None
        channels = audio.get("channels")

    fps = None
    if video:
        fps = _parse_fraction(video.get("avg_frame_rate")) or _parse_fraction(
            video.get("r_frame_rate")
        )

    return MediaInfo(
        path=p,
        duration_seconds=duration,
        codec_name=(video or audio or {}).get("codec_name"),
        sample_rate=sample_rate,
        channels=channels,
        width=video.get("width") if video else None,
        height=video.get("height") if video else None,
        fps=fps,
        size_bytes=p.stat().st_size,
        container=fmt.get("format_name"),
        has_audio=audio is not None,
        has_video=video is not None,
    )
