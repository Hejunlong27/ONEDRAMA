"""分段器单测（规范 §16.1：字幕时间戳转换 / 音频时长处理）。"""

from __future__ import annotations

import pytest

from autodrama.providers.tts.segmenter import (
    TextSegment,
    estimate_units,
    has_unbalanced_quotes,
    segment_stats,
    split_respecting_quotes,
    split_text,
)


def test_short_text_stays_one_segment():
    segs = split_text("她停下脚步。")
    assert len(segs) == 1
    assert segs[0].text == "她停下脚步。"
    assert segs[0].index == 1


def test_empty_text_yields_nothing():
    assert split_text("") == []
    assert split_text("   ") == []
    assert split_text(None) == []  # type: ignore[arg-type]


def test_long_text_is_split():
    text = "夜幕降临，主角终于抵达旧城区。" * 20
    segs = split_text(text, max_units=60)
    assert len(segs) > 1
    # 不得丢字
    assert "".join(s.text for s in segs) == text


def test_split_prefers_sentence_end():
    text = "第一句话。第二句话。第三句话。"
    segs = split_text(text, max_units=12)
    assert all(s.text.endswith(("。", "！", "？")) or s is segs[-1] for s in segs)


def test_segments_stay_within_limit_when_possible():
    text = "她走进房间，看见桌上的信，然后停下了脚步。" * 8
    segs = split_text(text, max_units=50)
    # 允许轻微超出（标点优先），但不应出现远超上限的段
    assert max(estimate_units(s.text) for s in segs) <= 50 * 1.6


def test_indices_are_sequential():
    segs = split_text("一。二。三。四。五。" * 6, max_units=8)
    assert [s.index for s in segs] == list(range(1, len(segs) + 1))


def test_tail_fragment_is_merged():
    segs = split_text("这是一段较长的文本内容用来触发切分行为。" * 5 + "嗯。", max_units=30)
    # 末尾的「嗯。」不应单独成段
    assert segs[-1].text != "嗯。"


# --------------------------------------------------------------------- 单位估算


def test_estimate_units_for_chinese():
    assert estimate_units("你好世界") == 4


def test_estimate_units_counts_latin_words():
    assert estimate_units("hello world") >= 2


def test_estimate_units_ignores_punctuation():
    assert estimate_units("你好，世界！") == 4


# --------------------------------------------------------------------- 引号保护


def test_unbalanced_quotes_detected():
    assert has_unbalanced_quotes("他说：「你好。") is True
    assert has_unbalanced_quotes("他说：「你好。」") is False


def test_dialogue_is_not_split_across_segments():
    """★ 切开对白会导致模型语气断层，必须合并。"""
    text = "「你别过来，」她颤抖着说，「我真的会喊人的，你听见没有。」"
    segs = split_respecting_quotes(text, max_units=10)
    for s in segs:
        assert not has_unbalanced_quotes(s.text), f"引号不成对: {s.text}"


def test_balanced_quotes_are_left_alone():
    text = "普通叙述句，没有引号。再来一句普通的。"
    segs = split_respecting_quotes(text, max_units=8)
    assert all(not has_unbalanced_quotes(s.text) for s in segs)


def test_quote_protection_preserves_all_text():
    text = "他说：「今天天气不错。」她回答：「是啊，很适合出门。」然后又沉默了。"
    segs = split_respecting_quotes(text, max_units=8)
    assert "".join(s.text for s in segs) == text


# --------------------------------------------------------------------- 统计


def test_segment_stats():
    segs = split_text("一二三四五。六七八九十。", max_units=6)
    st = segment_stats(segs)
    assert st["count"] == len(segs)
    assert st["total_chars"] == 12
    assert st["unbalanced_quote_segments"] == 0


def test_segment_stats_empty():
    assert segment_stats([]) == {"count": 0}
