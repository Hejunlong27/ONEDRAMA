"""镜头规划与画面策略分配（规范 §4.3 / §9.1 / §9.6）。

★ 这个模块直接回答一个业务问题：

    「LTX 动态画面在成片中只占 15–25%，那到底哪些镜头该用？」

答案是：**按叙事价值分配，而不是按覆盖率凑数。**

规范 §4.3 明确写了「镜头规划时优先考虑叙事作用，而不是为了达到动态覆盖率
而随意生成视频」。本模块就是这条原则的实现：

  1. 每个镜头先有一个 `narrative_importance`（叙事价值，0–1）
  2. 按价值从高到低，逐个把镜头升级为 L3 生成式动态
  3. 一旦再加一个就会突破覆盖率上界就停手
  4. 有对白且需要突出人物表达的镜头降档为 L1 口型动画
  5. 其余全部 L0 静态 + 轻运动（低成本默认方案）

这样得到的覆盖率天然落在目标区间内，且高价值镜头优先拿到预算。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from autodrama.services.story_engine.models import Scene, StoryBible


class VisualStrategy(str, Enum):
    """四层画面策略（规范 §9.1）。"""

    L0_STATIC = "static_kenburns"  # 静态分镜 + 平移缩放（默认低成本）
    L1_LIPSYNC = "lipsync"  # 音频驱动口型动画
    L2_MOTION_LIB = "motion_library"  # 复用预生成动作素材
    L3_GENERATED = "generated_i2v"  # 生成式图生视频（LTX-2.3）

    @property
    def is_generated_dynamic(self) -> bool:
        """★ 只有 L3 计入「生成式动态覆盖率」（规范 §9.2 口径 A）。"""
        return self is VisualStrategy.L3_GENERATED

    @property
    def tier(self) -> int:
        return int(self.value[1]) if self.value[:1] == "l" else 0


#: 策略相对成本权重（仅用于排序与预算估算，不是真实价格）
COST_WEIGHT: dict[VisualStrategy, float] = {
    VisualStrategy.L0_STATIC: 0.0,
    VisualStrategy.L1_LIPSYNC: 0.02,
    VisualStrategy.L2_MOTION_LIB: 0.01,
    VisualStrategy.L3_GENERATED: 1.0,
}


@dataclass(slots=True)
class ShotPlan:
    """规范 §4.3 要求的镜头字段全集。"""

    shot_id: str
    chapter_id: str
    scene_id: str
    order_index: int
    narrative_purpose: str
    visual_content: str
    #: 0–1，决定是否拿到 L3 预算
    narrative_importance: float = 0.5
    character_ids: list[str] = field(default_factory=list)
    location_id: str = ""
    duration_target_seconds: float = 4.0
    strategy: VisualStrategy = VisualStrategy.L0_STATIC
    image_prompt: str = ""
    video_prompt: str = ""
    audio_segment_ids: list[str] = field(default_factory=list)
    has_dialogue: bool = False
    #: ★ 该镜头的解说词（解说漫剧每个镜头都应有）
    narration: str = ""
    #: ★ 节奏档位 hook|fast|normal|beat|hold
    pacing: str = "normal"
    #: ★ 景别（远景/全景/中景/近景/特写/大特写）—— 防止全片构图僵化
    shot_size: str = ""
    #: ★ 机位视角（平视/俯视/仰视/过肩/侧脸/背面/低角度）
    camera: str = ""
    #: ★ 人物姿态（正面/侧脸/回头/背对/站姿/蹲姿/伸手/侧身/走动）
    #: —— 决定用哪张角色参考图。参考图决定构图，姿势变了画面才不会"一个模子"
    pose: str = ""
    #: ★ 表演提示（自然语言，交给 QwenEmotion 算情感向量）
    #: —— 8 维情绪向量只能表达"更紧张/更平静"，写"压着嗓子的紧张，尾音发颤"
    #:    才能让配音真的演出层次
    emotion: str = ""
    max_attempts: int = 2
    budget_limit: float = 0.20
    status: str = "planned"

    @property
    def is_generated_dynamic(self) -> bool:
        return self.strategy.is_generated_dynamic


def make_shot_id(chapter_idx: int, scene_idx: int, shot_idx: int) -> str:
    """稳定可读的镜头 ID：shot_ch01_sc02_0001。"""
    return f"shot_ch{chapter_idx:02d}_sc{scene_idx:02d}_{shot_idx:04d}"


def plan_shots(
    scene: Scene,
    bible: StoryBible,
    *,
    chapter_index: int = 1,
    scene_index: int = 1,
    default_duration: float = 4.0,
    max_shots_per_scene: int = 60,
    style_key: str | None = None,
) -> list[ShotPlan]:
    """把一个场景的情节节点展开成镜头计划。

    每个 beat 至少一个镜头；beat 文本越长，可能拆成多个镜头（长句需要更多画面）。
    这里用**确定性规则**而不是让模型自由发挥 —— 保证同一输入产出同一结构，
    便于重跑与对比（规范 §0.1 第 5 条：幂等与可复现）。
    """
    if not scene.beats:
        return []

    # ★ 优先走「一镜一解说」模式：S4 直接给了逐镜头规格
    specs = getattr(scene, "shot_specs", None) or []
    if specs:
        return _plan_from_specs(
            scene, bible, specs,
            chapter_index=chapter_index, scene_index=scene_index,
            max_shots_per_scene=max_shots_per_scene,
            style_key=style_key,
        )

    location = bible.location(scene.location_id)
    chars = [bible.character(cid) for cid in scene.character_ids]
    # ★ 出图提示词里写**外观**而非名字 —— 写"苏砚"对模型无意义，
    #   写"灰棕短发、左耳骨导助听器、工装马甲、手套"才真能锁住角色。
    char_names = "、".join(p for p in (_char_prompt(c) for c in chars) if p) or "（未指定）"
    loc_desc = location.name if location else scene.location_id

    shots: list[ShotPlan] = []
    idx = 0
    for beat_i, beat in enumerate(scene.beats):
        # 长 beat 拆成多个镜头
        pieces = max(1, min(3, len(beat) // 40 + 1))
        for piece in range(pieces):
            idx += 1
            if idx > max_shots_per_scene:
                return shots
            shots.append(
                ShotPlan(
                    shot_id=make_shot_id(chapter_index, scene_index, idx),
                    chapter_id=f"chapter_{chapter_index:02d}",
                    scene_id=scene.scene_id,
                    order_index=idx,
                    narrative_purpose=beat if pieces == 1 else f"{beat}（第 {piece + 1} 分镜）",
                    visual_content=f"{loc_desc}：{beat}",
                    narrative_importance=_heuristic_importance(beat, beat_i, len(scene.beats)),
                    character_ids=list(scene.character_ids),
                    location_id=scene.location_id,
                    duration_target_seconds=default_duration,
                    image_prompt=_build_image_prompt(
                        beat, char_names, loc_desc, location, style_key=style_key
                    ),
                    has_dialogue=_looks_like_dialogue(beat),
                )
            )
    return shots


def _char_prompt(char, *, limit: int = 4) -> str:
    """把角色压成一句**外观描述**，供出图提示词使用。

    ★ 用外观而不是名字：写"苏砚"对模型毫无意义，写"灰棕短发、左耳骨导助听器、
      深灰工装马甲、灰白手套"才能真的锁住角色。这是 t2i 主路径能保角色的前提。

    ⚠️ **不写 `locked_traits`** —— 那些是行为/能力特征（"无法通过听觉接收突发
       威胁信号"），画不出来，只会稀释提示词里的有效信息。
    """
    if char is None:
        return ""
    parts = [str(v).strip() for v in (char.appearance or {}).values() if str(v).strip()]
    desc = "、".join(parts[:limit])
    return f"{char.name}（{desc}）" if desc else char.name


def _plan_from_specs(
    scene: Scene,
    bible: StoryBible,
    specs: list[dict],
    *,
    chapter_index: int,
    scene_index: int,
    max_shots_per_scene: int,
    style_key: str | None = None,
) -> list[ShotPlan]:
    """按 S4 给的逐镜头规格生成镜头（一镜一解说）。

    ★ 与旧的"把一个 beat 拆成 N 个镜头"相比，这里**不存在空镜**：
      每个镜头自带 narration，旁白覆盖率天然 100%。
      这是解说漫剧节奏紧凑的关键 —— 靠的是**结构对齐**，
      而不是事后往空镜上补旁白。
    """
    location = bible.location(scene.location_id)
    chars = [bible.character(cid) for cid in scene.character_ids]
    # ★ 出图提示词里写**外观**而非名字 —— 写"苏砚"对模型无意义，
    #   写"灰棕短发、左耳骨导助听器、工装马甲、手套"才真能锁住角色。
    char_names = "、".join(p for p in (_char_prompt(c) for c in chars) if p) or "（未指定）"
    loc_desc = location.name if location else scene.location_id

    total = len(specs)
    shots: list[ShotPlan] = []
    prev_size = ""
    prev_camera = ""
    for i, spec in enumerate(specs[:max_shots_per_scene], start=1):
        visual = str(spec.get("visual") or "").strip() or scene.beats[min(i - 1, len(scene.beats) - 1)]
        narration = str(spec.get("narration") or "").strip()
        pacing = str(spec.get("pacing") or "normal").strip().lower()
        if pacing not in ("hook", "fast", "normal", "beat", "hold"):
            pacing = "normal"

        # ★ 景别 / 机位：LLM 给了就用，没给或与上一镜重复就轮转兜底。
        #   目的只有一个 —— 全片不能出现"同一个构图重复 N 次"。
        shot_size = _pick_shot_size(
            str(spec.get("shot_size") or "").strip(), pacing, i, prev_size
        )
        camera = str(spec.get("camera") or "").strip()
        if camera not in _CAMERA_TEXT or camera == prev_camera:
            camera = _next_camera(camera, prev_camera)
        prev_size, prev_camera = shot_size, camera

        # ★ 姿态：S4 给了就用，没给就从动作动词推断。
        #   姿态决定用哪张角色参考图 —— 只有取景维度时，画面里的姿势
        #   会高度雷同（实测六帧全是"半身 + 手在胸前"）。
        pose = str(spec.get("pose") or "").strip() or _infer_pose(visual, shot_size)
        emotion = str(spec.get("emotion") or "").strip()

        shots.append(
            ShotPlan(
                shot_id=make_shot_id(chapter_index, scene_index, i),
                chapter_id=f"chapter_{chapter_index:02d}",
                scene_id=scene.scene_id,
                order_index=i,
                narrative_purpose=visual[:60],
                visual_content=f"{loc_desc}：{visual}",
                narrative_importance=_spec_importance(pacing, i, total),
                character_ids=list(scene.character_ids),
                location_id=scene.location_id,
                image_prompt=_build_image_prompt(
                    visual, char_names, loc_desc, location,
                    style_key=style_key, shot_size=shot_size, camera=camera,
                ),
                narration=narration,
                pacing=pacing,
                shot_size=shot_size,
                camera=camera,
                pose=pose,
                emotion=emotion,
            )
        )
    return shots


#: 节奏档位 → 叙事价值（下游覆盖率分配用）
_PACING_IMPORTANCE = {
    "hook": 0.90, "fast": 0.78, "normal": 0.55, "beat": 0.45, "hold": 0.65,
}


def _spec_importance(pacing: str, index: int, total: int) -> float:
    base = _PACING_IMPORTANCE.get(pacing, 0.55)
    if index == 1:
        base = max(base, 0.85)          # 场景首镜
    if index == total and total > 1:
        base = max(base, 0.70)          # 场景收尾
    return round(min(1.0, base), 4)


def _heuristic_importance(beat: str, index: int, total: int) -> float:
    """叙事价值启发式打分。

    ⚠️ 这是一个**启发式**，不是审美判断。真实项目应由 LLM 打分或人工标注。
    启发式只保证「同一输入稳定产出同一排序」，让流程可以先跑起来。

    分值分布刻意落在 0.5 附近（而非 0.3），因为下游用
    `min_importance_for_l3` 做门槛：门槛只负责排除**明确不适合**的镜头
    （纯叙述、无动作），真正的数量约束交给覆盖率上界。
    如果基础分太低，会出现「所有镜头都够格」或「所有镜头都不够格」的极端。
    """
    score = 0.50
    # 场景内的第一个与最后一个镜头通常承担建立与收束功能
    if index == 0:
        score += 0.10
    if index == total - 1:
        score += 0.15
    # 情绪/转折类词汇提示高价值
    for kw in ("突然", "转身", "冲", "喊", "泪", "碎", "惊", "颤抖", "撞", "推", "抓住"):
        if kw in beat:
            score += 0.15
            break
    # 有对白的镜头另有 L1 通道，此处略降 L3 优先级
    if _looks_like_dialogue(beat):
        score -= 0.05
    # 长 beat 信息量大但通常是叙述，不是关键动作
    if len(beat) > 60:
        score -= 0.05
    return round(max(0.0, min(1.0, score)), 4)


def _looks_like_dialogue(beat: str) -> bool:
    """粗判是否含对白。有对白的镜头通常更适合 L1 口型动画。"""
    markers = ('"', "'", "「", "」", "“", "”", "：", "说", "喊", "问")
    return any(m in beat for m in markers)


#: 景别 → 画面语言。★ 提示词里必须显式给景别，否则模型（尤其 i2i）
#: 会沿用参考图的构图，全片变成"同一张画、只换背景"。
_SHOT_SIZE_TEXT = {
    "大远景": "大远景，人物极小，环境占满画面",
    "远景": "远景，人物在画面中很小，强调环境与空间",
    "全景": "全景，人物全身入画",
    "中景": "中景，人物半身入画",
    "近景": "近景，人物胸部以上",
    "特写": "特写，聚焦面部表情",
    "大特写": "大特写，只拍局部（眼睛、手、或关键道具）",
}

#: 机位 / 视角 → 画面语言
_CAMERA_TEXT = {
    "平视": "平视视角",
    "俯视": "俯拍视角，镜头从上往下压",
    "仰视": "仰拍视角，镜头从下往上",
    "过肩": "过肩镜头，前景带人物肩部虚化",
    "侧脸": "侧面视角，人物侧脸",
    "背面": "背面视角，只见人物背影",
    "低角度": "低机位仰角，画面有压迫感",
}


#: 景别轮转兜底 —— LLM 没给或与上一镜重复时使用，保证全片总有变化
_SHOT_SIZE_ROTATION = ("中景", "近景", "特写", "全景", "近景", "大特写")

#: 机位轮转兜底 —— 相邻镜头视角不同
_CAMERA_ROTATION = ("平视", "侧脸", "过肩", "俯视", "仰视", "平视")

#: 景别偏好（按节奏档位）—— hook/fast 用近景特写冲，beat/hold 用中全景留呼吸
_SIZE_BY_PACING = {
    "hook": ("特写", "近景", "大特写"),
    "fast": ("近景", "特写", "中景"),
    "normal": ("中景", "近景", "全景"),
    "beat": ("中景", "全景", "近景"),
    "hold": ("全景", "中景", "远景"),
}


#: 姿态推断规则。**顺序敏感** —— 先匹配先赢，把最独特的放前面。
#: 这些是导演常识层面的映射：动作动词天然对应姿态，不必让 LLM 重复劳动。
_POSE_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("回头", "扭头", "看向身后", "望向身后", "转过脸"), "回头"),
    (("背对", "背影", "转身离开", "背朝"), "背对"),
    (("蹲", "跪", "伏身", "趴", "伏在"), "蹲姿"),
    (("走", "跑", "冲", "奔", "迈步", "逃走", "踏入", "步出"), "走动"),
    (("伸手", "抬手", "伸出", "递", "接过", "接手", "按下", "抓起", "举起",
      "拿起", "触碰", "掏出", "翻开", "捏住", "攥", "握住"), "伸手"),
    (("侧身", "侧脸", "斜靠", "倚", "侧对"), "侧身"),
)

#: 各景别在无匹配动作时的默认姿态
_POSE_DEFAULT_BY_SIZE: dict[str, str] = {
    "大特写": "正面", "近景": "正面", "中景": "站姿", "全景": "站姿",
}


def _infer_pose(visual: str, shot_size: str) -> str:
    """从画面动作里推断姿态。

    ★ 为什么不交给 LLM：动作动词到姿态的映射是确定性的（"蹲下"→蹲姿），
      关键词匹配足够，且不额外烧 token、不会失败。
      S4 若显式给了 `pose` 字段则以它为准（见 `_plan_from_specs`）。
    """
    text = visual or ""
    for keys, pose in _POSE_RULES:
        if any(k in text for k in keys):
            return pose
    # 全景下的"走动/回头"等若未命中，退回该景别的默认姿态
    return _POSE_DEFAULT_BY_SIZE.get(shot_size, "正面")


def _pick_shot_size(given: str, pacing: str, index: int, prev: str) -> str:
    """决定本镜景别。优先级：LLM 给的有效值 > 档位偏好里与上镜不同的 > 轮转。

    ★ 唯一的硬要求是**不能与上一镜相同** —— 相邻同景别正是"构图僵化"的来源。
    """
    if given in _SHOT_SIZE_TEXT and given != prev:
        return given
    for size in _SIZE_BY_PACING.get(pacing, ("中景", "近景", "全景")):
        if size != prev:
            return size
    return _SHOT_SIZE_ROTATION[index % len(_SHOT_SIZE_ROTATION)]


def _next_camera(given: str, prev: str) -> str:
    """选一个与上一镜不同的机位。"""
    if given in _CAMERA_TEXT and given != prev:
        return given
    for cam in _CAMERA_ROTATION:
        if cam != prev:
            return cam
    return _CAMERA_ROTATION[0]


def _prop_tokens(prop: str) -> list[str]:
    """把道具名切成可匹配的词块。

    中文块额外展开为 2-gram —— 道具名常带修饰语（"倒计时沙漏"），
    而镜头动作里通常只写核心词（"她倒转沙漏"）。只做整块匹配会全部漏掉。
    2-gram 只对长度 ≥3 的块启用，短块保持整块匹配以降低误命中。
    """
    import re as _re

    toks: list[str] = []
    for chunk in _re.findall(r"[\u4e00-\u9fff]{2,}", prop or ""):
        toks.append(chunk)
        if len(chunk) >= 3:
            toks.extend(chunk[i:i + 2] for i in range(len(chunk) - 1))
    toks += _re.findall(r"[A-Za-z0-9][A-Za-z0-9\-]{1,}", prop or "")
    return toks


def _relevant_props(beat: str, key_props: list[str], *, limit: int = 2) -> list[str]:
    """★ 只保留**与本镜有关**的道具。

    旧实现无条件把地点全部关键道具堆进每个镜头（"画面包含：A、B、C"），
    结果每镜提示词高度雷同，模型把同样的东西摆在同样位置 —— 构图被锁死。
    现在：道具必须在本镜动作里被提到才写入；一个都没提到就不写道具栏。
    """
    hits: list[str] = []
    for prop in key_props or []:
        toks = _prop_tokens(prop)
        if toks and any(t in (beat or "") for t in toks):
            hits.append(prop)
        if len(hits) >= limit:
            break
    return hits


def _build_image_prompt(
    beat: str,
    char_names: str,
    loc_desc: str,
    location,
    *,
    style_key: str | None = None,
    shot_size: str | None = None,
    camera: str | None = None,
) -> str:
    """拼装分镜提示词。

    ★ 提示词里引用统一的人物与场景设定，而不是临时自由发挥 ——
      这是防角色漂移的基本做法（规范 §10.1）。
    ★ 但**景别与机位必须逐镜变化** —— 否则一致性会变成"构图僵化"。
    """
    lighting = f"，{location.lighting}" if location and location.lighting else ""
    palette = f"，主色调 {location.palette}" if location and location.palette else ""

    framing = ""
    if shot_size and shot_size in _SHOT_SIZE_TEXT:
        framing += f"，{_SHOT_SIZE_TEXT[shot_size]}"
    if camera and camera in _CAMERA_TEXT:
        framing += f"，{_CAMERA_TEXT[camera]}"
    if not framing:
        framing = "，根据画面内容选择合适景别与视角"

    props = ""
    if location:
        picked = _relevant_props(beat, list(location.key_props or []))
        if picked:
            props = "，本镜道具：" + "、".join(picked)

    subject = (
        f"{loc_desc}{lighting}{palette}。角色：{char_names}（严格保持既定外观特征）。"
        f"画面内容：{beat}{props}。{framing.lstrip('，')}。构图完整，画面干净，无文字水印。"
    )

    # ★ 画风前缀：从 306 条画风库里取，业务侧只传 key。
    #   画风放前面（模型对开头风格词更敏感），主体描述在后。
    if style_key:
        try:
            from autodrama.services.style_library import load_library

            return load_library().compose(style_key, subject)
        except Exception:  # noqa: BLE001 - 画风库缺失不应阻断镜头规划
            pass
    return subject


# ---------------------------------------------------------------------- 策略分配


@dataclass(slots=True)
class CoveragePlan:
    shots: list[ShotPlan]
    target_coverage: float
    achieved_coverage: float
    l3_shot_ids: list[str] = field(default_factory=list)
    l1_shot_ids: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "shots": len(self.shots),
            "target_coverage": self.target_coverage,
            "achieved_coverage": round(self.achieved_coverage, 4),
            "l3_count": len(self.l3_shot_ids),
            "l1_count": len(self.l1_shot_ids),
            "notes": list(self.notes),
        }


def assign_strategies(
    shots: list[ShotPlan],
    *,
    target_coverage: float = 0.20,
    tolerance: float = 0.05,
    min_importance_for_l3: float = 0.45,
    duration_override: dict[str, float] | None = None,
) -> CoveragePlan:
    """按叙事价值把 L3 预算分配给最值得的镜头，使覆盖率落在目标区间。

    Args:
        target_coverage: 目标生成式动态覆盖率（业务侧 15%–25%）
        tolerance: 允许偏差；上界 = target + tolerance
        min_importance_for_l3: 低于此价值的镜头不参与 L3 竞争
        duration_override: 用实测音频时长覆盖 `duration_target_seconds`

    Returns:
        CoveragePlan。`achieved_coverage` 应落在
        [target - tolerance, target + tolerance] 内 —— 刻意超配或欠配都有问题：
        超配烧钱，欠配达不到观感要求。
    """
    if not shots:
        return CoveragePlan(shots=[], target_coverage=target_coverage, achieved_coverage=0.0)

    durations = {}
    for s in shots:
        if duration_override and s.shot_id in duration_override:
            s.duration_target_seconds = duration_override[s.shot_id]
        durations[s.shot_id] = max(0.0, s.duration_target_seconds)

    total = sum(durations.values())
    if total <= 0:
        return CoveragePlan(
            shots=shots, target_coverage=target_coverage, achieved_coverage=0.0,
            notes=["所有镜头时长之和为 0，无法分配策略"],
        )

    notes: list[str] = []

    # ---- 1. 先定 L1：有对白且需要突出人物表达的镜头
    for s in shots:
        if s.has_dialogue:
            s.strategy = VisualStrategy.L1_LIPSYNC

    # ---- 2. 再按叙事价值竞争 L3
    # ★ 对白镜头已被分到 L1，必须排除在 L3 候选之外 ——
    #   否则高价值的对白镜头会被 L3 抢走，反而是最需要口型表达的镜头没做口型。
    upper_bound = (target_coverage + tolerance) * total
    candidates = sorted(
        (
            s
            for s in shots
            if s.narrative_importance >= min_importance_for_l3
            and s.strategy is not VisualStrategy.L1_LIPSYNC
        ),
        key=lambda s: (-s.narrative_importance, s.order_index),
    )

    l3_seconds = 0.0
    l3_ids: list[str] = []
    skipped_for_overrun: list[str] = []
    for s in candidates:
        d = durations[s.shot_id]
        if d <= 0:
            continue
        if l3_seconds + d > upper_bound:
            skipped_for_overrun.append(s.shot_id)
            continue
        s.strategy = VisualStrategy.L3_GENERATED
        l3_seconds += d
        l3_ids.append(s.shot_id)

    # ---- 3. 其余保持 L0（含从 L1 之外未分配的）
    for s in shots:
        if s.shot_id not in l3_ids and s.strategy is not VisualStrategy.L1_LIPSYNC:
            s.strategy = VisualStrategy.L0_STATIC

    achieved = l3_seconds / total
    lower = target_coverage - tolerance

    if achieved < lower:
        notes.append(
            f"L3 覆盖率 {achieved:.1%} 低于下界 {lower:.1%}："
            f"可选镜头不足（已跳过 {len(skipped_for_overrun)} 个会超上界的镜头）。"
            "如需达标，可下调 min_importance_for_l3 或给镜头更细的时长颗粒。"
        )
    if skipped_for_overrun:
        notes.append(
            f"{len(skipped_for_overrun)} 个高价值镜头因会突破覆盖率上界而未分配 L3。"
        )

    return CoveragePlan(
        shots=shots,
        target_coverage=target_coverage,
        achieved_coverage=achieved,
        l3_shot_ids=l3_ids,
        l1_shot_ids=[s.shot_id for s in shots if s.strategy is VisualStrategy.L1_LIPSYNC],
        notes=notes,
    )


def estimate_relative_cost(shots: list[ShotPlan]) -> dict[str, float]:
    """估算各策略的**相对**成本权重（用于预算分配，不是真实价格）。

    ⚠️ 规范 §9.4 要求「有效动态秒成本 = 实际总费用 / 合格动态秒数」，
        真实单价必须实测。本函数只做相对排序。
    """
    total = sum(COST_WEIGHT[s.strategy] * max(s.duration_target_seconds, 0.0) for s in shots)
    per_strategy: dict[str, float] = {}
    for s in shots:
        key = s.strategy.value
        per_strategy[key] = per_strategy.get(key, 0.0) + COST_WEIGHT[s.strategy] * max(
            s.duration_target_seconds, 0.0
        )
    return {"total_weight": total, **{k: round(v, 4) for k, v in per_strategy.items()}}
