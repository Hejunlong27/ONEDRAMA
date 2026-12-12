"""配音后处理：裁静音、对齐电平、消拼接爆音。

## 要解决的问题（2026-10-19 实测）

成片听起来"断断续续、割裂感明显"。量化诊断结果：

| 现象 | 实测 |
|---|---|
| **每段开头静音** | **0.26–0.31 s**（IndexTTS 自动加的前导静音） |
| **每段结尾静音** | **0.34–0.37 s**（模型收尾的自然拖尾） |
| 单句累计空白 | **≈ 0.65 s** |
| 17 句累积 | **≈ 11 s 纯空白**（占全片 46 s 的 24%） |
| 段间峰值差 | **8.8 dB**（−3.5 ~ −12.3 dBFS） |
| 拼接方式 | 裸 concat，无 fade → 波形跳变会出 click |

**关键认识**：问题不是配音不好，是 **TTS 每段自带的静音被原样拼进了时间线**。
解说漫剧的句间停顿应该在 0.12–0.2 s，而不是 0.65 s，更不能**每句都一样长**
（匀速空白听起来最机械）。

## 本模块做什么

    probe_speech_bounds()  找出真正的语音起止点
    trim_clip()            裁到 [起点-40ms, 终点+150ms]，加 12ms 淡入淡出，
                           并把峰值对齐到统一目标（默认 −3 dBFS）
    postprocess_dir()      批量处理一个目录，返回每段的新时长

## 为什么不用 loudnorm

`loudnorm` 会做动态压缩，对 1–3 秒的短句容易把语气压平。
这里用**峰值对齐**（纯增益），只统一响度、不改动态 —— 对配音更安全。
整片的响度标准化另有一步（`audio_enhance.mix_into_video`）。
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

#: 语音/静音判定阈值。−45 dB 足够低，不会把气声误判成静音。
SILENCE_DB = -45.0
#: 单段最短静音判定长度（短于此不算静音段）
MIN_SILENCE = 0.05
#: 裁完后保留的头部余量（别把字头切掉）
#: 2026-10-19 业务反馈「偏松」后：40ms → 30ms
HEAD_PAD = 0.030
#: 裁完后保留的尾部余量（留一点自然收尾，不然像被掐断）
#: 2026-10-19 业务反馈「偏松」后：150ms → 95ms
TAIL_PAD = 0.095
#: 淡入淡出时长（消 click）
FADE = 0.012
#: 段级峰值目标（dBFS）
TARGET_PEAK_DB = -3.0


@dataclass(slots=True)
class ClipInfo:
    source: Path
    original_seconds: float = 0.0
    speech_start: float = 0.0
    speech_end: float = 0.0
    new_seconds: float = 0.0
    peak_db: float | None = None
    gain_db: float = 0.0
    ok: bool = False
    error: str = ""

    @property
    def trimmed_seconds(self) -> float:
        """被裁掉的时长（静音总和）。"""
        return max(0.0, self.original_seconds - self.new_seconds)

    def to_dict(self) -> dict:
        return {
            "source": self.source.name,
            "original": round(self.original_seconds, 3),
            "speech": [round(self.speech_start, 3), round(self.speech_end, 3)],
            "new": round(self.new_seconds, 3),
            "trimmed": round(self.trimmed_seconds, 3),
            "peak_db": round(self.peak_db, 2) if self.peak_db is not None else None,
            "gain_db": round(self.gain_db, 2),
            "ok": self.ok, "error": self.error[:160],
        }


@dataclass(slots=True)
class BatchInfo:
    clips: list[ClipInfo] = field(default_factory=list)

    def summary(self) -> dict:
        ok = [c for c in self.clips if c.ok]
        return {
            "clips": len(self.clips),
            "ok": len(ok),
            "original_seconds": round(sum(c.original_seconds for c in ok), 3),
            "new_seconds": round(sum(c.new_seconds for c in ok), 3),
            "trimmed_seconds": round(sum(c.trimmed_seconds for c in ok), 3),
            "avg_trim_per_clip": round(
                sum(c.trimmed_seconds for c in ok) / len(ok), 3
            ) if ok else 0.0,
        }

    def dump(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"summary": self.summary(),
                        "clips": [c.to_dict() for c in self.clips]},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return p


# ---------------------------------------------------------------------- 探测


def _probe_volume(path: Path, ffmpeg_bin: str) -> tuple[float | None, float]:
    """返回 (峰值 dBFS, 时长秒)。"""
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-i", str(path), "-af", "volumedetect",
         "-f", "null", "-"],
        capture_output=True, text=True, timeout=300,
    )
    out = proc.stderr or ""
    peak = None
    for line in out.splitlines():
        if "max_volume:" in line:
            try:
                peak = float(line.split("max_volume:")[1].split("dB")[0])
            except (IndexError, ValueError):
                pass
    dur = 0.0
    m = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", out)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return peak, dur


def probe_speech_bounds(
    path: str | Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    silence_db: float = SILENCE_DB,
    min_silence: float = MIN_SILENCE,
) -> tuple[float, float, float]:
    """返回 (语音起点, 语音终点, 总时长)。

    做法：用 `silencedetect` 拿到所有静音区间，取第一段静音的结束点作起点、
    最后一段静音的开始点作终点。全是静音时返回 (0, dur, dur)。
    """
    p = Path(path)
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-i", str(p),
         "-af", f"silencedetect=noise={silence_db}dB:d={min_silence}",
         "-f", "null", "-"],
        capture_output=True, text=True, timeout=300,
    )
    out = proc.stderr or ""

    dur = 0.0
    m = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", out)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    if not dur:
        _peak, dur = _probe_volume(p, ffmpeg_bin)

    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", out)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", out)]

    # 开头静音：silence_start≈0 且后面有 silence_end
    speech_start = 0.0
    if starts and ends and starts[0] <= 0.02:
        speech_start = ends[0]

    # 结尾静音：最后一段 silence_start 之后没有对应的 end（或 end 贴到片尾）
    speech_end = dur
    if len(starts) > len(ends):
        speech_end = starts[-1]
    elif starts and ends and abs(ends[-1] - dur) < 0.02 and len(starts) == len(ends):
        speech_end = starts[-1]

    if speech_end <= speech_start:
        # 没有有效语音（整段静音），原样返回
        return 0.0, dur, dur
    return speech_start, speech_end, dur


# ---------------------------------------------------------------------- 裁剪


def trim_clip(
    src: str | Path,
    dst: str | Path,
    *,
    head_pad: float = HEAD_PAD,
    tail_pad: float = TAIL_PAD,
    fade: float = FADE,
    target_peak_db: float = TARGET_PEAK_DB,
    normalize: bool = True,
    ffmpeg_bin: str = "ffmpeg",
) -> ClipInfo:
    """裁掉首尾静音、加淡入淡出、峰值对齐，输出到 `dst`。"""
    s, d = Path(src), Path(dst)
    d.parent.mkdir(parents=True, exist_ok=True)
    info = ClipInfo(source=s)

    try:
        speech_start, speech_end, dur = probe_speech_bounds(s, ffmpeg_bin=ffmpeg_bin)
        info.original_seconds = dur
        info.speech_start = speech_start
        info.speech_end = speech_end

        start = max(0.0, speech_start - head_pad)
        end = min(dur, speech_end + tail_pad)
        length = end - start
        if length <= 0.05:
            info.error = f"speech too short after trim ({length:.3f}s)"
            info.ok = False
            return info

        # 峰值对齐：纯增益，不改动态（比 loudnorm 温和）
        gain_db = 0.0
        if normalize:
            peak, _ = _probe_volume(s, ffmpeg_bin)
            info.peak_db = peak
            if peak is not None and peak < 0:
                gain_db = target_peak_db - peak
                # 限制增益幅度，避免把极安静的段拉爆底噪
                gain_db = max(-12.0, min(15.0, gain_db))
        info.gain_db = gain_db

        fade = min(fade, length / 4)
        filters = [
            f"atrim=start={start:.4f}:end={end:.4f}",
            "asetpts=PTS-STARTPTS",
            f"afade=t=in:st=0:d={fade:.4f}",
            f"afade=t=out:st={length - fade:.4f}:d={fade:.4f}",
        ]
        if abs(gain_db) > 0.05:
            filters.append(f"volume={gain_db:.2f}dB")
        filters += ["aresample=48000", "aformat=channel_layouts=mono"]

        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
             "-i", str(s), "-af", ",".join(filters),
             "-c:a", "pcm_s16le", str(d)],
            capture_output=True, text=True, timeout=600,
        )
        if proc.returncode != 0 or not d.exists():
            info.error = (proc.stderr or "")[-300:]
            return info

        _, new_dur = _probe_volume(d, ffmpeg_bin)
        info.new_seconds = new_dur
        info.ok = new_dur > 0.05
        if not info.ok:
            info.error = "output too short"
        return info
    except Exception as exc:  # noqa: BLE001
        info.error = f"{type(exc).__name__}: {exc}"
        return info


def postprocess_dir(
    src_dir: str | Path,
    dst_dir: str | Path,
    *,
    pattern: str = "*.wav",
    **kwargs,
) -> BatchInfo:
    """批量处理一个配音目录。输出文件名与源一致（下游按 shot_id 找文件）。"""
    src = Path(src_dir)
    dst = Path(dst_dir)
    dst.mkdir(parents=True, exist_ok=True)
    batch = BatchInfo()
    for f in sorted(src.glob(pattern)):
        info = trim_clip(f, dst / f.name, **kwargs)
        batch.clips.append(info)
    return batch
