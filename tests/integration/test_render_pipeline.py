"""渲染流水线集成测试（规范 §16.2：最终 MP4 合成）。

真跑 FFmpeg，不做 mock —— 这个模块的全部价值就在于「真的产出一个能播的 MP4」。
为控制耗时，使用小分辨率与短时长。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from autodrama.render.ffmpeg import (
    RenderProfile,
    build_zoompan_filter,
    ensure_ffmpeg_available,
    render_image_segment,
)
from autodrama.render.pipeline import render_timeline
from autodrama.services.media_probe import probe
from autodrama.services.timeline import (
    AudioClip,
    Motion,
    Shot,
    compile_timeline,
    probe_audio,
)

FFMPEG = "ffmpeg"
requires_ffmpeg = pytest.mark.skipif(
    shutil.which(FFMPEG) is None, reason="ffmpeg not installed"
)

PROFILE = RenderProfile(width=320, height=180, fps=8, crf=30, preset="ultrafast")


def _img(path: Path, color: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi",
         "-i", f"color=c={color}:s=320x180", "-frames:v", "1", str(path)],
        check=True, capture_output=True, timeout=60,
    )
    return path


def _wav(path: Path, seconds: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}",
         "-ar", "24000", "-ac", "1", str(path)],
        check=True, capture_output=True, timeout=60,
    )
    return path


# --------------------------------------------------------------------- 滤镜


def test_zoompan_filter_differs_by_motion():
    a = build_zoompan_filter(Motion.KEN_BURNS_IN, 2.0, PROFILE)
    b = build_zoompan_filter(Motion.PAN_LEFT, 2.0, PROFILE)
    assert a != b
    assert "zoompan" in a
    assert ":fps=8" in a


def test_motion_none_produces_no_zoompan():
    f = build_zoompan_filter(Motion.NONE, 1.0, PROFILE)
    assert "zoompan" not in f


def test_motion_none_filter_has_no_bare_scale_suffix():
    """★ 回归：旧实现在 NONE 分支拼出 `...,scale=W:H,s=WxH` ——
    `s=WxH` 是残缺表达式（缺 filter 名），ffmpeg 直接 EINVAL(-22)，
    整条渲染会在第一个静态镜头就挂。这里断言不存在裸参数段。"""
    f = build_zoompan_filter(Motion.NONE, 1.0, PROFILE)
    for seg in f.split(","):
        head = seg.split("=")[0].split(":")[0].strip()
        assert head and not head[0].isdigit(), (
            f"滤镜段 '{seg}' 缺少 filter 名（会 EINVAL）"
        )
    assert "fps=" not in f, "静态分支不应再带 fps（由输出参数 -r 统一控制）"


@requires_ffmpeg
def test_motion_none_actually_renders(tmp_path: Path):
    """★ 只断言字符串是不够的 —— 真正跑一遍 ffmpeg。"""
    img = _img(tmp_path / "flat.png", "0x334455")
    out = tmp_path / "flat.mp4"
    res = render_image_segment(img, Motion.NONE, 1.5, out, PROFILE, ffmpeg_bin=FFMPEG)
    assert res.ok, f"静态镜头渲染失败: {res.error}"
    assert out.exists() and out.stat().st_size > 0


def test_ffmpeg_availability_probe():
    info = ensure_ffmpeg_available(FFMPEG)
    assert info["available"] is True
    assert "ffmpeg" in info["version_line"].lower()


# --------------------------------------------------------------------- 端到端


@requires_ffmpeg
def test_render_timeline_produces_valid_mp4(tmp_path: Path):
    clips: dict[str, AudioClip] = {}
    shots: list[Shot] = []
    for i, (secs, color, motion) in enumerate(
        [(1.0, "0x203040", Motion.KEN_BURNS_IN), (1.0, "0x402030", Motion.PAN_LEFT)],
        start=1,
    ):
        img = _img(tmp_path / f"s{i}.png", color)
        aid = f"a{i}"
        clips[aid] = probe_audio(
            AudioClip(audio_id=aid, file_path=_wav(tmp_path / f"{aid}.wav", secs),
                      text=f"第{i}句旁白。")
        )
        shots.append(Shot(shot_id=f"s{i}", image_path=img, audio_ids=[aid], motion=motion))

    tl = compile_timeline(shots, clips, fps=PROFILE.fps,
                          width=PROFILE.width, height=PROFILE.height)

    out = tmp_path / "out.mp4"
    report = render_timeline(
        tl, out,
        work_dir=tmp_path / "work",
        profile=PROFILE,
        burn_subtitles=True,
        reuse_existing_segments=False,
        ffmpeg_bin=FFMPEG,
    )

    assert report.ok, f"{report.failed_stage}: {report.error}"
    assert out.exists()
    assert report.segments_rendered == 2

    info = probe(out)
    assert info.has_video and info.has_audio
    assert info.width == 320 and info.height == 180
    assert info.duration_seconds == pytest.approx(tl.total_duration, abs=0.5)

    # 质量门必须给出结论
    assert report.quality is not None
    assert report.quality.passed

    # 字幕文件落盘
    assert report.subtitle_srt is not None and report.subtitle_srt.exists()
    assert "旁白" in report.subtitle_srt.read_text(encoding="utf-8")

    # 规范 §12.3 要求保存完整 FFmpeg 命令
    assert len(report.commands) >= 5
    assert all("ffmpeg" in c for c in report.commands)


@requires_ffmpeg
def test_segment_reuse_skips_rerender(tmp_path: Path):
    """增量重渲：第二次调用应复用已有段落，不重复编码。"""
    img = _img(tmp_path / "s.png", "0x304050")
    clip = probe_audio(
        AudioClip(audio_id="a", file_path=_wav(tmp_path / "a.wav", 1.0), text="文本")
    )
    shots = [Shot(shot_id="s1", image_path=img, audio_ids=["a"])]
    tl = compile_timeline(shots, {"a": clip}, fps=PROFILE.fps,
                          width=PROFILE.width, height=PROFILE.height)

    work = tmp_path / "work"
    first = render_timeline(tl, tmp_path / "o1.mp4", work_dir=work,
                            profile=PROFILE, ffmpeg_bin=FFMPEG)
    assert first.ok and first.segments_rendered == 1 and first.segments_reused == 0

    second = render_timeline(tl, tmp_path / "o2.mp4", work_dir=work,
                             profile=PROFILE, ffmpeg_bin=FFMPEG)
    assert second.ok
    assert second.segments_reused == 1, "已有段落应被复用"
    assert second.segments_rendered == 0


@requires_ffmpeg
def test_missing_image_fails_cleanly(tmp_path: Path):
    clip = probe_audio(
        AudioClip(audio_id="a", file_path=_wav(tmp_path / "a.wav", 1.0), text="x")
    )
    shots = [Shot(shot_id="s1", image_path=tmp_path / "ghost.png", audio_ids=["a"])]
    tl = compile_timeline(shots, {"a": clip}, fps=PROFILE.fps,
                          width=PROFILE.width, height=PROFILE.height)

    report = render_timeline(tl, tmp_path / "out.mp4", work_dir=tmp_path / "w",
                             profile=PROFILE, ffmpeg_bin=FFMPEG)
    assert report.ok is False
    assert report.failed_stage is not None
    assert report.error


@requires_ffmpeg
def test_empty_timeline_is_rejected(tmp_path: Path):
    from autodrama.services.timeline import Timeline

    report = render_timeline(Timeline(), tmp_path / "out.mp4", profile=PROFILE)
    assert report.ok is False
    assert report.failed_stage == "validate"
