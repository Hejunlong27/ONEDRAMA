"""四轨混音与 BGM 段落规划。

## 规则来源

见 `docs/AUDIO_VISUAL_SYNC.md`。这里只做实现，核心约定复述三条：

1. **音频优先**：时间轴以人声实测时长为准，画面去适配它，不是反过来。
2. **BGM 是段落表**，不是一首曲子铺全片。情绪跟剧情走。
3. **H3 自带音频轨保留但压到 -30 LUFS**：删掉会让画面「真空」，
   留着才有空间感。

## 为什么混音要用 sidechaincompress 而不是简单音量包络

音量包络（volume 关键帧）需要预先知道人声在哪，而人声时长是逐句实测的，
一旦重生成某句，所有包络都要重算。sidechaincompress 是**实时跟随**人声信号，
改了句子自动跟上，不需要重算任何包络。

代价是它压的是「能量」不是「精确时间窗」，所以 attack/release 要调好 ——
参数见下。
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: 情绪档位（与 docs/BGM_PROMPT_PACK.md 一致）
MOODS: tuple[str, ...] = ("mystery", "tension", "chase", "grief", "intimate", "resolution")

#: 档位之间的「远近」，用于缺档时挑最接近的备用曲
_MOOD_NEIGHBORS: dict[str, tuple[str, ...]] = {
    "mystery": ("tension", "intimate", "resolution"),
    "tension": ("chase", "mystery", "resolution"),
    "chase": ("tension", "mystery"),
    "grief": ("intimate", "mystery"),
    "intimate": ("grief", "mystery"),
    "resolution": ("mystery", "grief"),
}

#: 混音电平（LUFS 目标由 loudnorm 完成，这里给相对音量）
VOICE_GAIN = 1.0
AMBIENT_GAIN = 0.03  # -30 dB 左右：只提供空间感
BGM_GAIN_DEFAULT = 0.20  # 会被 sidechain 进一步压低

#: sidechain 参数（实测值）
SIDECHAIN = "threshold=0.03:ratio=8:attack=20:release=350"

#: 段落最短时长：短于这个的切换听不出，只是噪音
MIN_SEGMENT_SECONDS = 4.0

#: 最小切换间隔。实测《罗网》175s 的片子，纯按句推档位会切出 14 段
#: （平均 12s 一刀），听感是「配乐一直在换台」。20s 是听感上「一段曲子
#: 铺住一个情绪」的下限；短于它的切换等于噪音。
MIN_SWITCH_GAP_SECONDS = 20.0


class MixError(RuntimeError):
    pass


@dataclass(slots=True)
class BgmSegment:
    mood: str
    start: float
    end: float
    track: str = ""
    gain_db: float = -26.0
    #: 实际用的档位与请求的档位不一致时记录原因（曲库缺档）
    fallback: str = ""

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------- 段落规划


def mood_of(labels: dict[str, Any]) -> str:
    """按一句的 pacing + 情绪词推一个档位。

    为什么不交给 LLM：这一步是纯映射，规则足够且可解释。
    真正需要语义判断的是「这句台词归属谁」，那是另一回事。
    """
    pacing = str(labels.get("pacing") or "normal").lower()
    text = str(labels.get("text") or "")
    emotion = str(labels.get("emotion") or "")

    if pacing == "hook":
        return "mystery"
    if pacing == "fast":
        return "chase" if any(k in text for k in ("跑", "追", "快", "冲")) else "tension"
    if any(k in f"{emotion}{text}" for k in ("哭", "哽咽", "死", "离开", "走了", "悲", "送")):
        return "grief"
    if any(k in f"{emotion}{text}" for k in ("低声", "轻", "温柔", "回忆")):
        return "intimate"
    if any(k in f"{emotion}{text}" for k in ("威胁", "冷", "压抑", "恐惧", "紧张")):
        return "tension"
    return "mystery"


def plan_segments(
    timeline: dict[str, Any],
    *,
    min_seconds: float = MIN_SEGMENT_SECONDS,
) -> list[BgmSegment]:
    """从 timeline.json 生成 BGM 段落表。

    流程：逐句推档位 → 合并相邻同档 → 过短的段并入邻居。
    """
    segments_in = timeline.get("segments") or []
    if not segments_in:
        return []

    raw: list[BgmSegment] = []
    for seg in segments_in:
        mood = mood_of(seg)
        start = float(seg.get("start_seconds") or 0)
        end = float(seg.get("end_seconds") or start)
        if raw and raw[-1].mood == mood:
            raw[-1].end = max(raw[-1].end, end)
        else:
            raw.append(BgmSegment(mood=mood, start=start, end=end))

    # 过短的段并入前一段（第一段则并入后一段）
    merged: list[BgmSegment] = []
    for seg in raw:
        if seg.duration < min_seconds and merged:
            merged[-1].end = max(merged[-1].end, seg.end)
            continue
        merged.append(seg)

    if len(merged) > 1 and merged[0].duration < min_seconds:
        merged[1].start = merged[0].start
        merged.pop(0)

    return _smooth(merged, MIN_SWITCH_GAP_SECONDS)


def _smooth(segments: list[BgmSegment], min_gap: float) -> list[BgmSegment]:
    """把过密的切换合并：短于 min_gap 的段并入前一段。

    只并**后一段**（保留先出现的情绪），因为情绪通常是「先进去再出来」，
    把前一段吃掉会让转折点提前，听起来像配乐抢拍。
    """
    if not segments:
        return []
    out: list[BgmSegment] = [segments[0]]
    for seg in segments[1:]:
        prev = out[-1]
        # 同档位直接并（中间不会换曲，没必要留切点）
        if prev.mood == seg.mood:
            prev.end = max(prev.end, seg.end)
            continue
        if prev.duration < min_gap:
            prev.end = max(prev.end, seg.end)
            continue
        if seg.duration < min_gap and len(out) < 2:
            prev.end = max(prev.end, seg.end)
            continue
        out.append(seg)
    return out


def pick_track(
    mood: str,
    library_root: Path,
    *,
    min_duration: float,
) -> tuple[str, str]:
    """从曲库挑一条。返回 (路径, 说明)。

    缺档时的降级顺序：同档 → 邻居档 → 任意最长的一条。
    每次降级都写进说明，避免「以为用了 tension 其实是 mystery」。
    """
    def _scan(folder: Path) -> list[Path]:
        if not folder.is_dir():
            return []
        return sorted(
            [p for p in folder.glob("*") if p.suffix.lower() in (".mp3", ".flac", ".wav", ".m4a")],
            key=lambda p: _duration_of(p),
            reverse=True,
        )

    exact = _scan(library_root / mood)
    usable = [p for p in exact if _duration_of(p) >= min_duration]
    if usable:
        return str(usable[0]), f"同档位 {mood}"

    for neighbor in _MOOD_NEIGHBORS.get(mood, ()):
        cands = [p for p in _scan(library_root / neighbor) if _duration_of(p) >= min_duration]
        if cands:
            return str(cands[0]), f"缺 {mood} 档，降级用 {neighbor}"

    # 最后兜底：任何一条够长的
    all_tracks: list[Path] = []
    for mood_dir in MOODS:
        all_tracks.extend(_scan(library_root / mood_dir))
    all_tracks.sort(key=lambda p: _duration_of(p), reverse=True)
    if all_tracks:
        return str(all_tracks[0]), f"曲库缺 {mood} 档且无邻居，用最长的一条"

    raise MixError(
        f"曲库为空：{library_root}。先跑 BGM 生成把曲子放进 <mood>/ 目录"
    )


_DUR_CACHE: dict[str, float] = {}


def _duration_of(path: Path, ffprobe_bin: str = "ffprobe") -> float:
    key = str(path)
    if key in _DUR_CACHE:
        return _DUR_CACHE[key]
    try:
        out = subprocess.run(
            [ffprobe_bin, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace",
        )
        value = float(out.stdout.strip() or 0)
    except (subprocess.SubprocessError, ValueError):
        value = 0.0
    _DUR_CACHE[key] = value
    return value


# --------------------------------------------------------------------- 混音


def _run_ffmpeg(cmd: list[str]) -> None:
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800
    )
    if proc.returncode != 0:
        raise MixError(f"ffmpeg 失败: {' '.join(cmd[:8])}…\n{proc.stderr[-900:]}")


def concat_bgm(
    segments: list[BgmSegment],
    total_seconds: float,
    work_dir: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> Path:
    """把段落表拼成一条与成片等长的 BGM 轨。

    每段单独裁剪到所需时长（不足则循环补），段间用 1.5s 交叉淡化 ——
    硬切会在切换点听到明显的「啪」。
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    pieces: list[Path] = []

    for i, seg in enumerate(segments):
        need = max(1.0, seg.end - seg.start)
        src = seg.track
        if not src or not Path(src).exists():
            raise MixError(f"BGM 段 {i} 的曲目不存在: {src}")
        out = work_dir / f"bgm_{i:02d}.wav"
        # -stream_loop -1 + -t：曲子不够长就循环，够长就截断
        _run_ffmpeg([
            ffmpeg_bin, "-y", "-stream_loop", "-1", "-i", src,
            "-t", f"{need:.3f}", "-ar", "48000", "-ac", "2",
            "-c:a", "pcm_s16le", str(out),
        ])
        pieces.append(out)

    if len(pieces) == 1:
        return pieces[0]

    # 逐段交叉淡化拼接
    inputs: list[str] = []
    for p in pieces:
        inputs += ["-i", str(p)]
    filter_parts = []
    prev = "[0:a]"
    offset = segments[0].duration
    for idx in range(1, len(pieces)):
        out_label = f"[x{idx}]"
        # acrossfade 要求两段等长处理，这里用 1.5s 淡化
        filter_parts.append(
            f"{prev}[{idx}:a]acrossfade=d=1.5:c1=tri:c2=tri{out_label}"
        )
        prev = out_label
        offset += segments[idx].duration
    final = work_dir / "bgm_full.wav"
    _run_ffmpeg([
        ffmpeg_bin, "-y", *inputs,
        "-filter_complex", ";".join(filter_parts),
        "-map", prev, "-ar", "48000", "-ac", "2",
        "-c:a", "pcm_s16le", str(final),
    ])
    return final


def mix_tracks(
    voice_path: Path,
    bgm_path: Path | None,
    output_path: Path,
    *,
    ambient_path: Path | None = None,
    total_seconds: float | None = None,
    loudness_target: float = -14.0,
    ffmpeg_bin: str = "ffmpeg",
) -> dict[str, Any]:
    """四轨混音：人声 + BGM(ducking) + 环境声 → loudnorm。

    `ambient_path` 是 H3 视频自带的音轨（提取出来的）。没有就跳过这一层。
    """
    if not voice_path.exists():
        raise MixError(f"人声轨不存在: {voice_path}")

    inputs: list[str] = ["-i", str(voice_path)]
    idx_voice = 0
    idx_bgm = idx_amb = None
    cursor = 1
    if bgm_path and bgm_path.exists():
        inputs += ["-i", str(bgm_path)]
        idx_bgm = cursor
        cursor += 1
    if ambient_path and ambient_path.exists():
        inputs += ["-i", str(ambient_path)]
        idx_amb = cursor
        cursor += 1

    filters: list[str] = []
    voice_label = f"[{idx_voice}:a]"
    filters.append(f"{voice_label}aformat=sample_rates=48000:channel_layouts=stereo[voice]")

    mix_inputs = ["[voice]"]
    if idx_bgm is not None:
        filters.append(
            f"[{idx_bgm}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
            f"volume={BGM_GAIN_DEFAULT}[bgm]"
        )
        # sidechaincompress：以人声为 key 压 BGM。normalize=0 在 amix 才需要，
        # 这里压完再混，不受影响。
        filters.append(f"[bgm][voice]sidechaincompress={SIDECHAIN}[bgm_ducked]")
        mix_inputs.append("[bgm_ducked]")

    if idx_amb is not None:
        filters.append(
            f"[{idx_amb}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
            f"volume={AMBIENT_GAIN}[amb]"
        )
        mix_inputs.append("[amb]")

    if len(mix_inputs) == 1:
        filters.append("[voice]anull[mixed]")
    else:
        # ★ normalize=0 必须显式给：默认 amix 会按输入数量均分音量，
        #   三层一混人声就掉 6dB，听起来「配乐盖过人声」
        filters.append(
            f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=longest:normalize=0[mixed]"
        )

    filters.append(
        f"[mixed]loudnorm=I={loudness_target}:TP=-1.5:LRA=11[aout]"
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    # 编码器必须跟容器匹配：mp3 容器塞 aac 会报
    # "Exactly one MP3 audio stream is required"，而且不告诉你是编码器错了
    codec = {
        ".mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
        ".m4a": ["-c:a", "aac", "-b:a", "192k"],
        ".mp4": ["-c:a", "aac", "-b:a", "192k"],
        ".wav": ["-c:a", "pcm_s16le"],
    }.get(output_path.suffix.lower(), ["-c:a", "aac", "-b:a", "192k"])

    _run_ffmpeg([
        ffmpeg_bin, "-y", *inputs,
        "-filter_complex", ";".join(filters),
        "-map", "[aout]",
        *codec,
        *(["-t", f"{total_seconds:.3f}"] if total_seconds else []),
        str(output_path),
    ])
    return {
        "output": str(output_path),
        "layers": {
            "voice": str(voice_path),
            "bgm": str(bgm_path) if bgm_path else None,
            "ambient": str(ambient_path) if ambient_path else None,
        },
        "loudness_target": loudness_target,
        "ducking": SIDECHAIN if idx_bgm is not None else None,
    }


def measure_loudness(path: Path, *, ffmpeg_bin: str = "ffmpeg") -> dict[str, Any]:
    """用 loudnorm 的打印模式量一遍响度，供质量门使用。"""
    if not path.exists():
        raise MixError(f"文件不存在: {path}")
    proc = subprocess.run(
        [
            ffmpeg_bin, "-hide_banner", "-nostats", "-i", str(path),
            "-af", "loudnorm=print_format=json", "-f", "null", "-",
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600,
    )
    text = proc.stderr
    start = text.rfind("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return {"error": "未能解析 loudnorm 输出"}
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {"error": "loudnorm 输出不是合法 JSON"}
    return {
        "input_i": float(data.get("input_i") or 0),
        "input_tp": float(data.get("input_tp") or 0),
        "input_lra": float(data.get("input_lra") or 0),
        "target_offset": float(data.get("target_offset") or 0),
    }
