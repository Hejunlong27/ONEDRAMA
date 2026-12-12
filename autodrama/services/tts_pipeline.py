"""分段 TTS 流水线：分段合成 → 实测时长 → 累加成绝对时间轴。

## 这是字幕方案「B：分段累加」的实现（见 TTS_AUDIO_QUALITY_AND_TIMESTAMP_IMPACT.md §5.5）

IndexTTS-2.5 不返回时间戳，所以时间轴由我们自己算：

    切段（标点处，边界可控）
      → 逐段合成、逐段落盘
      → 每段用 ffprobe 读**真实**时长
      → 起点 = Σ(前面各段实测时长) + 段间静音
      → 得到段级绝对时间轴 → 直接喂给 timeline / 字幕

**精度**：每段是独立文件，起止时间由实测值求和得出，不依赖「模型应该输出多长」
这个假设。误差源只有 wav 头部的时长读取精度（采样级）。

**与规范 §11.4 一致**：绝对时间轴、以真实音频为基准、禁止按字数推算。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from autodrama.providers.base import ProviderNotReady
from autodrama.providers.tts.base import EmotionSpec, TTSProvider, TTSRequest
from autodrama.providers.tts.segmenter import TextSegment, split_respecting_quotes
from autodrama.services.assets import cache_key
from autodrama.services.media_probe import ProbeError, probe
from autodrama.services.timeline import AudioClip


@dataclass(slots=True)
class SegmentAudio:
    """一段合成结果 —— 带实测时长与绝对起止时间。"""

    segment: TextSegment
    audio_path: Path
    duration_seconds: float
    start_seconds: float
    end_seconds: float
    provider: str
    cached: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return self.segment.text


@dataclass(slots=True)
class SegmentedSpeech:
    """一次完整的分段合成产物。"""

    segments: list[SegmentAudio] = field(default_factory=list)
    #: 段间静音（秒）—— 与 provider 的 interval_silence 保持一致
    gap_seconds: float = 0.2
    sample_rate: int | None = None
    #: 单段失败不终止整体（规范 §11.2），失败项记在这里
    failed: list[tuple[TextSegment, str]] = field(default_factory=list)

    @property
    def total_duration(self) -> float:
        return self.segments[-1].end_seconds if self.segments else 0.0

    @property
    def ok(self) -> bool:
        return bool(self.segments) and not self.failed

    def to_audio_clips(self) -> dict[str, AudioClip]:
        """转成 timeline 需要的 `AudioClip` 字典。

        每个 segment 一个 clip，`duration_seconds` 已经是 ffprobe 实测值 ——
        直接满足 `compile_timeline` 的前置要求。
        """
        out: dict[str, AudioClip] = {}
        for s in self.segments:
            aid = f"seg_{s.segment.index:04d}"
            out[aid] = AudioClip(
                audio_id=aid,
                file_path=s.audio_path,
                duration_seconds=s.duration_seconds,
                text=s.text,
            )
        return out

    def to_cues(self) -> list[dict]:
        """直接产出句级字幕条目（可写 SRT）。

        时间戳来自**实测累加**，不是估算。
        """
        return [
            {
                "index": i,
                "start": round(s.start_seconds, 3),
                "end": round(s.end_seconds, 3),
                "text": s.text,
            }
            for i, s in enumerate(self.segments, start=1)
        ]

    def timeline_marks(self) -> list[tuple[float, float, str]]:
        """段级时间戳，格式与 `TTSResult.timestamps` 一致。"""
        return [
            (round(s.start_seconds, 3), round(s.end_seconds, 3), s.text)
            for s in self.segments
        ]

    def summary(self) -> dict:
        return {
            "segments": len(self.segments),
            "failed": len(self.failed),
            "total_duration_seconds": round(self.total_duration, 3),
            "gap_seconds": self.gap_seconds,
            "sample_rate": self.sample_rate,
            "first_start": round(self.segments[0].start_seconds, 3) if self.segments else None,
            "last_end": round(self.segments[-1].end_seconds, 3) if self.segments else None,
        }


def synthesize_segmented(
    provider: TTSProvider,
    text: str,
    voice_id: str,
    output_dir: str | Path,
    *,
    lang: str = "ZH",
    emotion: EmotionSpec | None = None,
    speed: float = 1.0,
    max_units: int = 100,
    min_units: int = 8,
    gap_seconds: float = 0.2,
    conn: sqlite3.Connection | None = None,
    project_id: str = "",
    model_version: str = "",
    max_attempts_per_segment: int = 2,
    stop_on_provider_not_ready: bool = True,
) -> SegmentedSpeech:
    """把长文本分段合成，返回带绝对时间轴的完整结果。

    Args:
        conn: 传入则启用资产缓存（相同文本+音色+情绪+模型版本命中即复用）。
              规范 §11.2「对完全相同的输入进行缓存」。
        stop_on_provider_not_ready: provider 整体不可用时立即中止 ——
              这种情况重试没有意义，只会浪费时间。
    """
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    segments = split_respecting_quotes(text, max_units=max_units, min_units=min_units)
    speech = SegmentedSpeech(gap_seconds=gap_seconds)
    if not segments:
        return speech

    cursor = 0.0
    for seg in segments:
        key = (
            cache_key(
                model_key=provider.name,
                model_version=model_version or provider.name,
                prompt=seg.text,
                params={
                    "lang": lang,
                    "speed": speed,
                    "emotion": (
                        None
                        if emotion is None
                        else {
                            "label": emotion.label,
                            "intensity": emotion.intensity,
                            "hint": emotion.text_hint,
                        }
                    ),
                },
                reference_versions=[voice_id],
            )
            if conn is not None
            else None
        )

        # ★ 文件名必须带缓存键前缀。
        #   若只用 `seg_0001.wav`，换情绪/换音色后第二次调用会因为
        #   「文件已存在」而复用**旧参数产出的音频** —— 这是静默错配，
        #   比报错严重得多（听见的是上一版情绪的配音，却以为已经生效）。
        suffix = key[:10] if key else "nocache"
        audio_path = out_dir / f"seg_{seg.index:04d}_{suffix}.wav"
        cached = False

        # ---- 缓存命中：直接复用（不重复付费/算力）
        if conn is not None and key and audio_path.exists():
            try:
                info = probe(audio_path)
                if info.has_audio and info.duration_seconds:
                    cached = True
                    speech.segments.append(
                        SegmentAudio(
                            segment=seg,
                            audio_path=audio_path,
                            duration_seconds=info.duration_seconds,
                            start_seconds=round(cursor, 6),
                            end_seconds=round(cursor + info.duration_seconds, 6),
                            provider=provider.name,
                            cached=True,
                        )
                    )
                    cursor += info.duration_seconds + gap_seconds
                    continue
            except ProbeError:
                pass  # 缓存文件坏了，走正常合成

        # ---- 单段重试（规范 §11.2「对失败的片段单独重试」）
        last_error = ""
        result = None
        for attempt in range(1, max_attempts_per_segment + 1):
            try:
                result = provider.synthesize(
                    TTSRequest(
                        text=seg.text,
                        voice_id=voice_id,
                        lang=lang,
                        emotion=emotion,
                        speed=speed,
                    ),
                    audio_path,
                )
            except ProviderNotReady as exc:
                if stop_on_provider_not_ready:
                    raise
                last_error = f"provider_not_ready: {exc}"
                break

            if result.ok:
                break
            last_error = result.error_message or "unknown"
            if attempt < max_attempts_per_segment:
                audio_path.unlink(missing_ok=True)

        if result is None or not result.ok:
            # 单段失败不影响其他段（规范 §11.2）
            speech.failed.append((seg, last_error))
            continue

        dur = result.duration_seconds or 0.0
        speech.segments.append(
            SegmentAudio(
                segment=seg,
                audio_path=audio_path,
                duration_seconds=dur,
                start_seconds=round(cursor, 6),
                end_seconds=round(cursor + dur, 6),
                provider=provider.name,
                cached=False,
                warnings=list(result.warnings),
            )
        )
        speech.sample_rate = speech.sample_rate or result.sample_rate
        cursor += dur + gap_seconds

    return speech
