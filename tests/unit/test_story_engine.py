"""故事引擎单测（规范 §16.1：故事结构 JSON 校验 / 镜头结构校验）。

改编层的测试重点不是「能不能改」，而是：
  1. 相似度算法是否真的能区分「照搬」与「重构」
  2. 风险等级是否会因策略缺陷而上调
  3. 是否明确暴露自己的能力边界
"""

from __future__ import annotations

import pytest

from autodrama.services.story_engine.adaptation import (
    AdaptationIntensity,
    AdaptationPolicy,
    RiskLevel,
    beat_sequence_similarity,
    build_rewrite_prompt,
    char_ngrams,
    check_originality,
    longest_common_substring_ratio,
    name_overlap,
    ngram_overlap_ratio,
    normalize,
)
from autodrama.services.story_engine.models import (
    Chapter,
    Character,
    Location,
    Scene,
    StoryBible,
    StructureInvalid,
    assert_valid_story,
    validate_story,
)
from autodrama.services.story_engine.planner import (
    VisualStrategy,
    assign_strategies,
    estimate_relative_cost,
    make_shot_id,
    plan_shots,
)

SRC = (
    "夜色像墨汁一样泼下来，林晚站在天台的边缘，雨水顺着她的下巴往下淌。"
    "她听见身后传来脚步声，很轻，却一步一步踩在她心上。"
    "「别过来。」她说，声音抖得不成样子。"
)


# --------------------------------------------------------------------- 相似度算法


def test_normalize_strips_punctuation_and_case():
    assert normalize("Hello， World！") == "helloworld"


def test_identical_text_has_max_overlap():
    assert ngram_overlap_ratio(SRC, SRC) == pytest.approx(1.0)
    assert longest_common_substring_ratio(SRC, SRC) == pytest.approx(1.0)


def test_rewritten_text_has_low_overlap():
    """真正重构过的文本，重合率必须显著下降。"""
    rewritten = (
        "黄昏把整座城市泡在锈色的光里。沈砚独自沿着排水渠走着，"
        "靴底碾过碎玻璃发出细响。他忽然停住，因为渠对面多了一道人影。"
        "「谁在那儿？」他压低嗓音问。"
    )
    assert ngram_overlap_ratio(SRC, rewritten, 8) < 0.05
    assert longest_common_substring_ratio(SRC, rewritten) < 0.10


def test_synonym_swap_does_not_escape_detection():
    """★ 关键：只换几个词改不掉相似度 —— 这正是「轻度改编」的风险所在。"""
    light_edit = SRC.replace("夜色像墨汁一样泼下来", "夜色如浓墨般倾泻下来").replace(
        "她说", "她讲"
    )
    ratio = ngram_overlap_ratio(SRC, light_edit, 8)
    assert ratio > 0.50, "同义词替换后仍应保持高重合，检测器必须能识别这种伪原创"


def test_char_ngrams_empty_for_short_text():
    assert char_ngrams("短", 8) == {}


def test_name_overlap():
    assert name_overlap(["林晚", "沈砚"], ["林晚", "周迟"]) == pytest.approx(0.5)
    assert name_overlap([], ["A"]) == 0.0
    assert name_overlap(["A"], ["A", "B"]) == pytest.approx(1.0)


def test_beat_similarity_requires_order():
    a = ["主角抵达旧城", "遇到神秘人", "爆发冲突", "逃离"]
    same_order = list(a)
    shuffled = ["爆发冲突", "主角抵达旧城", "逃离", "遇到神秘人"]
    assert beat_sequence_similarity(a, same_order) > beat_sequence_similarity(a, shuffled)


# --------------------------------------------------------------------- 风险报告


def test_verbatim_copy_is_high_risk():
    rep = check_originality(
        source_text=SRC,
        adapted_text=SRC,
        source_characters=["林晚"],
        adapted_characters=["林晚"],
        source_beats=["抵达天台", "听见脚步"],
        adapted_beats=["抵达天台", "听见脚步"],
    )
    assert rep.risk is RiskLevel.HIGH
    assert len(rep.exceeded) >= 2


def test_structural_rewrite_is_low_risk():
    rewritten = (
        "黄昏把整座城市泡在锈色的光里。沈砚独自沿着排水渠走着，"
        "靴底碾过碎玻璃发出细响。他忽然停住，因为渠对面多了一道人影。"
        "「谁在那儿？」他压低嗓音问。"
    )
    rep = check_originality(
        source_text=SRC,
        adapted_text=rewritten,
        source_characters=["林晚"],
        adapted_characters=["沈砚"],
        source_beats=["主角抵达天台", "听见身后脚步", "开口制止对方"],
        adapted_beats=["主角沿排水渠行走", "发现对岸人影", "主动出声质问"],
    )
    assert rep.risk is RiskLevel.LOW
    assert rep.exceeded == []


def test_light_intensity_policy_escalates_risk():
    """★ 即使算法指标合格，策略本身有缺陷也必须把风险往上顶。"""
    policy = AdaptationPolicy(
        intensity=AdaptationIntensity.LIGHT,
        restructure_characters=False,
        restructure_plot=False,
    )
    rep = check_originality(
        source_text=SRC,
        adapted_text="完全无关的另一段文字，讲的是海边灯塔与三只海鸥。",
        policy=policy,
    )
    assert rep.risk is not RiskLevel.LOW
    assert rep.policy_warnings
    assert any("LIGHT" in w for w in rep.policy_warnings)


def test_policy_warnings_cover_all_weak_dimensions():
    policy = AdaptationPolicy(
        restructure_characters=False,
        restructure_plot=False,
        rewrite_dialogue=False,
    )
    w = policy.warnings()
    assert len(w) >= 3
    assert any("人物" in x for x in w)
    assert any("情节" in x for x in w)
    assert any("台词" in x for x in w)


def test_report_declares_its_own_limitations():
    """★ 不允许给出虚假的确定性。"""
    rep = check_originality(source_text=SRC, adapted_text="另一段文字")
    assert rep.limitations
    assert any("不构成法律意见" in x for x in rep.limitations)
    assert any("人工复核" in x for x in rep.limitations)


def test_report_is_serialisable():
    rep = check_originality(
        source_text=SRC,
        adapted_text="无关文本",
        source_characters=["林晚"],
        adapted_characters=["沈砚"],
    )
    d = rep.to_dict()
    assert d["risk"] in {r.value for r in RiskLevel}
    assert isinstance(d["signals"], list)


def test_rewrite_prompt_states_the_hard_rules():
    msgs = build_rewrite_prompt(SRC, AdaptationPolicy())
    assert msgs[0]["role"] == "system"
    body = msgs[0]["content"]
    for kw in ("重命名", "情节节点", "台词", "禁止同义词替换"):
        assert kw in body, f"系统提示必须明确禁止/要求: {kw}"


def test_rewrite_prompt_truncates_long_source():
    msgs = build_rewrite_prompt("字" * 1000, max_chars=100)
    assert "字" * 100 in msgs[1]["content"]
    assert "字" * 200 not in msgs[1]["content"]


def test_rewrite_prompt_includes_motifs():
    msgs = build_rewrite_prompt(SRC, AdaptationPolicy(keep_motifs=("复仇", "重生")))
    assert "复仇、重生" in msgs[1]["content"]


# --------------------------------------------------------------------- 结构校验


def _bible() -> StoryBible:
    return StoryBible(
        title="雨夜归人",
        logline="一个女孩在旧城区寻找失踪的哥哥",
        characters=[
            Character(
                character_id="char_main",
                name="沈砚",
                appearance={"hair": "黑色及肩", "coat": "深灰风衣"},
                locked_traits=["左眉疤痕", "深灰风衣"],
                voice_id="ref_shenyan.wav",
            )
        ],
        locations=[
            Location(location_id="loc_roof", name="旧城区天台", lighting="雨夜霓虹", palette="冷蓝"),
        ],
        source_note="改编自网络文本，来源链接待补",
    )


def test_valid_story_passes():
    bible = _bible()
    chapters = [
        Chapter(
            chapter_id="chapter_01",
            order_index=1,
            title="第一章 雨夜",
            scenes=[
                Scene(
                    scene_id="scene_01",
                    order_index=1,
                    location_id="loc_roof",
                    beats=["沈砚抵达天台", "听见身后脚步"],
                    character_ids=["char_main"],
                )
            ],
        )
    ]
    assert [i for i in validate_story(chapters, bible) if i.severity == "error"] == []
    assert_valid_story(chapters, bible)


def test_unknown_references_are_caught():
    bible = _bible()
    chapters = [
        Chapter(
            chapter_id="chapter_01",
            order_index=1,
            title="一",
            scenes=[
                Scene(
                    scene_id="scene_01",
                    order_index=1,
                    location_id="loc_ghost",
                    beats=["x"],
                    character_ids=["char_nobody"],
                )
            ],
        )
    ]
    issues = validate_story(chapters, bible)
    msgs = [i.message for i in issues]
    assert any("未知地点" in m for m in msgs)
    assert any("未知角色" in m for m in msgs)


def test_character_without_locked_traits_is_flagged():
    c = Character(character_id="c1", name="A", appearance={"hair": "黑"})
    issues = c.validate()
    assert any("locked_traits" in i.path for i in issues)


def test_scene_without_beats_cannot_be_planned():
    s = Scene(scene_id="s1", order_index=1, location_id="l1", character_ids=["c1"])
    issues = s.validate("scene")
    assert any("beats" in i.path for i in issues)


def test_assert_valid_story_raises_with_issue_list():
    bible = _bible()
    with pytest.raises(StructureInvalid) as exc:
        assert_valid_story([], bible)
    assert exc.value.issues


# --------------------------------------------------------------------- 镜头规划


def test_make_shot_id_is_readable_and_stable():
    assert make_shot_id(1, 2, 1) == "shot_ch01_sc02_0001"
    assert make_shot_id(1, 2, 1) == make_shot_id(1, 2, 1)


def test_plan_shots_produces_prompts_referencing_bible():
    bible = _bible()
    scene = Scene(
        scene_id="scene_01",
        order_index=1,
        location_id="loc_roof",
        beats=["沈砚抵达天台", "她忽然转身"],
        character_ids=["char_main"],
    )
    shots = plan_shots(scene, bible, chapter_index=1, scene_index=1)

    assert len(shots) >= 2
    assert all(s.shot_id.startswith("shot_ch01_sc01_") for s in shots)
    # ★ 提示词必须引用统一设定，而不是自由发挥
    assert all("沈砚" in s.image_prompt for s in shots)
    assert all("冷蓝" in s.image_prompt for s in shots)


def test_plan_shots_is_deterministic():
    bible = _bible()
    scene = Scene(
        scene_id="scene_01", order_index=1, location_id="loc_roof",
        beats=["A", "B"], character_ids=["char_main"],
    )
    a = plan_shots(scene, bible)
    b = plan_shots(scene, bible)
    assert [s.shot_id for s in a] == [s.shot_id for s in b]
    assert [s.narrative_importance for s in a] == [s.narrative_importance for s in b]


def test_plan_shots_handles_empty_beats():
    bible = _bible()
    scene = Scene(scene_id="s", order_index=1, location_id="loc_roof", character_ids=["char_main"])
    assert plan_shots(scene, bible) == []


# --------------------------------------------------------------------- 策略分配


def _shots(n: int, duration: float = 4.0):
    bible = _bible()
    scene = Scene(
        scene_id="scene_01",
        order_index=1,
        location_id="loc_roof",
        beats=[f"她突然转身，第 {i} 次" for i in range(n)],
        character_ids=["char_main"],
    )
    return plan_shots(scene, bible)


def test_coverage_lands_inside_target_band():
    """★ 这是 boss 的 15–25% 业务约束的算法实现。"""
    shots = _shots(40, duration=4.0)
    plan = assign_strategies(shots, target_coverage=0.20, tolerance=0.05)

    assert 0.15 <= plan.achieved_coverage <= 0.25, (
        f"覆盖率 {plan.achieved_coverage:.1%} 越界"
    )
    assert plan.l3_shot_ids


def test_higher_importance_shots_get_l3_first():
    shots = _shots(40)
    plan = assign_strategies(shots, target_coverage=0.10, tolerance=0.02)

    l3 = {s.shot_id for s in shots if s.strategy is VisualStrategy.L3_GENERATED}
    others = [s for s in shots if s.shot_id not in l3]
    assert l3
    min_l3 = min(s.narrative_importance for s in shots if s.shot_id in l3)
    max_other = max((s.narrative_importance for s in others), default=0.0)
    assert min_l3 >= max_other - 1e-9, "低价值镜头不应挤掉高价值镜头"


def test_dialogue_shots_prefer_lipsync():
    shots = _shots(10)
    shots[3].has_dialogue = True
    shots[3].narrative_importance = 0.99  # 即使价值最高
    plan = assign_strategies(shots, target_coverage=0.20)

    assert shots[3].strategy is VisualStrategy.L1_LIPSYNC
    assert shots[3].shot_id not in plan.l3_shot_ids


def test_low_importance_shots_never_get_l3():
    shots = _shots(30)
    for s in shots:
        s.narrative_importance = 0.1
    plan = assign_strategies(shots, target_coverage=0.20, min_importance_for_l3=0.55)
    assert plan.l3_shot_ids == []
    assert plan.achieved_coverage == 0.0
    assert any("低于下界" in n for n in plan.notes)


def test_achieved_coverage_counts_only_l3():
    shots = _shots(20)
    plan = assign_strategies(shots, target_coverage=0.20)
    total = sum(s.duration_target_seconds for s in shots)
    l3_seconds = sum(
        s.duration_target_seconds for s in shots if s.strategy is VisualStrategy.L3_GENERATED
    )
    assert plan.achieved_coverage == pytest.approx(l3_seconds / total, abs=1e-6)


def test_empty_shot_list_is_handled():
    plan = assign_strategies([], target_coverage=0.20)
    assert plan.achieved_coverage == 0.0
    assert plan.shots == []


def test_zero_duration_shots_are_handled():
    shots = _shots(5)
    for s in shots:
        s.duration_target_seconds = 0.0
    plan = assign_strategies(shots, target_coverage=0.20)
    assert plan.achieved_coverage == 0.0
    assert any("0" in n for n in plan.notes)


def test_duration_override_is_applied():
    shots = _shots(10)
    override = {s.shot_id: 9.0 for s in shots}
    assign_strategies(shots, target_coverage=0.20, duration_override=override)
    assert all(s.duration_target_seconds == 9.0 for s in shots)


def test_relative_cost_weights_l3_highest():
    shots = _shots(20)
    assign_strategies(shots, target_coverage=0.25)
    cost = estimate_relative_cost(shots)
    assert cost["total_weight"] > 0
    assert cost.get(VisualStrategy.L3_GENERATED.value, 0.0) > 0
    assert cost.get(VisualStrategy.L0_STATIC.value, 0.0) == 0.0


def test_coverage_plan_serialisation():
    plan = assign_strategies(_shots(20), target_coverage=0.20)
    d = plan.to_dict()
    assert set(d) >= {"shots", "target_coverage", "achieved_coverage", "l3_count"}
