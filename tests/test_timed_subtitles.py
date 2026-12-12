"""句级字幕时间戳：显式 cues 必须覆盖镜头均分。"""

from __future__ import annotations

from pathlib import Path

from autodrama.render.pipeline import render_timeline
from autodrama.services.subtitle import SubtitleCue, build_cues
from autodrama.services.timeline import AudioClip, Motion, Shot, compile_timeline


def _image(tmp_path: Path, name: str = "a.png") -> Path:
    p = tmp_path / name
    # 1x1 合法 PNG，够 ffmpeg 读
    p.write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d494844520000000100000001080600000"
            "01f15c4890000000a49444154789c6300010000050001"
            "0d0a2db40000000049454e44ae426082"
        )
    )
    return p


def _wav(tmp_path: Path, name: str, seconds: float) -> Path:
    import wave

    p = tmp_path / name
    rate = 16000
    frames = int(rate * seconds)
    with wave.open(str(p), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)
    return p


def _timeline(tmp_path: Path, durations: list[float]):
    a1 = _wav(tmp_path, "a1.wav", durations[0])
    a2 = _wav(tmp_path, "a2.wav", durations[1])
    shot = Shot(
        shot_id="s1",
        image_path=_image(tmp_path),
        audio_ids=["c1", "c2"],
        motion=Motion.KEN_BURNS_IN,
    )
    clips = {
        "c1": AudioClip("c1", a1, duration_seconds=durations[0], text="第一句。"),
        "c2": AudioClip("c2", a2, duration_seconds=durations[1], text="第二句。"),
    }
    return compile_timeline([shot], clips, fps=24, width=320, height=240)


def test_build_cues_splits_within_shot(tmp_path: Path) -> None:
    """默认行为（无显式 cues）：一个镜头内的文本被均分 —— 这就是要避免的精度损失。"""
    tl = _timeline(tmp_path, [2.0, 2.0])
    cues = build_cues(tl)
    assert cues, "默认应至少产出一条字幕"
    # 镜头级：整段 4s 的字幕起点必然从 0 开始
    assert cues[0].start == 0.0


def test_explicit_cues_override_shot_level_split(tmp_path: Path) -> None:
    """传入逐句实测时间戳后，第一条字幕结束时间应等于第一句真实时长。"""
    tl = _timeline(tmp_path, [1.5, 2.5])
    explicit = [
        SubtitleCue(index=1, start=0.0, end=1.5, text="第一句。", style="hook"),
        SubtitleCue(index=2, start=1.5, end=4.0, text="第二句。", style="fast"),
    ]
    out = tmp_path / "out" / "final.mp4"
    report = render_timeline(
        tl, out, work_dir=tmp_path / "work", cues=explicit, ffmpeg_bin="ffmpeg"
    )
    assert report.ok, f"渲染失败: {report.failed_stage}: {report.error}"
    assert report.subtitle_count == 2
    ass = report.subtitle_ass.read_text(encoding="utf-8")
    assert "0:00:01.50" in ass, "句级时间戳应原样写进 ASS，而不是被镜头时长覆盖"
    assert "第一句。" in ass and "第二句。" in ass


def test_empty_explicit_cues_still_fails_loudly(tmp_path: Path) -> None:
    """要求烧字幕但一条都没有 —— 必须失败，不能交一个没字幕的片子。"""
    tl = _timeline(tmp_path, [1.0, 1.0])
    report = render_timeline(
        tl, tmp_path / "o" / "f.mp4", work_dir=tmp_path / "w", cues=[], ffmpeg_bin="ffmpeg"
    )
    assert not report.ok
    assert report.failed_stage == "subtitle_empty"
