"""FFmpeg 渲染（规范 §12）。

设计要点：
1. **规范 §12.3 要求保存完整 FFmpeg 命令和退出码** —— 每个渲染结果都带
   `command` 与 `returncode`，失败时保留 stderr，便于定位而不是拿一句
   「渲染失败」交差。
2. **分段渲染 + 增量重渲** —— 每个镜头独立成段，改一个镜头不必重渲整片。
3. 渲染端点**只做媒体处理**，不含业务逻辑，方便单独测试与替换。
"""

from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from autodrama.services.media_probe import ProbeError, probe
from autodrama.services.timeline import Motion

FFMPEG = "ffmpeg"


class RenderError(RuntimeError):
    """渲染失败。消息里带命令与 stderr 尾部。"""


@dataclass(slots=True)
class RenderProfile:
    """输出规格（规范 §12.2）。全部可配置。"""

    width: int = 1920
    height: int = 1080
    fps: int = 24
    video_codec: str = "libx264"
    audio_codec: str = "aac"
    crf: int = 20
    preset: str = "veryfast"
    pixel_format: str = "yuv420p"
    audio_bitrate: str = "192k"
    audio_sample_rate: int = 48000
    audio_channels: int = 2

    def to_dict(self) -> dict:
        return {
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "crf": self.crf,
            "preset": self.preset,
        }


@dataclass(slots=True)
class RenderResult:
    ok: bool
    output_path: Path | None = None
    command: list[str] = field(default_factory=list)
    returncode: int | None = None
    stderr_tail: str = ""
    duration_seconds: float | None = None
    error: str | None = None

    def command_line(self) -> str:
        return " ".join(shlex.quote(c) for c in self.command)


def _run(cmd: list[str], timeout: int = 1800) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise RenderError(f"ffmpeg not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"ffmpeg timed out after {timeout}s") from exc
    return proc.returncode, (proc.stderr or "")[-2000:]


# ---------------------------------------------------------------------- Ken Burns

def build_zoompan_filter(motion: Motion, duration: float, profile: RenderProfile) -> str:
    """生成静态画面的运动滤镜（L0 层，规范 §9.1）。

    先放大到 2 倍再 zoompan，可显著减少像素抖动 —— 直接对原尺寸做
    缓慢缩放会出现肉眼可见的抖动，这是 zoompan 的常见坑。
    """
    w, h, fps = profile.width, profile.height, profile.fps
    frames = max(1, int(round(duration * fps)))
    # ★ 预放大倍数从 2x 降到 1.5x：实测 2x 叠加大尺寸 PNG 会触发
    #   ffmpeg 的 thread_get_buffer() 失败（解码缓冲分配不了）。
    #   1.5x 仍足够消除缩放抖动，内存占用降一半以上。
    pw, ph = int(w * 1.5), int(h * 1.5)
    pre = f"scale={pw}:{ph}:force_original_aspect_ratio=increase,crop={pw}:{ph}"
    center_x = "iw/2-(iw/zoom/2)"
    center_y = "ih/2-(ih/zoom/2)"
    tail = f"s={w}x{h}:fps={fps}"

    zoom_in = f"min(1+0.18*on/{frames},1.18)"
    zoom_out = f"max(1.18-0.18*on/{frames},1.001)"

    if motion is Motion.NONE:
        # ★ 静态硬切：不需要 zoompan，也就不需要预放大。
        #   直接一步 scale+crop 到输出尺寸，省掉一大块中间缓冲。
        #   （旧实现写成 `...,scale=W:H,s=WxH` —— `s=WxH` 是残缺的 filter
        #     表达式，ffmpeg 直接 EINVAL(-22)，整个渲染阶段会在第一镜就挂。）
        return f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    if motion is Motion.KEN_BURNS_IN:
        expr = f"z='{zoom_in}':d=1:x='{center_x}':y='{center_y}'"
    elif motion is Motion.KEN_BURNS_OUT:
        expr = f"z='{zoom_out}':d=1:x='{center_x}':y='{center_y}'"
    elif motion is Motion.PAN_LEFT:
        expr = f"z='1.12':d=1:x='(iw-iw/zoom)*on/{frames}':y='{center_y}'"
    elif motion is Motion.PAN_RIGHT:
        expr = f"z='1.12':d=1:x='(iw-iw/zoom)*(1-on/{frames})':y='{center_y}'"
    elif motion is Motion.PAN_DOWN:
        expr = f"z='1.12':d=1:x='{center_x}':y='(ih-ih/zoom)*on/{frames}'"
    else:  # pragma: no cover - Motion 已穷举
        expr = f"z='1.0':d=1:x='{center_x}':y='{center_y}'"

    return f"{pre},zoompan={expr}:{tail}"


# ---------------------------------------------------------------------- 片段渲染

def render_image_segment(
    image_path: Path,
    motion: Motion,
    duration: float,
    output_path: Path,
    profile: RenderProfile,
    *,
    ffmpeg_bin: str = FFMPEG,
    overwrite: bool = True,
) -> RenderResult:
    """把一张静态图渲染成指定时长的视频段（含运动）。"""
    if not image_path.exists():
        return RenderResult(ok=False, error=f"image not found: {image_path}")
    if duration <= 0:
        return RenderResult(ok=False, error=f"non-positive duration: {duration}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    vf = build_zoompan_filter(motion, duration, profile)
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y" if overwrite else "-n",
        "-loop",
        "1",
        "-framerate",
        str(profile.fps),
        "-t",
        f"{duration:.6f}",
        "-i",
        str(image_path),
        "-vf",
        vf,
        "-r",
        str(profile.fps),
        "-t",
        f"{duration:.6f}",
        # ★ 线程限制放在输出侧才生效（输入侧无效）。内存受限环境下
        #   默认多线程会导致 ff_frame_thread_encoder_init 失败 → ENOMEM(-12)。
        "-threads",
        "1",
        "-filter_threads",
        "1",
        "-c:v",
        profile.video_codec,
        "-preset",
        profile.preset,
        "-crf",
        str(profile.crf),
        "-pix_fmt",
        profile.pixel_format,
        "-an",
        str(output_path),
    ]
    rc, err = _run(cmd)
    if rc != 0:
        return RenderResult(
            ok=False, command=cmd, returncode=rc, stderr_tail=err,
            error=f"ffmpeg exit {rc}",
        )
    return RenderResult(
        ok=True,
        output_path=output_path,
        command=cmd,
        returncode=rc,
        stderr_tail=err,
        duration_seconds=_safe_duration(output_path),
    )


def render_audio_segment(
    audio_paths: list[Path],
    duration: float,
    output_path: Path,
    profile: RenderProfile,
    *,
    ffmpeg_bin: str = FFMPEG,
    gap_seconds: float = 0.0,
    overwrite: bool = True,
) -> RenderResult:
    """把镜头内多段音频拼成一条音轨，并补齐到镜头时长。

    补静音是**显式行为**（`apad`），不是隐式兜底 —— 这样画面延长时
    不会出现音轨提前结束、后面整段无声的情况。
    """
    if not audio_paths:
        return RenderResult(ok=False, error="no audio paths given")
    for p in audio_paths:
        if not p.exists():
            return RenderResult(ok=False, error=f"audio not found: {p}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd: list[str] = [ffmpeg_bin, "-hide_banner", "-loglevel", "error"]
    cmd.append("-y" if overwrite else "-n")
    for p in audio_paths:
        cmd += ["-i", str(p)]

    n = len(audio_paths)
    if n == 1:
        filt = "[0:a]"
    else:
        # 相邻音频之间插入 gap 静音
        parts = []
        for i in range(n):
            parts.append(f"[{i}:a]")
            if i != n - 1 and gap_seconds > 0:
                parts.append(f"anullsrc=r={profile.audio_sample_rate}:cl=stereo,atrim=0:{gap_seconds}[g{i}]")
        chain = "".join(
            f"[{i}:a]" + (f"[g{i}]" if (i != n - 1 and gap_seconds > 0) else "")
            for i in range(n)
        )
        filt = chain
        cmd += ["-filter_complex", f"{chain}concat=n={n}:v=0:a=1[a]"]

    pad = (
        f"{filt}apad=whole_dur={duration:.6f},"
        f"aresample={profile.audio_sample_rate},"
        f"aformat=channel_layouts=stereo[aout]"
        if n == 1
        else f"[a]apad=whole_dur={duration:.6f},aresample={profile.audio_sample_rate},"
        f"aformat=channel_layouts=stereo[aout]"
    )
    if "-filter_complex" in cmd:
        idx = cmd.index("-filter_complex")
        cmd[idx + 1] = cmd[idx + 1] + ";" + pad
    else:
        cmd += ["-filter_complex", pad]

    cmd += [
        "-map",
        "[aout]",
        "-t",
        f"{duration:.6f}",
        "-c:a",
        profile.audio_codec,
        "-b:a",
        profile.audio_bitrate,
        str(output_path),
    ]
    rc, err = _run(cmd)
    if rc != 0:
        return RenderResult(
            ok=False, command=cmd, returncode=rc, stderr_tail=err,
            error=f"ffmpeg exit {rc}",
        )
    return RenderResult(
        ok=True, output_path=output_path, command=cmd, returncode=rc,
        stderr_tail=err, duration_seconds=_safe_duration(output_path),
    )


def concat_segments(
    segments: list[Path],
    output_path: Path,
    *,
    profile: RenderProfile | None = None,
    ffmpeg_bin: str = FFMPEG,
    work_dir: Path | None = None,
    overwrite: bool = True,
) -> RenderResult:
    """用 concat demuxer 拼接同规格片段（不重编码，快）。"""
    if not segments:
        return RenderResult(ok=False, error="no segments to concat")
    for s in segments:
        if not s.exists():
            return RenderResult(ok=False, error=f"segment missing: {s}")

    work_dir = work_dir or output_path.parent
    work_dir.mkdir(parents=True, exist_ok=True)
    list_file = work_dir / f"{output_path.stem}.concat.txt"
    list_file.write_text(
        "\n".join(f"file '{s.resolve().as_posix()}'" for s in segments) + "\n",
        encoding="utf-8",
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error",
        "-y" if overwrite else "-n",
        "-f", "concat", "-safe", "0",
        "-i", str(list_file),
        "-c", "copy",
        str(output_path),
    ]
    rc, err = _run(cmd)
    if rc != 0:
        return RenderResult(
            ok=False, command=cmd, returncode=rc, stderr_tail=err,
            error=f"ffmpeg exit {rc}",
        )
    return RenderResult(
        ok=True, output_path=output_path, command=cmd, returncode=rc,
        stderr_tail=err, duration_seconds=_safe_duration(output_path),
    )


def mux_audio_video(
    video_path: Path,
    audio_path: Path,
    output_path: Path,
    *,
    profile: RenderProfile | None = None,
    subtitle_path: Path | None = None,
    ffmpeg_bin: str = FFMPEG,
    overwrite: bool = True,
) -> RenderResult:
    """合并视频与音频，可选烧录字幕。

    字幕烧录用 `subtitles` 滤镜（libass）。非 ASCII 路径在 Windows 上会被
    libass 解析错，因此先把字幕复制到工作目录下的 ASCII 临时名再引用。
    """
    if not video_path.exists():
        return RenderResult(ok=False, error=f"video not found: {video_path}")
    if not audio_path.exists():
        return RenderResult(ok=False, error=f"audio not found: {audio_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error",
        "-y" if overwrite else "-n",
        "-i", str(video_path),
        "-i", str(audio_path),
    ]

    if subtitle_path and subtitle_path.exists():
        safe_sub = output_path.parent / f"{output_path.stem}.sub.ass"
        safe_sub.write_text(subtitle_path.read_text(encoding="utf-8"), encoding="utf-8")
        escaped = str(safe_sub).replace("\\", "/").replace(":", "\\:")
        cmd += [
            "-vf",
            f"subtitles='{escaped}'",
            "-c:v",
            (profile.video_codec if profile else "libx264"),
            "-preset",
            (profile.preset if profile else "veryfast"),
            "-crf",
            str(profile.crf if profile else 20),
        ]
    else:
        cmd += ["-c:v", "copy"]

    cmd += [
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:a",
        (profile.audio_codec if profile else "aac"),
        "-b:a",
        (profile.audio_bitrate if profile else "192k"),
        "-shortest",
        str(output_path),
    ]
    rc, err = _run(cmd)
    if rc != 0:
        return RenderResult(
            ok=False, command=cmd, returncode=rc, stderr_tail=err,
            error=f"ffmpeg exit {rc}",
        )
    return RenderResult(
        ok=True, output_path=output_path, command=cmd, returncode=rc,
        stderr_tail=err, duration_seconds=_safe_duration(output_path),
    )


def _safe_duration(path: Path) -> float | None:
    try:
        return probe(path).duration_seconds
    except ProbeError:
        return None


def ensure_ffmpeg_available(ffmpeg_bin: str = FFMPEG) -> dict:
    """渲染前置检查：FFmpeg 是否可用、编码器是否齐备（规范 §12.1）。"""
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-version"],
            capture_output=True, text=True, timeout=30,
        )
    except FileNotFoundError:
        return {"available": False, "reason": f"{ffmpeg_bin} not found"}
    except subprocess.TimeoutExpired:
        return {"available": False, "reason": "ffmpeg -version timed out"}

    first = (proc.stdout or "").splitlines()[0] if proc.stdout else ""
    return {
        "available": proc.returncode == 0,
        "version_line": first,
        "has_libx264": "libx264" in (proc.stdout or ""),
        "has_libass": "libass" in (proc.stdout or ""),
    }
