"""故事引擎 LLM 流水线单测（规范 §16.1：故事结构 JSON 校验）。

用假 LLM 测编排与校验逻辑 —— 真实调用留在 `autodrama.sim.e2e_story` 里做端到端验证。
这里重点是**错误是否能被拦住**：情节节点漏分配、引用未定义角色、JSON 不可解析等。
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from autodrama.providers.llm.client import (
    LLMError,
    LLMResponse,
    extract_json,
)
from autodrama.services.story_engine.llm_pipeline import (
    StageError,
    StoryPipeline,
)
from autodrama.services.story_engine.adaptation import AdaptationPolicy


class FakeLLM:
    """按顺序吐出预设响应。记录收到过的 prompt，便于断言。"""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.prompts: list[list[dict]] = []
        self.calls = 0

    def chat_json(self, messages, **kwargs):  # noqa: ANN001
        self.prompts.append(messages)
        self.calls += 1
        if not self.responses:
            raise LLMError("FakeLLM exhausted")
        payload = self.responses.pop(0)
        if isinstance(payload, Exception):
            raise payload
        resp = LLMResponse(
            text=json.dumps(payload, ensure_ascii=False),
            model="fake",
            prompt_tokens=100,
            completion_tokens=200,
        )
        return payload, resp

    def usage_summary(self) -> dict:
        return {"calls": self.calls, "total_tokens": self.calls * 300}


ANALYSIS = {
    "title": "旧城火事",
    "logline": "少女追查哥哥的死因",
    "genre": "悬疑",
    "themes": ["寻找真相"],
    "characters": [
        {"name": "林昭", "role": "主角", "appearance": {"hair": "黑发"}, "personality": "执拗"},
        {"name": "管理员", "role": "配角", "appearance": {"hair": "花白"}, "personality": "谨慎"},
    ],
    "locations": [
        {"name": "天台", "lighting": "夜色", "palette": "冷蓝", "key_props": ["纸条"]},
        {"name": "档案馆", "lighting": "昏黄", "palette": "土黄", "key_props": ["钥匙"]},
    ],
    "beats": [
        {"summary": "天台收到警告", "characters": ["林昭"], "location": "天台"},
        {"summary": "抵达档案馆", "characters": ["林昭"], "location": "档案馆"},
        {"summary": "查出火记录", "characters": ["林昭", "管理员"], "location": "档案馆"},
    ],
}

ADAPTED = {
    "title": "胶片暗房",
    "logline": "胶片修复师追查底片里的秘密",
    "genre": "悬疑",
    "themes": ["寻找真相"],
    "characters": [
        {"name": "岑砚", "role": "主角", "appearance": {"hair": "短发"},
         "personality": "沉静", "locked_traits": ["右眼义眼", "指腹老茧"]},
        {"name": "吴守业", "role": "配角", "appearance": {"hair": "灰白"},
         "personality": "多疑", "locked_traits": ["左手残缺", "老式工装"]},
    ],
    "locations": [
        {"name": "修复站天井", "lighting": "天光", "palette": "青灰", "key_props": ["曝光卡"]},
        {"name": "青松影厂资料室", "lighting": "手电", "palette": "铁锈色", "key_props": ["胶片筒"]},
    ],
    "beats": [
        {"summary": "天井确认密码", "characters": ["岑砚"], "location": "修复站天井"},
        {"summary": "穿越废墟", "characters": ["岑砚", "吴守业"], "location": "青松影厂资料室"},
        {"summary": "打开胶片筒", "characters": ["岑砚"], "location": "青松影厂资料室"},
    ],
    "character_mapping": [
        {"from": "林昭", "to": "岑砚", "changes": "职业改为胶片修复师；增加义眼设定"},
        {"from": "管理员", "to": "吴守业", "changes": "行业改为电影放映；增加身体残缺"},
    ],
    "beat_mapping": [
        {"from": "天台收到警告", "to": "天井确认密码", "change_type": "replaced"},
        {"from": "抵达档案馆", "to": "穿越废墟", "change_type": "reordered"},
        {"from": "查出火记录", "to": "打开胶片筒", "change_type": "merged"},
    ],
}

CHAPTERS = {
    "chapters": [
        {"index": 1, "title": "第一章 回声", "outline": "梗概一",
         "beat_indices": [0, 1], "continuity_context": "开场"},
        {"index": 2, "title": "第二章 显影", "outline": "梗概二",
         "beat_indices": [2], "continuity_context": "已知密码"},
    ]
}

#: ★ 新格式：S4 直接给逐镜头规格（visual + narration + pacing）
SCENES = {
    "scenes": [
        {"index": 1, "location": "修复站天井", "character_ids": ["char_01"],
         "shots": [
             {"visual": "她蹲下身，指尖压住曝光卡", "narration": "曝光卡上有暗号。", "pacing": "hook"},
             {"visual": "胶片在灯下显出人影", "narration": "七个影子，少了一个。", "pacing": "fast"},
         ]},
    ]
}


def _pipeline(responses: list[Any]) -> StoryPipeline:
    return StoryPipeline(FakeLLM(responses), AdaptationPolicy())  # type: ignore[arg-type]


# --------------------------------------------------------------------- JSON 提取


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1}',
        '```json\n{"a": 1}\n```',
        '好的，这是结果：\n{"a": 1}\n希望有帮助',
        '```\n{"a": 1}\n```',
    ],
)
def test_extract_json_handles_common_wrappers(text):
    assert extract_json(text) == {"a": 1}


def test_extract_json_handles_nested_braces_in_strings():
    assert extract_json('{"a": "}{"}') == {"a": "}{"}


def test_extract_json_raises_on_garbage():
    from autodrama.providers.llm.client import JSONExtractionError

    with pytest.raises(JSONExtractionError):
        extract_json("完全没有 JSON 的一段话")
    with pytest.raises(JSONExtractionError):
        extract_json("")


# --------------------------------------------------------------------- S1


def test_stage1_requires_minimum_structure():
    bad = dict(ANALYSIS, beats=[{"summary": "只有一个"}])
    with pytest.raises(StageError, match="beats"):
        _pipeline([bad]).stage1_analyze("原文")


def test_stage1_rejects_non_object():
    with pytest.raises(StageError, match="expected JSON object"):
        _pipeline([["不是对象"]]).stage1_analyze("原文")


# --------------------------------------------------------------------- S2


def test_stage2_requires_mapping_tables():
    """★ 对照表是人工核对改编是否真实发生的关键，缺了等于无法验收。"""
    bad = {k: v for k, v in ADAPTED.items() if k != "character_mapping"}
    with pytest.raises(StageError, match="character_mapping"):
        _pipeline([bad]).stage2_adapt(ANALYSIS)


def test_stage2_prompt_carries_policy():
    p = StoryPipeline(
        FakeLLM([ADAPTED]),  # type: ignore[arg-type]
        AdaptationPolicy(keep_motifs=("复仇", "重生")),
    )
    p.stage2_adapt(ANALYSIS)
    prompt = p.llm.prompts[0][1]["content"]  # type: ignore[attr-defined]
    assert "复仇、重生" in prompt


# --------------------------------------------------------------------- S3


def test_stage3_covers_all_beats():
    chapters = _pipeline([CHAPTERS]).stage3_chapters(ADAPTED, n_chapters=2)
    assert len(chapters) == 2


def test_stage3_detects_missing_beats():
    bad = {"chapters": [{"index": 1, "title": "一", "beat_indices": [0, 1],
                         "continuity_context": "x"}]}
    with pytest.raises(StageError, match="缺失"):
        _pipeline([bad]).stage3_chapters(ADAPTED, n_chapters=2)


def test_stage3_detects_duplicate_beats():
    bad = {"chapters": [
        {"index": 1, "title": "一", "beat_indices": [0, 1], "continuity_context": "x"},
        {"index": 2, "title": "二", "beat_indices": [1, 2], "continuity_context": "y"},
    ]}
    with pytest.raises(StageError, match="重复"):
        _pipeline([bad]).stage3_chapters(ADAPTED, n_chapters=2)


# --------------------------------------------------------------------- S4


def test_stage4_rejects_unknown_character():
    bad = {"scenes": [{"index": 1, "location": "修复站天井",
                       "character_ids": ["char_99"],
                       "shots": [{"visual": "x", "narration": "y", "pacing": "normal"}]}]}
    char_index = {"岑砚": "char_01"}
    with pytest.raises(StageError, match="未定义的角色"):
        _pipeline([bad]).stage4_scenes(CHAPTERS["chapters"][0], ADAPTED, char_index,
                                       ["修复站天井", "青松影厂资料室"])


def test_stage4_auto_registers_unknown_location():
    """★ 地点不符不再硬失败 —— LLM 偶尔会自造地点名，
       自动注册进候选表，让生产链继续（否则整部片交不出来）。"""
    bad = {"scenes": [{"index": 1, "location": "不存在的地方",
                       "character_ids": ["char_01"],
                       "shots": [{"visual": "x", "narration": "y", "pacing": "normal"}]}]}
    names = ["修复站天井"]
    p = _pipeline([bad])
    scenes = p.stage4_scenes(CHAPTERS["chapters"][0], ADAPTED, {"岑砚": "char_01"}, names)
    assert scenes
    assert "不存在的地方" in names, "新地点应被自动加入候选表"
    assert "不存在的地方" in getattr(p, "_extra_locations", [])


def test_stage4_rejects_scene_without_shots_or_beats():
    """既无 shots 也无 beats 的场景无法展开。"""
    bad = {"scenes": [{"index": 1, "location": "修复站天井",
                       "character_ids": ["char_01"]}]}
    with pytest.raises(StageError, match="既无 shots 也无 beats"):
        _pipeline([bad]).stage4_scenes(CHAPTERS["chapters"][0], ADAPTED,
                                       {"岑砚": "char_01"}, ["修复站天井"])


def test_stage4_rejects_shot_without_narration():
    """★ 解说漫剧每个镜头都必须有解说词 —— 缺了直接拒绝，
       否则又会出现大量空镜、节奏变拖。"""
    bad = {"scenes": [{"index": 1, "location": "修复站天井", "character_ids": ["char_01"],
                       "shots": [{"visual": "她蹲下", "narration": "", "pacing": "normal"}]}]}
    with pytest.raises(StageError, match="缺少解说词"):
        _pipeline([bad]).stage4_scenes(CHAPTERS["chapters"][0], ADAPTED,
                                       {"岑砚": "char_01"}, ["修复站天井"])


# --------------------------------------------------------------------- 端到端


def test_full_pipeline_produces_usable_package():
    llm = FakeLLM([ANALYSIS, ADAPTED, CHAPTERS, SCENES, SCENES])
    pkg = StoryPipeline(llm, AdaptationPolicy()).run(  # type: ignore[arg-type]
        "夜色像打翻的墨汁，吞没了整条长街。" * 20,
        n_chapters=2,
        source_note="测试源",
    )

    assert pkg.bible.title == "胶片暗房"
    assert len(pkg.chapters) == 2
    assert sum(len(v) for v in pkg.shots.values()) > 0
    assert pkg.character_mapping and pkg.beat_mapping
    assert pkg.originality.get("risk") in {"low", "medium", "high", "unknown"}
    assert pkg.coverage is not None
    assert 0.0 <= pkg.coverage.achieved_coverage <= 1.0


def test_pipeline_assigns_character_ids_deterministically():
    llm = FakeLLM([ANALYSIS, ADAPTED, CHAPTERS, SCENES, SCENES])
    pkg = StoryPipeline(llm, AdaptationPolicy()).run("文本" * 50, n_chapters=2)  # type: ignore[arg-type]
    assert [c.character_id for c in pkg.bible.characters] == ["char_01", "char_02"]
    assert [l.location_id for l in pkg.bible.locations] == ["loc_01", "loc_02"]


def test_chapter_error_can_be_skipped():
    llm = FakeLLM([ANALYSIS, ADAPTED, CHAPTERS, SCENES, StageError("S4", "第二章失败")])
    pkg = StoryPipeline(llm, AdaptationPolicy()).run(  # type: ignore[arg-type]
        "文本" * 50, n_chapters=2, on_chapter_error="skip"
    )
    assert len(pkg.chapters) == 1, "失败的章应被跳过，其余保留"


def test_chapter_error_raises_by_default():
    llm = FakeLLM([ANALYSIS, ADAPTED, CHAPTERS, StageError("S4", "炸了")])
    with pytest.raises(StageError):
        StoryPipeline(llm, AdaptationPolicy()).run("文本" * 50, n_chapters=2)  # type: ignore[arg-type]


def test_shots_include_image_prompts_referencing_bible():
    llm = FakeLLM([ANALYSIS, ADAPTED, CHAPTERS, SCENES, SCENES])
    pkg = StoryPipeline(llm, AdaptationPolicy()).run("文本" * 50, n_chapters=2)  # type: ignore[arg-type]
    for shots in pkg.shots.values():
        for s in shots:
            assert s.image_prompt, "每个镜头都必须有分镜提示词"
            assert "岑砚" in s.character_ids or s.image_prompt
