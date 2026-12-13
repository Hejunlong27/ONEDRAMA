"""制作方案与分集切分的行为测试。

覆盖三类容易出错的地方：

1. **时长估算** —— 用字数还是用目标值，会直接影响预算差 30%
2. **分集切点** —— 不能把镜头切两半、短尾巴要并回上一集
3. **分集渲染切分** —— 时间归零后字幕必须跟着平移，否则第 2 集起全错位

第 3 类不跑 ffmpeg：只验证切片与字幕平移这两个纯计算。
"""

from __future__ import annotations

import pytest

from autodrama.services.project_plan import (
    CHARS_PER_SECOND,
    DEFAULT_EPISODE_MINUTES,
    MIN_SHOT_SECONDS,
    apply_plan,
    build_plan,
    ceil_episodes_for_minutes,
    estimate_shot_seconds,
    group_episodes,
    resolution_key,
)


def _shot(sid: str, *, seconds: float | None = None, narration: str = "", scene: str = "s1"):
    data = {"shot_id": sid, "scene_id": scene, "order_index": 1}
    if seconds is not None:
        data["duration_target_seconds"] = seconds
    if narration:
        data["narration"] = narration
    return data


# ---------------------------------------------------------------------- 估算


def test_narration_length_wins_over_target_duration() -> None:
    """有台词就按字数推 —— 分镜目标值和 TTS 实测能差 30%。"""
    shot = _shot("s1", seconds=3.0, narration="一" * 32)
    # 32 字 / 3.2 字每秒 = 10 s + 0.35 收尾
    assert estimate_shot_seconds(shot) == pytest.approx(32 / CHARS_PER_SECOND + 0.35)


def test_short_narration_is_clamped_to_minimum() -> None:
    """两个字也要至少 2.5 秒，否则观众看不见画面。"""
    assert estimate_shot_seconds(_shot("s1", narration="走")) == MIN_SHOT_SECONDS


def test_falls_back_to_target_then_default() -> None:
    assert estimate_shot_seconds(_shot("s1", seconds=6.0)) == 6.0
    assert estimate_shot_seconds(_shot("s1")) == 3.5


def test_resolution_key_maps_by_megapixels() -> None:
    assert resolution_key(480, 864) == "480p"
    assert resolution_key(768, 1344) == "768p"
    assert resolution_key(1088, 1920) == "1088p"


# ---------------------------------------------------------------------- 分集


def test_episode_split_never_breaks_a_shot() -> None:
    """切集只发生在镜头之间，镜头本身绝不被拆开。"""
    shots = [{"shot_id": f"s{i}", "seconds": 10.0, "scene_id": f"sc{i // 2}"} for i in range(6)]
    episodes = group_episodes(shots, 25.0)
    seen: list[str] = []
    for ep in episodes:
        assert ep["shot_ids"], "空集不该出现"
        seen.extend(ep["shot_ids"])
    assert seen == [f"s{i}" for i in range(6)], "镜头不能重复也不能丢"


def test_short_tail_merges_into_previous_episode() -> None:
    """最后一集只有 5 秒就并回上一集，不留一个 5 秒的尾巴。"""
    shots = [{"shot_id": f"s{i}", "seconds": 10.0, "scene_id": "same"} for i in range(5)]
    episodes = group_episodes(shots, 25.0)
    for ep in episodes:
        assert ep["seconds"] >= 25.0 * 0.4


def test_episode_seconds_are_reported() -> None:
    shots = [{"shot_id": "a", "seconds": 12.5}, {"shot_id": "b", "seconds": 7.5}]
    episodes = group_episodes(shots, 60.0)
    assert len(episodes) == 1
    assert episodes[0]["seconds"] == pytest.approx(20.0)
    assert episodes[0]["minutes"] == pytest.approx(0.33, abs=0.01)


def test_empty_shots_yield_no_episodes() -> None:
    assert group_episodes([], 480.0) == []


def test_ceil_episodes_for_target_minutes() -> None:
    assert ceil_episodes_for_minutes(120, 8) == 15
    assert ceil_episodes_for_minutes(125, 8) == 16
    assert ceil_episodes_for_minutes(0, 8) == 1


# ---------------------------------------------------------------------- 方案


def _story(n: int = 20, seconds: float = 4.0) -> dict:
    return {
        "bible": {"title": "罗网", "logline": "一张黑卡"},
        "shots": [
            {
                "shot_id": f"shot_{i:03d}",
                "order_index": i,
                "scene_id": f"sc{i // 4}",
                "duration_target_seconds": seconds,
                "narration": "一" * 12,
                "image_prompt": "a man in the rain",
                "pacing": "normal",
            }
            for i in range(1, n + 1)
        ],
    }


def test_plan_assigns_every_shot_an_episode() -> None:
    plan = build_plan(
        _story(30), {"episode_minutes": DEFAULT_EPISODE_MINUTES, "width": 1088, "height": 1920}
    )
    assert len(plan["shots"]) == 30
    assert all(1 <= s["episode_no"] <= len(plan["episodes"]) for s in plan["shots"])
    covered = {sid for ep in plan["episodes"] for sid in ep["shot_ids"]}
    assert covered == {s["shot_id"] for s in plan["shots"]}


def test_plan_estimates_scale_with_resolution_and_count() -> None:
    stories = _story(40)
    small = build_plan(stories, {"width": 480, "height": 864})
    large = build_plan(stories, {"width": 1088, "height": 1920})
    assert large["estimate"]["gpu_hours_total"] > small["estimate"]["gpu_hours_total"]
    assert small["estimate"]["video_rate_measured"] is True
    # 768p 是插值，必须如实标注
    mid = build_plan(stories, {"width": 768, "height": 1344})
    assert mid["estimate"]["video_rate_measured"] is False


def test_plan_warns_when_far_under_target_length() -> None:
    plan = build_plan(_story(4), {"episode_minutes": 8})
    codes = {w["code"] for w in plan["warnings"]}
    assert "under_target" in codes


def test_plan_warns_when_disk_is_tight() -> None:
    plan = build_plan(_story(200), {"width": 1088, "height": 1920}, disk_free_gb=1.0)
    assert {w["code"] for w in plan["warnings"]} >= {"disk_tight"}


def test_plan_with_no_shots_is_an_error_not_a_crash() -> None:
    plan = build_plan({"shots": []}, {})
    assert plan["estimate"]["shots"] == 0
    assert any(w["level"] == "error" for w in plan["warnings"])


# ---------------------------------------------------------------------- 写回


def test_apply_plan_writes_editable_fields_back() -> None:
    story = _story(3)
    plan = build_plan(story, {})
    plan["shots"][0]["narration"] = "改过的解说词"
    plan["shots"][0]["seconds"] = 6.0
    plan["shots"][1]["image_prompt"] = "a new prompt"

    out = apply_plan(story, plan)
    by_id = {s["shot_id"]: s for s in out["shots"]}
    assert by_id["shot_001"]["narration"] == "改过的解说词"
    assert by_id["shot_001"]["duration_target_seconds"] == 6.0
    assert by_id["shot_002"]["image_prompt"] == "a new prompt"
    # 没改的字段原样保留
    assert by_id["shot_003"]["narration"] == "一" * 12


def test_apply_plan_deletes_shots_missing_from_plan() -> None:
    """方案里删掉的镜头 = 使用者不要它了。"""
    story = _story(3)
    plan = build_plan(story, {})
    plan["shots"] = [s for s in plan["shots"] if s["shot_id"] != "shot_002"]
    out = apply_plan(story, plan)
    assert [s["shot_id"] for s in out["shots"]] == ["shot_001", "shot_003"]
    # 顺序重排后 order_index 必须连续，否则下游按它排序会错
    assert [s["order_index"] for s in out["shots"]] == [1, 2]


def test_apply_plan_ignores_unknown_fields() -> None:
    """白名单之外的东西不许写进 story.json。"""
    story = _story(1)
    plan = build_plan(story, {})
    plan["shots"][0]["evil_field"] = "should not land"
    out = apply_plan(story, plan)
    assert "evil_field" not in out["shots"][0]


def test_apply_plan_honours_reordering() -> None:
    story = _story(3)
    plan = build_plan(story, {})
    plan["shots"] = [plan["shots"][2], plan["shots"][0], plan["shots"][1]]
    out = apply_plan(story, plan)
    assert [s["shot_id"] for s in out["shots"]] == ["shot_003", "shot_001", "shot_002"]


# ---------------------------------------------------------------------- 分集切分（渲染侧）


def _timeline(items_spec):
    """构造一个最小时间线：只填渲染切片用得到的字段。"""
    from pathlib import Path

    from autodrama.services.timeline import Motion, Timeline, TimelineItem

    items = []
    t = 0.0
    for shot_id, duration in items_spec:
        items.append(
            TimelineItem(
                shot_id=shot_id,
                start_seconds=round(t, 4),
                end_seconds=round(t + duration, 4),
                image_path=Path(f"{shot_id}.png"),
                motion=Motion.NONE,
                audio_paths=[],
            )
        )
        t += duration
    return Timeline(items=items, fps=24, width=1088, height=1920)


def test_slice_timeline_zeroes_time_and_keeps_durations() -> None:
    from autodrama.services.production import _slice_timeline
    from autodrama.services.subtitle import SubtitleCue

    tl = _timeline([("a", 3.0), ("b", 4.0), ("c", 5.0)])
    cues = [
        SubtitleCue(index=1, start=0.0, end=2.0, text="第一句"),
        SubtitleCue(index=2, start=3.2, end=6.0, text="第二句"),
        SubtitleCue(index=3, start=7.5, end=11.0, text="第三句"),
    ]
    # 第 2 集 = 镜头 b + c，起点 3.0
    ep_items = tl.items[1:]
    sub_tl, sub_cues = _slice_timeline(tl, ep_items, cues)

    assert sub_tl.items[0].start_seconds == 0.0
    assert [i.duration for i in sub_tl.items] == [4.0, 5.0]
    assert sub_tl.total_duration == pytest.approx(9.0)

    # 字幕跟着平移：原本 3.2 起的「第二句」在新集里 0.2 起
    assert [c.text for c in sub_cues] == ["第二句", "第三句"]
    assert sub_cues[0].start == pytest.approx(0.2)
    assert sub_cues[1].start == pytest.approx(4.5)
    # 前一句完全在第 1 集里，不该被带过来
    assert "第一句" not in [c.text for c in sub_cues]


def test_slice_timeline_clips_cue_straddling_the_cut() -> None:
    """跨集的一句：尾集里只保留落在本集内的部分，不能起始为负。"""
    from autodrama.services.production import _slice_timeline
    from autodrama.services.subtitle import SubtitleCue

    tl = _timeline([("a", 3.0), ("b", 4.0)])
    cues = [SubtitleCue(index=1, start=2.4, end=3.6, text="跨界句")]
    sub_tl, sub_cues = _slice_timeline(tl, tl.items[1:], cues)

    assert len(sub_cues) == 1
    assert sub_cues[0].start == 0.0
    assert sub_cues[0].end == pytest.approx(0.6)
    assert sub_cues[0].end <= sub_tl.total_duration


def test_group_by_episode_keeps_order_and_partitions_cues() -> None:
    from autodrama.services.production import _group_by_episode
    from autodrama.services.subtitle import SubtitleCue

    tl = _timeline([("a", 3.0), ("b", 4.0), ("c", 5.0)])
    pairs = [
        (SubtitleCue(index=1, start=0.0, end=2.0, text="A"), "a"),
        (SubtitleCue(index=2, start=3.2, end=6.0, text="B"), "b"),
        (SubtitleCue(index=3, start=7.5, end=11.0, text="C"), "c"),
    ]
    grouped = _group_by_episode(tl, pairs, {"a": 1, "b": 1, "c": 2})

    assert [g["no"] for g in grouped] == [1, 2]
    assert [i.shot_id for i in grouped[0]["items"]] == ["a", "b"]
    assert [c.text for c in grouped[0]["cues"]] == ["A", "B"]
    assert [c.text for c in grouped[1]["cues"]] == ["C"]


def test_group_by_episode_defaults_missing_episode_to_one() -> None:
    """没有 plan 的老项目：全部落到第 1 集，行为与分集功能上线前一致。"""
    from autodrama.services.production import _group_by_episode

    tl = _timeline([("a", 3.0), ("b", 4.0)])
    grouped = _group_by_episode(tl, [], {})
    assert len(grouped) == 1
    assert grouped[0]["no"] == 1


def test_coverage_truncation_is_reported_as_error() -> None:
    """分析阶段对原文有 14000 字硬截断。长篇必须先看到这条，否则会误以为拍全了。"""
    plan = build_plan(
        _story(10),
        {},
        coverage={"source_chars": 200000, "analyzed_chars": 14000, "ratio": 0.07, "truncated": True},
    )
    item = [w for w in plan["warnings"] if w["code"] == "coverage_low"]
    assert item and item[0]["level"] == "error"
    assert "7.0%" in item[0]["message"]


def test_full_coverage_produces_no_coverage_warning() -> None:
    plan = build_plan(
        _story(10),
        {},
        coverage={"source_chars": 9000, "analyzed_chars": 9000, "ratio": 1.0, "truncated": False},
    )
    assert not [w for w in plan["warnings"] if w["code"] == "coverage_low"]


def test_coverage_truncation_is_reported_as_error() -> None:
    """分析阶段对原文有 14000 字硬截断。长篇必须先看到这条，否则会误以为拍全了。"""
    plan = build_plan(
        _story(10),
        {},
        coverage={"source_chars": 200000, "analyzed_chars": 14000, "ratio": 0.07, "truncated": True},
    )
    item = [w for w in plan["warnings"] if w["code"] == "coverage_low"]
    assert item and item[0]["level"] == "error"
    assert "7.0%" in item[0]["message"]


def test_full_coverage_produces_no_coverage_warning() -> None:
    plan = build_plan(
        _story(10),
        {},
        coverage={"source_chars": 9000, "analyzed_chars": 9000, "ratio": 1.0, "truncated": False},
    )
    assert not [w for w in plan["warnings"] if w["code"] == "coverage_low"]
