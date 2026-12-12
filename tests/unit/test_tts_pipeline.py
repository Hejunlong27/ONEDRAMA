"""分段 TTS 流水线单测（规范 §16.1/§16.2）。

用假 provider 测编排逻辑：时长累加、单段失败隔离、缓存命中。
音频是真实 WAV（ffmpeg 生成），因为流水线内部会用 ffprobe 读真实时长 ——
这一点不能 mock，否则测的就不是真实行为了。
"""

from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from autodrama.core.db import connect_memory
from autodrama.providers.base import ProviderNotReady, ProviderStatus, ProviderResult
from autodrama.providers.tts.base import EmotionSpec, TTSProvider, TTSRequest, TTSResult
from autodrama.services.timeline import compile_timeline, Shot
from autodrama.services.tts_pipeline import synthesize_segmented

FFMPEG = "ffmpeg"
requires_ffmpeg = pytest.mark.skipif(
    shutil.which(FFMPEG) is None, reason="ffmpeg not installed"
)

#: 每段固定时长（秒），按段序号轮换，便于验证累加
DURATIONS = [1.0, 2.0, 1.5, 0.8, 1.2, 2.5]


class FakeTTS(TTSProvider):
    """假 provider：产出真实 WAV，但内容可控。"""

    name = "fake-tts"
    supports_emotion = True
    languages = ("zh",)

    def __init__(self, fail_texts: set[str] | None = None) -> None:
        self.calls: list[str] = []
        #: 按**文本**而非调用序号决定失败 —— 否则重试成功后计数就对不上了
        self.fail_texts = fail_texts or set()

    def synthesize(self, request: TTSRequest, output_path: Path) -> TTSResult:
        self.calls.append(request.text)
        idx = len(self.calls)
        if request.text in self.fail_texts:
            return TTSResult(audio_path=None, duration_seconds=None, error_message="boom")

        dur = DURATIONS[(idx - 1) % len(DURATIONS)]
        output_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [FFMPEG, "-v", "error", "-y", "-f", "lavfi",
             "-i", f"sine=frequency=440:duration={dur}",
             "-ar", "22050", "-ac", "1", str(output_path)],
            check=True, capture_output=True, timeout=60,
        )
        return TTSResult(
            audio_path=output_path,
            duration_seconds=dur,
            sample_rate=22050,
            channels=1,
            codec="pcm_s16le",
        )

    def submit(self, request: dict) -> ProviderResult:  # pragma: no cover
        raise NotImplementedError

    def get_status(self, provider_task_id: str) -> ProviderResult:  # pragma: no cover
        raise NotImplementedError

    def fetch_result(self, provider_task_id: str) -> ProviderResult:  # pragma: no cover
        raise NotImplementedError


class NotReadyTTS(TTSProvider):
    name = "not-ready"

    def synthesize(self, request: TTSRequest, output_path: Path) -> TTSResult:
        raise ProviderNotReady("service down")

    def submit(self, request: dict):  # pragma: no cover
        raise NotImplementedError

    def get_status(self, provider_task_id: str):  # pragma: no cover
        raise NotImplementedError

    def fetch_result(self, provider_task_id: str):  # pragma: no cover
        raise NotImplementedError


# --------------------------------------------------------------------- 基本流程


@requires_ffmpeg
def test_segments_get_sequential_absolute_timeline(tmp_path: Path):
    prov = FakeTTS()
    speech = synthesize_segmented(
        prov,
        "甲甲甲甲甲。乙乙乙乙乙。丙丙丙丙丙。",
        voice_id="ref.wav",
        output_dir=tmp_path,
        max_units=6,
        min_units=4,
        gap_seconds=0.2,
    )

    assert len(speech.segments) == 3
    # 起点必须是 0
    assert speech.segments[0].start_seconds == 0.0
    # 每段 end = start + 实测时长
    for s in speech.segments:
        assert s.end_seconds == pytest.approx(s.start_seconds + s.duration_seconds, abs=1e-6)
    # 段间有 gap，且下一段起点 = 上一段结束 + gap
    for a, b in zip(speech.segments, speech.segments[1:]):
        assert b.start_seconds == pytest.approx(a.end_seconds + 0.2, abs=1e-6)


@requires_ffmpeg
def test_total_duration_reflects_gaps(tmp_path: Path):
    speech = synthesize_segmented(
        FakeTTS(), "甲。乙。丙。", voice_id="v", output_dir=tmp_path,
        max_units=4, gap_seconds=0.5,
    )
    expected = sum(s.duration_seconds for s in speech.segments) + 0.5 * (len(speech.segments) - 1)
    assert speech.total_duration == pytest.approx(expected, abs=1e-6)


@requires_ffmpeg
def test_duration_comes_from_real_probe_not_estimate(tmp_path: Path):
    """★ 时长取自 ffprobe 实测，不是按字数估算。"""
    speech = synthesize_segmented(
        FakeTTS(), "短。很长的一句话在这里。", voice_id="v",
        output_dir=tmp_path, max_units=6, gap_seconds=0.0,
    )
    assert speech.sample_rate == 22050
    for s in speech.segments:
        with wave.open(str(s.audio_path), "rb") as w:
            real = w.getnframes() / w.getframerate()
        assert s.duration_seconds == pytest.approx(real, abs=0.05)


# --------------------------------------------------------------------- 失败隔离


@requires_ffmpeg
def test_one_failed_segment_does_not_kill_the_rest(tmp_path: Path):
    """规范 §11.2：对失败的片段单独重试，其余照常产出。"""
    prov = FakeTTS(fail_texts={"乙乙乙乙乙。"})  # 第 2 段永远失败（按文本识别）
    speech = synthesize_segmented(
        prov, "甲甲甲甲甲。乙乙乙乙乙。丙丙丙丙丙。", voice_id="v",
        output_dir=tmp_path, max_units=6, min_units=4,
        max_attempts_per_segment=2,
    )

    assert len(speech.failed) == 1
    assert len(speech.segments) == 2, "三段中一段失败，其余两段应照常产出"
    assert speech.ok is False
    # 成功的 2 段各 1 次 + 失败的段重试 2 次 = 4 次调用
    assert len(prov.calls) == 4


@requires_ffmpeg
def test_provider_not_ready_aborts_immediately(tmp_path: Path):
    """provider 整体不可用时立即中止 —— 重试没有意义。"""
    with pytest.raises(ProviderNotReady, match="service down"):
        synthesize_segmented(
            NotReadyTTS(), "一段文本。", voice_id="v", output_dir=tmp_path,
        )


@requires_ffmpeg
def test_provider_not_ready_can_be_tolerated(tmp_path: Path):
    speech = synthesize_segmented(
        NotReadyTTS(), "一段文本。", voice_id="v", output_dir=tmp_path,
        stop_on_provider_not_ready=False,
    )
    assert speech.segments == []
    assert speech.failed


# --------------------------------------------------------------------- 缓存


@requires_ffmpeg
def test_cache_hit_skips_synthesis(tmp_path: Path):
    conn = connect_memory()
    prov = FakeTTS()
    kwargs = dict(
        voice_id="v", output_dir=tmp_path, conn=conn,
        project_id="p1", model_version="v1", gap_seconds=0.0,
    )
    first = synthesize_segmented(prov, "第一句。第二句。第三句。", max_units=5, **kwargs)
    calls_after_first = len(prov.calls)
    assert calls_after_first > 0

    second = synthesize_segmented(prov, "第一句。第二句。第三句。", max_units=5, **kwargs)
    assert len(prov.calls) == calls_after_first, "缓存命中时不应再次调用 provider"
    assert all(s.cached for s in second.segments)
    assert second.total_duration == pytest.approx(first.total_duration, abs=1e-6)


@requires_ffmpeg
def test_different_emotion_invalidates_cache(tmp_path: Path):
    """★ 情绪变了必须重新合成，否则会复用错情绪的音轨。"""
    conn = connect_memory()
    prov = FakeTTS()
    base = dict(voice_id="v", output_dir=tmp_path, conn=conn, project_id="p1", model_version="v1")
    synthesize_segmented(prov, "一句话。", max_units=5, emotion=EmotionSpec(label="fear"), **base)
    n = len(prov.calls)
    synthesize_segmented(prov, "一句话。", max_units=5, emotion=EmotionSpec(label="angry"), **base)
    assert len(prov.calls) > n, "换情绪后缓存键应变化"


# --------------------------------------------------------------------- 对接下游


@requires_ffmpeg
def test_to_audio_clips_feeds_timeline_directly(tmp_path: Path):
    """★ 分段结果可直接喂给 timeline，无需二次探测时长。"""
    speech = synthesize_segmented(
        FakeTTS(), "第一句。第二句。", voice_id="v", output_dir=tmp_path,
        max_units=5, gap_seconds=0.2,
    )
    clips = speech.to_audio_clips()
    assert len(clips) == len(speech.segments)
    assert all(c.duration_seconds and c.duration_seconds > 0 for c in clips.values())

    # 每段当做一个镜头，交给 compile_timeline
    shot = Shot(shot_id="s1", image_path=tmp_path / "x.png", audio_ids=list(clips))
    tl = compile_timeline([shot], clips, fps=24, width=640, height=360)

    # 时间线时长应等于 音频总长 + 段间静音（gap 已含在 end 里）
    assert tl.total_duration == pytest.approx(speech.total_duration, abs=0.1)


@requires_ffmpeg
def test_timeline_marks_and_cues_are_consistent(tmp_path: Path):
    speech = synthesize_segmented(
        FakeTTS(), "甲。乙。丙。", voice_id="v", output_dir=tmp_path,
        max_units=4, gap_seconds=0.0,
    )
    marks = speech.timeline_marks()
    cues = speech.to_cues()

    assert len(marks) == len(cues) == len(speech.segments)
    for m, c in zip(marks, cues):
        assert m[0] == c["start"] and m[1] == c["end"] and m[2] == c["text"]
    # 首条从 0 开始，末条到总时长结束
    assert cues[0]["start"] == 0.0
    assert cues[-1]["end"] == pytest.approx(speech.total_duration, abs=1e-6)


@requires_ffmpeg
def test_summary_is_serialisable(tmp_path: Path):
    speech = synthesize_segmented(
        FakeTTS(), "甲。乙。", voice_id="v", output_dir=tmp_path, max_units=4,
    )
    s = speech.summary()
    assert set(s) >= {"segments", "failed", "total_duration_seconds", "gap_seconds"}
