"""渲染前媒体标准化（规范 §12.1）。

## 为什么必须做这一步

实测踩到的坑：直接拿 2560×1440 的 PNG 喂给 `zoompan`，ffmpeg 报

    [png] thread_get_buffer() failed
    [out#0/mp4] Nothing was written into output file

退出码是个巨大的异常值。根因是**解码缓冲区分配失败** ——
PNG 本身压缩率高、解码后体积大，再叠加 `-loop 1`、高 framerate、
以及 scale 到 3840×2160，内存压力叠加到临界点。

规范 §12.1 本来就要求「在合成前检查所有媒体……将不符合输出规范的素材
转成统一中间格式，避免最终合成阶段出现不兼容问题」。这一步就是它的实现。

## 做法

把每张分镜图预标准化为：

  - 尺寸 = 输出尺寸 × 1.25（给 zoompan 留运动余量，又不至于过大）
  - 格式 = 高质量 JPEG（q=95）—— 解码内存远低于 PNG
  - 像素格式 = yuvj420p / rgb24

之后 zoompan 从**统一尺寸**的 JPEG 出发，不再碰原始大 PNG。
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

FFMPEG = "ffmpeg"


@dataclass(slots=True)
class NormalizeResult:
    ok: bool
    output: Path | None = None
    source: Path | None = None
    size_bytes: int = 0
    error: str = ""


def normalize_image(
    src: str | Path,
    dst: str | Path,
    *,
    width: int,
    height: int,
    quality: int = 95,
    ffmpeg_bin: str = FFMPEG,
) -> NormalizeResult:
    """把任意图片统一成 `width×height` 的高质量 JPEG。

    用 `force_original_aspect_ratio=increase` + `crop` 保证**铺满不留黑边**，
    裁掉的是边缘多余部分（zoompan 本来也会裁）。
    """
    s, d = Path(src), Path(dst)
    if not s.exists():
        return NormalizeResult(ok=False, source=s, error=f"source not found: {s}")

    d.parent.mkdir(parents=True, exist_ok=True)
    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height}"
    )
    cmd = [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(s),
        "-vf", vf,
        "-frames:v", "1",
        # ★ 线程限制必须在**输出侧**才生效。实测输入侧 -threads 无效，
        #   默认多线程会 ff_frame_thread_encoder_init 失败 → ENOMEM(-12)。
        "-threads", "1",
        "-filter_threads", "1",
        "-q:v", str(max(2, min(31, int(31 - quality * 0.3)))),
        "-pix_fmt", "yuvj420p",
        str(d),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except FileNotFoundError:
        return NormalizeResult(ok=False, source=s, error="ffmpeg not found")
    except subprocess.TimeoutExpired:
        return NormalizeResult(ok=False, source=s, error="normalize timeout")

    if proc.returncode != 0 or not d.exists() or d.stat().st_size == 0:
        return NormalizeResult(
            ok=False, source=s,
            error=f"ffmpeg exit {proc.returncode}: {proc.stderr.strip()[:200]}",
        )
    return NormalizeResult(ok=True, output=d, source=s, size_bytes=d.stat().st_size)


def normalize_dir(
    src_dir: str | Path,
    dst_dir: str | Path,
    *,
    width: int,
    height: int,
    quality: int = 95,
    pattern: str = "*.png",
    ffmpeg_bin: str = FFMPEG,
) -> dict:
    """批量标准化一个目录里的图（递归）。"""
    sd, dd = Path(src_dir), Path(dst_dir)
    files = sorted(sd.rglob(pattern))
    ok, failed = 0, []
    for f in files:
        rel = f.relative_to(sd).with_suffix(".jpg")
        r = normalize_image(
            f, dd / rel, width=width, height=height,
            quality=quality, ffmpeg_bin=ffmpeg_bin,
        )
        if r.ok:
            ok += 1
        else:
            failed.append({"file": str(f), "error": r.error})
    return {"total": len(files), "ok": ok, "failed": failed}
