"""字幕生成单测（规范 §16.1：字幕时间戳转换）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from autodrama.services.subtitle import (
    SubtitleCue,
    build_ass,
    build_cues,
    build_srt,
    format_ass_time,
    format_srt_time,
    split_for_subtitle,
    write_srt,
)
from autodrama.services.timeline import Motion, Timeline, TimelineItem


# --------------------------------------------------------------------- 时间戳


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (0.0, "00:00:00,000"),
        (1.5, "00:00:01,500"),
        (61.25, "00:01:01,250"),
        (3661.004, "01:01:01,004"),
    ],
)
def test_srt_time_format(seconds, expected):
    assert format_srt_time(seconds) == expected


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (0.0, "0:00:00.00"),
        (1.5, "0:00:01.50"),
        (61.25, "0:01:01.25"),
    ],
)
def test_ass_time_format(seconds, expected):
    assert format_ass_time(seconds) == expected


def test_negative_timestamp_rejected():
    with pytest.raises(ValueError, match="negative"):
        format_srt_time(-1.0)
    with pytest.raises(ValueError, match="negative"):
        format_ass_time(-0.5)


# --------------------------------------------------------------------- 拆句


def test_short_text_is_not_split():
    assert split_for_subtitle("她停下脚步。") == ["她停下脚步。"]


def test_long_text_splits_on_punctuation():
    text = "夜幕降临，主角终于抵达旧城区，霓虹在湿漉漉的地面上碎成一片一片，她停下脚步听见了身后的脚步声。"
    parts = split_for_subtitle(text, max_chars=20)
    assert len(parts) > 1
    assert "".join(parts) == text, "拆句不得丢字"


# --------------------------------------------------------------------- 从时间线生成


def _tl() -> Timeline:
    tl = Timeline(fps=24, width=1920, height=1080)
    tl.items = [
        TimelineItem(
            shot_id="s1", start_seconds=0.0, end_seconds=3.0,
            image_path=Path("a.png"), motion=Motion.KEN_BURNS_IN,
            audio_paths=[Path("a.wav")], subtitle_text="第一句旁白。",
        ),
        TimelineItem(
            shot_id="s2", start_seconds=3.0, end_seconds=7.5,
            image_path=Path("b.png"), motion=Motion.PAN_LEFT,
            audio_paths=[Path("b.wav")], subtitle_text="第二句旁白。",
        ),
    ]
    return tl


def test_cues_use_timeline_timestamps():
    """★ 字幕时间戳必须取时间线的真实音频时间，不取剧本预计时长。"""
    cues = build_cues(_tl())
    assert len(cues) == 2
    assert cues[0].start == 0.0
    assert cues[0].end == pytest.approx(3.0)
    assert cues[1].start == pytest.approx(3.0)
    assert cues[1].end == pytest.approx(7.5)


def test_cues_skip_empty_text():
    tl = _tl()
    tl.items[1].subtitle_text = None
    cues = build_cues(tl)
    assert len(cues) == 1


def test_long_shot_text_is_split_and_distributed_within_shot():
    tl = _tl()
    tl.items[0].subtitle_text = (
        "夜幕降临，主角终于抵达旧城区，霓虹在湿漉漉的地面上碎成一片一片，"
        "她停下脚步听见了身后的脚步声。"
    )
    cues = build_cues(tl)
    shot1 = [c for c in cues if c.start < 3.0]
    assert len(shot1) > 1
    # 全部落在该镜头区间内，不越界
    for c in shot1:
        assert 0.0 <= c.start < c.end <= 3.0 + 1e-6
    # 不重叠
    for a, b in zip(shot1, shot1[1:]):
        assert a.end <= b.start + 1e-6


def test_srt_output_is_wellformed():
    cues = build_cues(_tl())
    srt = build_srt(cues)
    assert "1\n00:00:00,000 --> 00:00:03,000\n第一句旁白。" in srt
    assert "2\n00:00:03,000 --> 00:00:07,500\n第二句旁白。" in srt


def test_ass_has_header_and_dialogue():
    cues = build_cues(_tl())
    ass = build_ass(cues, width=1920, height=1080)
    assert "[Script Info]" in ass
    assert "PlayResX: 1920" in ass
    assert "Style: Default" in ass
    assert ass.count("Dialogue:") == len(cues)


def test_write_srt(tmp_path: Path):
    cues = build_cues(_tl())
    p = write_srt(cues, tmp_path / "out.srt")
    assert p.exists()
    assert "第一句旁白" in p.read_text(encoding="utf-8")


def test_cue_indices_are_sequential():
    cues = build_cues(_tl())
    assert [c.index for c in cues] == list(range(1, len(cues) + 1))
