"""旁白到镜头的分配单测。

分配规则错了会导致时间线长度对不上、成片出现静音段或截断，
所以这里把「段少/段多/无旁白」三种情形都钉住。
"""

from __future__ import annotations

import pytest

from autodrama.services.shot_speech import (
    ShotSpeech,
    allocation_stats,
    assign_text_to_shots,
)


def _ids(n: int) -> list[str]:
    return [f"shot_{i:02d}" for i in range(1, n + 1)]


def test_no_shots_returns_empty():
    assert assign_text_to_shots("一些文本。", []) == []


def test_empty_script_marks_all_shots_silent():
    out = assign_text_to_shots("", _ids(3))
    assert len(out) == 3
    assert all(a.is_silent for a in out)


def test_equal_segments_map_one_to_one():
    text = "甲甲甲甲甲。乙乙乙乙乙。丙丙丙丙丙。"
    out = assign_text_to_shots(text, _ids(3), max_units=6, min_units=4)
    assert len(out) == 3
    assert all(not a.is_silent for a in out)
    assert "甲" in out[0].text and "乙" in out[1].text and "丙" in out[2].text


def test_more_shots_than_segments_leaves_some_silent():
    text = "甲甲甲甲甲。乙乙乙乙乙。"
    out = assign_text_to_shots(text, _ids(5), max_units=6, min_units=4)
    assert len(out) == 5
    silent = [a for a in out if a.is_silent]
    assert silent, "段数少于镜头数时应有纯画面镜头"


def test_silent_shots_are_distributed_not_piled_at_end():
    """★ 静音镜头应分散开，不能连续堆成长串 —— 否则会出现整段空镜。"""
    text = "甲甲甲甲甲。乙乙乙乙乙。"
    out = assign_text_to_shots(text, _ids(6), max_units=6, min_units=4)
    silent = {i for i, a in enumerate(out) if a.is_silent}
    assert silent, "应有静音镜头"

    # 求最长连续静音镜头数
    longest = run = 0
    for i in range(len(out)):
        run = run + 1 if i in silent else 0
        longest = max(longest, run)

    assert longest <= len(out) // 2, (
        f"静音镜头连续过长（{longest} 个），分布: {sorted(silent)}"
    )


def test_more_segments_than_shots_merges():
    text = "甲甲甲甲甲。" * 8
    out = assign_text_to_shots(text, _ids(3), max_units=6, min_units=4)
    assert len(out) == 3
    assert all(not a.is_silent for a in out), "段多于镜头时不应有静音镜头"


def test_no_text_is_lost_in_allocation():
    text = "甲甲甲甲甲。乙乙乙乙乙。丙丙丙丙丙。丁丁丁丁丁。"
    out = assign_text_to_shots(text, _ids(7), max_units=6, min_units=4)
    joined = "".join(a.text for a in out)
    assert joined == text, "分配过程不得丢字"


def test_text_order_is_preserved():
    text = "第一句在这里。第二句在这里。第三句在这里。"
    out = assign_text_to_shots(text, _ids(3), max_units=8, min_units=5)
    positions = []
    for a in out:
        positions.append(text.find(a.text) if a.text else -1)
    real = [p for p in positions if p >= 0]
    assert real == sorted(real), "旁白顺序必须与镜头顺序一致"


def test_assignments_carry_segment_objects():
    text = "甲甲甲甲甲。乙乙乙乙乙。"
    out = assign_text_to_shots(text, _ids(2), max_units=6, min_units=4)
    assert all(isinstance(a, ShotSpeech) for a in out)
    for a in out:
        if not a.is_silent:
            assert a.segments
            assert "".join(s.text for s in a.segments) == a.text


def test_allocation_stats():
    text = "甲甲甲甲甲。乙乙乙乙乙。"
    out = assign_text_to_shots(text, _ids(5), max_units=6, min_units=4)
    st = allocation_stats(out)
    assert st["shots"] == 5
    assert st["with_narration"] + st["silent"] == 5
    assert st["total_chars"] == len(text)
    assert len(st["silent_shot_ids"]) == st["silent"]
