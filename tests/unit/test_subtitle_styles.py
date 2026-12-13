"""字幕样式与"字幕丢失"防护的测试。

## 背景（2026-10-19 踩到的坑）

`rerender_shot.py` 构造 `AudioClip` 时忘了传 `text`，于是
`TimelineItem.subtitle_text` 全是 `None` → **整片没有字幕**。

而这个失败是**静默的**：成片照常产出、质量门 8/8 全过、时长误差 0.004 s。
我一度以为是"字幕样式没生效"，查了半天才发现是文本根本没进管线。

本模块锁住两件事：
  1. 节奏档位 → 字幕样式的映射必须正确
  2. 「要求烧字幕却一条都没有」必须显式失败，不能静默出片
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from autodrama.render.ffmpeg import RenderProfile
from autodrama.render.pipeline import render_timeline
from autodrama.services.subtitle import (
    _STYLE_BY_PACING,
    _STYLE_LABELS,
    SubtitleCue,
    build_ass,
    build_cues,
)
from autodrama.services.timeline import (
    AudioClip,
    Motion,
    Shot,
    compile_timeline,
)

FFMPEG = "ffmpeg"
PROFILE = RenderProfile(width=320, height=180, fps=8, crf=28, preset="ultrafast")

requires_ffmpeg = pytest.mark.skipif(
    shutil.which(FFMPEG) is None, reason="需要 ffmpeg"
)


# ------------------------------------------------------------ 样式映射


def test_pacing_maps_to_style():
    """hook/fast 才强调；其余留默认 —— 全片都强调等于没强调。"""
    assert _STYLE_BY_PACING["hook"] == "hook"
    assert _STYLE_BY_PACING["fast"] == "fast"
    for neutral in ("normal", "beat", "hold"):
        assert neutral not in _STYLE_BY_PACING


def test_all_styles_have_labels_and_fx():
    from autodrama.services.subtitle import _STYLE_FX

    for style in ("", "hook", "fast"):
        assert style in _STYLE_LABELS
        assert style in _STYLE_FX


# ------------------------------------------------------------ ASS 输出


def test_build_ass_emits_three_styles():
    ass = build_ass([SubtitleCue(1, 0.0, 1.0, "测试。", style="hook")])
    for name in ("Default", "Fast", "Hook"):
        assert f"Style: {name}," in ass


def test_hook_is_bigger_and_colored():
    """hook 必须比默认字号大，且不是白色。"""
    import re

    ass = build_ass([SubtitleCue(1, 0.0, 1.0, "x")])
    sizes = {}
    colors = {}
    for line in ass.splitlines():
        # 字体名可能带空格（"Microsoft YaHei"），所以字体段用 [^,]+ 而非 \S+
        m = re.match(r"Style: (\w+),([^,]+),(\d+),(&H\w+)", line)
        if m:
            sizes[m.group(1)] = int(m.group(3))
            colors[m.group(1)] = m.group(4)
    assert sizes["Hook"] > sizes["Default"]
    assert sizes["Fast"] >= sizes["Default"]
    assert colors["Hook"] != colors["Default"], "hook 应该换颜色"


def test_hook_fx_has_pop_animation():
    ass = build_ass([SubtitleCue(1, 0.0, 1.0, "门开了。", style="hook")])
    dialogue = [ln for ln in ass.splitlines() if ln.startswith("Dialogue:")][0]
    assert "Hook" in dialogue
    assert r"\fad" in dialogue
    assert r"\t(" in dialogue, "hook 应该有缩放补间（弹一下）"


def test_unknown_style_falls_back_to_default():
    ass = build_ass([SubtitleCue(1, 0.0, 1.0, "x", style="不存在的样式")])
    dialogue = [ln for ln in ass.splitlines() if ln.startswith("Dialogue:")][0]
    assert ",Default," in dialogue


# ------------------------------------------------------------ cue 生成


def _timeline(tmp: Path, *, with_text: bool, pacings: list[str]):
    clips: dict[str, AudioClip] = {}
    shots: list[Shot] = []
    for i, pacing in enumerate(pacings, start=1):
        wav = tmp / f"a{i}.wav"
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
             "-i", "anullsrc=r=22050:cl=mono:d=1.0", "-c:a", "pcm_s16le", str(wav)],
            check=True, capture_output=True, timeout=60,
        )
        img = tmp / f"s{i}.png"
        subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
             "-i", f"color=c=0x334455:s=64x64:d=1", "-frames:v", "1",
             "-threads", "1", str(img)],
            check=True, capture_output=True, timeout=60,
        )
        aid = f"a{i}"
        clips[aid] = AudioClip(
            audio_id=aid, file_path=wav, duration_seconds=1.0,
            text=f"第{i}句。" if with_text else "",
        )
        shots.append(Shot(shot_id=f"s{i}", image_path=img, audio_ids=[aid],
                          motion=Motion.NONE, pacing=pacing))
    return compile_timeline(shots, clips, fps=PROFILE.fps,
                            width=PROFILE.width, height=PROFILE.height)


def test_build_cues_assigns_style_by_pacing(tmp_path: Path):
    tl = _timeline(tmp_path, with_text=True, pacings=["hook", "fast", "beat"])
    cues = build_cues(tl)
    assert len(cues) == 3
    assert [c.style for c in cues] == ["hook", "fast", ""]


@requires_ffmpeg
def test_empty_subtitles_fail_loudly(tmp_path: Path):
    """★ 核心防护：要求烧字幕却没有字幕文本 → 必须失败，不能静默出片。"""
    tl = _timeline(tmp_path, with_text=False, pacings=["hook", "beat"])
    rep = render_timeline(tl, tmp_path / "out.mp4", work_dir=tmp_path / "work",
                          profile=PROFILE, burn_subtitles=True,
                          reuse_existing_segments=False, ffmpeg_bin=FFMPEG)
    assert rep.ok is False
    assert rep.failed_stage == "subtitle_empty"
    assert "没有任何字幕文本" in (rep.error or "")


@requires_ffmpeg
def test_subtitle_count_reported(tmp_path: Path):
    tl = _timeline(tmp_path, with_text=True, pacings=["hook", "beat"])
    rep = render_timeline(tl, tmp_path / "out.mp4", work_dir=tmp_path / "work",
                          profile=PROFILE, burn_subtitles=True,
                          reuse_existing_segments=False, ffmpeg_bin=FFMPEG)
    assert rep.ok is True, rep.error
    assert rep.subtitle_count == 2
    assert rep.to_dict()["subtitle_count"] == 2


# ---------------------------------------------------------------------------
# 回归：定位标签必须落在 {…} 里
#
# 实况：`\an5\pos()` 曾经写在花括号**外面**，libass 把它当普通文字画到画面上 ——
# 成片字幕前一直挂着一串字面的 "\an5\pos(240,518)"。这个错误只有看像素才能发现，
# 只断言「文本包含 \pos」的测试是拦不住的，必须检查花括号的位置。
# ---------------------------------------------------------------------------


def _text_field(dialogue: str) -> str:
    """取出 Dialogue 行里 Text 那一列（第 10 列之后）。"""
    return dialogue.split(",,0,0,0,,", 1)[1]


def test_position_tag_is_wrapped_in_braces() -> None:
    from autodrama.services.subtitle import SubtitleCue, build_ass

    ass = build_ass(
        [SubtitleCue(index=1, start=0.0, end=2.0, text="测试字幕")],
        width=480,
        height=864,
        anchor_x=0.5,
        anchor_y=0.6,
    )
    dialogue = [ln for ln in ass.splitlines() if ln.startswith("Dialogue")][0]
    text_field = _text_field(dialogue)

    assert text_field.startswith("{"), "覆盖标签必须紧跟花括号"
    assert "\\an5\\pos(240,518)" in text_field
    # 花括号之前的任何反斜杠都意味着「标签被当成了正文」
    head = text_field.split("{", 1)[0]
    assert "\\" not in head, f"花括号外面出现了反斜杠: {head!r}"


def test_style_fx_and_position_share_one_block() -> None:
    """特效与定位要合在同一个块里，两个块交替会让位置信息失效。"""
    from autodrama.services.subtitle import SubtitleCue, build_ass

    ass = build_ass(
        [SubtitleCue(index=1, start=0.0, end=2.0, text="钩子", style="hook")],
        width=480,
        height=864,
        anchor_x=0.3,
        anchor_y=0.7,
    )
    dialogue = [ln for ln in ass.splitlines() if ln.startswith("Dialogue")][0]
    text_field = _text_field(dialogue)

    assert text_field.count("{") == 1, "只应有一个覆盖块"
    assert "\\pos(144,605)" in text_field   # 480*0.3, 864*0.7
    assert "\\t(0,150" in text_field        # hook 的入场特效仍在


def test_no_position_tag_when_anchor_absent() -> None:
    from autodrama.services.subtitle import SubtitleCue, build_ass

    ass = build_ass(
        [SubtitleCue(index=1, start=0.0, end=2.0, text="普通")], width=480, height=864
    )
    dialogue = [ln for ln in ass.splitlines() if ln.startswith("Dialogue")][0]
    assert "\\pos" not in dialogue

