"""时间线编译单测（规范 §16.1：时间线起止时间 / 音频时长处理）。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from autodrama.services.timeline import (
    AudioClip,
    Motion,
    PadPolicy,
    Shot,
    TimelineError,
    compile_timeline,
    probe_audio,
)

FFMPEG = "ffmpeg"
requires_ffmpeg = pytest.mark.skipif(
    shutil.which(FFMPEG) is None, reason="ffmpeg not installed"
)


def _wav(path: Path, seconds: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}",
         "-ar", "24000", "-ac", "1", str(path)],
        check=True, capture_output=True, timeout=60,
    )
    return path


@requires_ffmpeg
def test_compile_uses_measured_audio_duration(tmp_path: Path) -> None:
    """★ 镜头时长来自实测音频，不是估算。"""
    clips = {}
    shots = []
    for i, secs in enumerate((1.5, 2.0), start=1):
        aid = f"a{i}"
        clips[aid] = probe_audio(
            AudioClip(audio_id=aid, file_path=_wav(tmp_path / f"{aid}.wav", secs), text=f"句{i}")
        )
        shots.append(Shot(shot_id=f"s{i}", image_path=tmp_path / "x.png", audio_ids=[aid]))

    tl = compile_timeline(shots, clips, fps=24, width=640, height=360)

    assert len(tl.items) == 2
    assert tl.items[0].start_seconds == 0.0
    assert tl.items[0].end_seconds == pytest.approx(1.5, abs=0.05)
    assert tl.items[1].start_seconds == pytest.approx(1.5, abs=0.05)
    assert tl.total_duration == pytest.approx(3.5, abs=0.1)


def test_unmeasured_audio_is_rejected():
    """未探测时长的音频必须报错 —— 防止按字数推算时间线。"""
    clips = {"a1": AudioClip(audio_id="a1", file_path=Path("nope.wav"))}
    shots = [Shot(shot_id="s1", image_path=Path("x.png"), audio_ids=["a1"])]
    with pytest.raises(TimelineError, match="no measured duration"):
        compile_timeline(shots, clips)


def test_unknown_audio_reference_is_rejected():
    shots = [Shot(shot_id="s1", image_path=Path("x.png"), audio_ids=["ghost"])]
    with pytest.raises(TimelineError, match="unknown audio"):
        compile_timeline(shots, {})


@requires_ffmpeg
def test_audio_longer_than_target_extends_shot_without_trimming(tmp_path: Path) -> None:
    """★ 音频超目标时不裁音频，而是延长镜头（裁旁白比画面拉长严重得多）。"""
    clip = probe_audio(
        AudioClip(audio_id="a1", file_path=_wav(tmp_path / "a1.wav", 3.0))
    )
    shots = [
        Shot(
            shot_id="s1",
            image_path=tmp_path / "x.png",
            audio_ids=["a1"],
            duration_target_seconds=1.0,
        )
    ]
    tl = compile_timeline(shots, {"a1": clip})

    assert tl.items[0].duration == pytest.approx(3.0, abs=0.05)
    assert any("超出目标" in w for w in tl.warnings)


@requires_ffmpeg
def test_pad_silence_policy_extends_to_target(tmp_path: Path) -> None:
    clip = probe_audio(
        AudioClip(audio_id="a1", file_path=_wav(tmp_path / "a1.wav", 1.0))
    )
    shots = [
        Shot(
            shot_id="s1",
            image_path=tmp_path / "x.png",
            audio_ids=["a1"],
            duration_target_seconds=3.0,
        )
    ]
    tl = compile_timeline(shots, {"a1": clip}, pad_policy=PadPolicy.SILENCE)
    assert tl.items[0].duration == pytest.approx(3.0, abs=0.05)
    assert any("补静音" in w for w in tl.warnings)


@requires_ffmpeg
def test_accept_short_policy_keeps_actual_duration(tmp_path: Path) -> None:
    clip = probe_audio(
        AudioClip(audio_id="a1", file_path=_wav(tmp_path / "a1.wav", 1.0))
    )
    shots = [
        Shot(
            shot_id="s1",
            image_path=tmp_path / "x.png",
            audio_ids=["a1"],
            duration_target_seconds=3.0,
        )
    ]
    tl = compile_timeline(shots, {"a1": clip}, pad_policy=PadPolicy.ACCEPT_SHORT)
    assert tl.items[0].duration == pytest.approx(1.0, abs=0.05)


@requires_ffmpeg
def test_too_short_shot_is_rejected(tmp_path: Path) -> None:
    clip = probe_audio(
        AudioClip(audio_id="a1", file_path=_wav(tmp_path / "a1.wav", 0.2))
    )
    shots = [Shot(shot_id="s1", image_path=tmp_path / "x.png", audio_ids=["a1"])]
    with pytest.raises(TimelineError, match="min"):
        compile_timeline(shots, {"a1": clip}, min_shot_seconds=0.5)


@requires_ffmpeg
def test_coverage_metrics_separate_l0_from_l3(tmp_path: Path) -> None:
    """★ 规范 §9.2：生成式动态覆盖率与运动覆盖率是两个口径，不能混。"""
    clips = {}
    shots = []
    for i in range(4):
        aid = f"a{i}"
        clips[aid] = probe_audio(
            AudioClip(audio_id=aid, file_path=_wav(tmp_path / f"{aid}.wav", 2.0))
        )
        # 第 4 个镜头才是 L3 生成式动态，其余是 L0 静态+轻运动
        shots.append(
            Shot(
                shot_id=f"s{i}",
                image_path=tmp_path / "x.png",
                audio_ids=[aid],
                motion=Motion.NONE if i == 3 else Motion.KEN_BURNS_IN,
                is_generated_dynamic=(i == 3),
                generated_video_path=(tmp_path / "v.mp4") if i == 3 else None,
            )
        )

    tl = compile_timeline(shots, clips)

    # L3 只有 1/4 时长
    assert tl.dynamic_coverage_generated() == pytest.approx(0.25, abs=0.02)
    # L0 轻运动覆盖 3/4，第 4 个是 none
    assert tl.dynamic_coverage_motion() == pytest.approx(0.75, abs=0.02)
    # 两个口径必须能同时读出且不相等 —— 否则会系统性高估 L3 产出
    assert tl.dynamic_coverage_generated() != tl.dynamic_coverage_motion()


def test_empty_shot_list_is_rejected():
    with pytest.raises(TimelineError, match="no shots"):
        compile_timeline([], {})
