"""镜头景别 / 机位 / 道具筛选的单元测试。

背景（2026-10-18 实测）：收紧解说词后节奏到位了，但四帧跨场景预览显示
**景别与机位高度雷同** —— 全是半身正面同姿势，只有背景在变。

根因三条，都在提示词侧：
  1. `image_prompt` 里没有任何景别/机位词
  2. 每镜都无条件追加同一串「画面包含：道具A、道具B、道具C」→ 锁死在同一个中景
  3. i2i 从同一基准图出发，模型天然倾向保持原构图

这个模块锁住三条修法的行为，防止回归。
"""

from __future__ import annotations

from autodrama.services.image_batch import _i2i_prompt
from autodrama.services.story_engine.models import (
    Character,
    Location,
    Scene,
    StoryBible,
)
from autodrama.services.story_engine.planner import (
    _CAMERA_TEXT,
    _SHOT_SIZE_TEXT,
    _build_image_prompt,
    _relevant_props,
    plan_shots,
)


def _bible(props: list[str] | None = None) -> StoryBible:
    return StoryBible(
        title="t",
        characters=[
            Character(
                character_id="c1", name="苏砚",
                appearance={"hair": "黑色短发"}, locked_traits=["机械义眼"],
            )
        ],
        locations=[
            Location(
                location_id="l1", name="暗房", lighting="幽绿微光",
                palette="墨绿", key_props=props or [],
            )
        ],
    )


def _scene(specs: list[dict], character_ids: list[str] | None = None) -> Scene:
    return Scene(
        scene_id="scene_01_01", order_index=1, location_id="l1",
        beats=[s["visual"] for s in specs],
        shot_specs=specs,
        character_ids=character_ids if character_ids is not None else ["c1"],
    )


def _specs(n: int) -> list[dict]:
    return [
        {"visual": f"动作{i}", "narration": f"台词{i}", "pacing": "normal"}
        for i in range(1, n + 1)
    ]


# --------------------------------------------------------- 1. 景别轮转


def test_llm_shot_size_is_used_when_valid():
    shots = plan_shots(_scene([
        {"visual": "她按下按钮", "narration": "胶片进槽。", "pacing": "hook",
         "shot_size": "大特写", "camera": "俯视"},
    ]), _bible())
    assert shots[0].shot_size == "大特写"
    assert shots[0].camera == "俯视"
    assert "大特写" in shots[0].image_prompt


def test_adjacent_shots_never_repeat_shot_size():
    """★ 核心需求：相邻两镜不得同景别（这正是构图僵化的来源）。"""
    shots = plan_shots(_scene(_specs(8)), _bible())
    sizes = [s.shot_size for s in shots]
    assert all(sizes[i] != sizes[i + 1] for i in range(len(sizes) - 1)), sizes


def test_duplicate_shot_size_from_llm_gets_replaced():
    """LLM 偷懒全部写同一个景别时，必须被轮转兜底改掉。"""
    specs = [
        {"visual": f"动作{i}", "narration": f"台词{i}", "pacing": "normal",
         "shot_size": "中景"}
        for i in range(1, 6)
    ]
    shots = plan_shots(_scene(specs), _bible())
    sizes = [s.shot_size for s in shots]
    assert sizes[0] == "中景", "首镜用 LLM 给的值"
    assert len(set(sizes)) >= 2, f"全片景别没有变化: {sizes}"
    assert all(sizes[i] != sizes[i + 1] for i in range(len(sizes) - 1))


def test_shot_size_always_in_known_vocabulary():
    shots = plan_shots(_scene(_specs(10)), _bible())
    assert all(s.shot_size in _SHOT_SIZE_TEXT for s in shots)
    assert all(s.camera in _CAMERA_TEXT for s in shots)


def test_adjacent_shots_never_repeat_camera():
    shots = plan_shots(_scene(_specs(8)), _bible())
    cams = [s.camera for s in shots]
    assert all(cams[i] != cams[i + 1] for i in range(len(cams) - 1)), cams


def test_fast_hook_prefer_close_ups():
    """hook/fast 是冲击镜头，偏好近景与特写（而不是远景）。"""
    specs = [
        {"visual": "a", "narration": "x", "pacing": "hook"},
        {"visual": "b", "narration": "y", "pacing": "fast"},
    ]
    shots = plan_shots(_scene(specs), _bible())
    assert shots[0].shot_size in ("特写", "近景", "大特写")
    assert shots[1].shot_size in ("近景", "特写", "中景")


# --------------------------------------------------------- 2. 提示词内容


def test_prompt_contains_framing_language():
    shots = plan_shots(_scene(_specs(3)), _bible())
    for s in shots:
        assert any(t in s.image_prompt for t in _SHOT_SIZE_TEXT.values()), s.image_prompt
        assert any(t in s.image_prompt for t in _CAMERA_TEXT.values()), s.image_prompt


# --------------------------------------------------------- 3. 道具筛选


def test_props_only_appear_when_mentioned_in_beat():
    props = ["编号F-1987-04-11的胶片盒", "倒计时沙漏", "通风管刻痕"]
    beat = "她盯着显影槽里浮出的影子"           # 一个道具都没提到
    assert _relevant_props(beat, props) == []

    hit = _relevant_props("她按下沙漏的磁吸开关", props)
    assert hit == ["倒计时沙漏"]


def test_props_matched_by_alnum_code():
    props = ["编号F-1987-04-11的胶片盒"]
    assert _relevant_props("她翻开 F-1987-04-11", props) == props


def test_prompt_omits_prop_list_when_irrelevant():
    """★ 关键回归：道具清单不再每镜无脑堆叠。

    旧实现让每镜提示词完全雷同，模型把同样的道具摆在同样的位置。
    """
    b = _bible(["编号F-1987-04-11的胶片盒", "倒计时沙漏"])
    prompt = _build_image_prompt(
        "她推开门", "苏砚", "暗房", b.location("l1"), shot_size="中景", camera="平视",
    )
    assert "本镜道具" not in prompt


def test_prompt_includes_prop_when_mentioned():
    b = _bible(["编号F-1987-04-11的胶片盒", "倒计时沙漏"])
    prompt = _build_image_prompt(
        "她倒转沙漏", "苏砚", "暗房", b.location("l1"), shot_size="特写", camera="俯视",
    )
    assert "本镜道具：倒计时沙漏" in prompt


# --------------------------------------------------------- 4. i2i 换构图


def test_i2i_prompt_demands_new_framing():
    """★ i2i 必须显式要求换构图，否则模型照抄参考图机位。"""
    out = _i2i_prompt("中景，人物半身入画。画面内容：她按下按钮")
    assert "不要沿用参考图的构图" in out
    assert "保持角色的脸型" in out
    assert out.startswith("中景"), "原始提示词必须保留在最前面"


# --------------------------------------------------------- 5. 姿态推断


def test_infer_pose_from_action_verbs():
    """姿态从动作动词推断 —— 映射是确定性的，不必烧 token 让 LLM 判断。"""
    from autodrama.services.story_engine.planner import _infer_pose

    assert _infer_pose("她蹲在铁皮箱前整理胶片", "中景") == "蹲姿"
    assert _infer_pose("她按下启动钮", "中景") == "伸手"
    assert _infer_pose("他回头看向门口", "近景") == "回头"
    assert _infer_pose("她背对镜头走远", "全景") == "背对"
    assert _infer_pose("两人分立暗房两端", "中景") == "站姿"


def test_infer_pose_falls_back_to_size_default():
    from autodrama.services.story_engine.planner import _infer_pose

    # 无匹配动词 → 按景别取默认姿态
    assert _infer_pose("画面很安静", "近景") == "正面"
    assert _infer_pose("画面很安静", "全景") == "站姿"


def test_infer_pose_rule_order_prefers_specific():
    """顺序敏感：'背对镜头走远' 同时含'走'，但应判为背对。"""
    from autodrama.services.story_engine.planner import _infer_pose

    assert _infer_pose("她背对镜头走远", "全景") == "背对"


def test_shot_plan_carries_pose():
    shots = plan_shots(_scene([
        {"visual": "她蹲下身捡起胶片", "narration": "捡起来了。", "pacing": "fast"},
    ]), _bible())
    assert shots[0].pose == "蹲姿"


def test_llm_pose_overrides_inference():
    shots = plan_shots(_scene([
        {"visual": "她蹲下身", "narration": "蹲下。", "pacing": "fast", "pose": "侧身"},
    ]), _bible())
    assert shots[0].pose == "侧身", "S4 显式给的值应优先于推断"
