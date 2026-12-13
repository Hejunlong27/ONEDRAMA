"""故事引擎 LLM 流水线（规范 §4.2）。

## 分阶段，不一次性生成整部剧本

规范明确禁止「一次性让 LLM 输出整部 60 分钟剧本」。这里拆成 4 个 LLM 阶段 + 1 个纯算法阶段：

    S1 结构分析   → 从原文提取人物 / 地点 / 情节节点（只提要素，不产生新表达）
    S2 原创化改编 → 按 AdaptationPolicy 重构（**产出新表达，是版权的关键分界**）
    S3 章节大纲   → 全局规划，一次调用
    S4 场景拆分   → **逐章调用**，单章失败只重做该章
    S5 镜头规划   → 纯算法（planner.py），不消耗 token

每个 LLM 阶段都：
  - 要求 JSON 输出并校验必填字段
  - 解析失败时带上错误原因重问一次（规范 §4.2 第 10 条）
  - 记录 token 用量，供成本账本
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from autodrama.providers.llm.client import LLMClient, LLMError
from autodrama.services.story_engine.adaptation import (
    AdaptationPolicy,
    REWRITE_SYSTEM_PROMPT,
    check_originality,
)
from autodrama.services.story_engine.models import (
    Chapter,
    Character,
    Location,
    Scene,
    StoryBible,
    ValidationIssue,
    validate_story,
)
from autodrama.services.story_engine.planner import (
    CoveragePlan,
    ShotPlan,
    assign_strategies,
    make_shot_id,
    plan_shots,
)


class StageError(RuntimeError):
    """某个阶段失败。带阶段名，便于「只重做当前阶段」。"""

    def __init__(self, stage: str, message: str) -> None:
        self.stage = stage
        super().__init__(f"[{stage}] {message}")


@dataclass(slots=True)
class StoryPackage:
    """一次完整生产的产物。"""

    bible: StoryBible
    chapters: list[Chapter] = field(default_factory=list)
    #: scene_id -> 镜头计划
    shots: dict[str, list[ShotPlan]] = field(default_factory=dict)
    coverage: CoveragePlan | None = None
    originality: dict[str, Any] = field(default_factory=dict)
    character_mapping: list[dict] = field(default_factory=list)
    #: ★ 地点映射。缺了它，分卷合并只能按「新地名」对齐 ——
    #: 而各卷会各自把「医院」改叫「潮汐急救站」「北堤海事急救站」…（实测 28 个）
    location_mapping: list[dict] = field(default_factory=list)
    beat_mapping: list[dict] = field(default_factory=list)
    issues: list[ValidationIssue] = field(default_factory=list)
    llm_usage: dict[str, Any] = field(default_factory=dict)
    stage_log: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not [i for i in self.issues if i.severity == "error"]

    def summary(self) -> dict:
        return {
            "title": self.bible.title,
            "chapters": len(self.chapters),
            "scenes": sum(len(c.scenes) for c in self.chapters),
            "shots": sum(len(v) for v in self.shots.values()),
            "characters": len(self.bible.characters),
            "locations": len(self.bible.locations),
            "ok": self.ok,
            "issues": len(self.issues),
            "coverage": self.coverage.to_dict() if self.coverage else None,
            "originality_risk": self.originality.get("risk"),
            "llm_usage": self.llm_usage,
        }


# ---------------------------------------------------------------------- 提示词

_ANALYZE_SYS = """你是故事结构分析师。任务是从参考文本中**提取要素**，不创作、不改写。

只输出一个 JSON 对象，不要解释文字、不要代码块标记。结构：

{
  "title": "作品标题",
  "logline": "一句话故事梗概",
  "genre": "题材类型",
  "themes": ["母题1", "母题2"],
  "characters": [
    {"name": "人物名", "role": "主角/配角/反派", "age_range": "年龄段",
     "appearance": {"hair": "发型发色", "clothing": "衣着", "distinctive": "标志性特征"},
     "personality": "性格", "speech_style": "说话风格", "relation": "与其他人的关系"}
  ],
  "locations": [
    {"name": "地点名", "time_of_day": "时间", "lighting": "光线",
     "palette": "主色调", "layout": "空间布局", "key_props": ["关键道具"]}
  ],
  "beats": [
    {"summary": "情节节点简述", "characters": ["涉及人物"], "location": "地点名"}
  ]
}

要求：
- characters 至少 2 个，locations 至少 2 个，beats 至少 6 个（按叙事顺序）
- beats 只写**发生了什么事**，不抄原文句子
- 不要输出原文中的任何完整句子
"""

_ADAPT_SYS = """你是故事改编引擎。把上一步的结构分析结果转化为**独立的原创故事设定**。

{rewrite_rules}

只输出一个 JSON 对象，不要解释文字、不要代码块标记。结构：

{{
  "title": "新标题（必须与原标题不同）",
  "logline": "新梗概",
  "genre": "题材",
  "themes": ["保留的母题"],
  "characters": [
    {{"name": "新名字", "role": "定位", "age_range": "年龄段",
      "appearance": {{"hair": "...", "clothing": "...", "distinctive": "..."}},
      "personality": "...", "speech_style": "...", "locked_traits": ["不可变特征1", "不可变特征2"]}}
  ],
  "locations": [
    {{"name": "新地点名", "time_of_day": "...", "lighting": "...",
      "palette": "...", "layout": "...", "key_props": ["..."]}}
  ],
  "beats": [{{"summary": "新情节节点", "characters": ["新名字"], "location": "新地点名"}}],
  "character_mapping": [
    {{"from": "原名", "to": "新名", "changes": "改了哪些设定（至少两项）"}}
  ],
  "location_mapping": [
    {{"from": "原地名", "to": "新地名", "changes": "改了什么"}}
  ],
  "beat_mapping": [
    {{"from": "原节点", "to": "新节点", "change_type": "reordered|merged|replaced|new"}}
  ],
  "adaptation_notes": ["需要人工复核的地方"]
}}

硬性要求：
- character_mapping 必须覆盖全部人物，且 changes 里至少写明两项设定变更
- beat_mapping 必须覆盖全部情节节点
- locked_traits 至少 2 条（用于跨镜头防角色漂移）
"""

_CHAPTERS_SYS = """你是剧集结构规划师。把故事骨架切成 {n} 章。

只输出一个 JSON 对象，不要解释文字、不要代码块标记。结构：

{{
  "chapters": [
    {{"index": 1, "title": "第一章 章节名", "outline": "本章梗概（2-3 句）",
      "beat_indices": [0, 1, 2], "continuity_context": "进入本章前观众已知的信息"}}
  ]
}}

要求：
- beat_indices 是输入情节节点的下标，必须**完整覆盖且不重复**，按顺序排列
- 每章至少 2 个情节节点
- continuity_context 用于长篇防设定漂移，不能为空
"""

_SCENES_SYS = """你是**解说漫剧**的分场编剧。你的产出会直接变成配音，必须是可以"念"的。

## 解说漫剧的文本铁律（违反任何一条都算失败）

1. **每个镜头必须有一句解说词** —— 解说漫剧靠旁白推进，空镜不超过 1 个
2. **解说词长度 = 镜头时长的物理上限**（配音实测语速 ≈ **3.5 字/秒**，
   不是 5 字/秒）。想让画面快，唯一的办法是把句子写短：
   | 档位 | 目标秒数 | **解说词字数** |
   |---|---|---|
   | hook | 1.2 s | **4–6 字** |
   | fast | 1.8 s | **5–7 字** |
   | normal | 2.8 s | **8–10 字** |
   | beat | 4.2 s | **10–13 字** |
   | hold | 5.5 s | **12–16 字** |
3. **口语化、动词密集** —— 是"念给观众听"，不是"写给人看"
4. **每 2–3 句必须有一个钩子**（悬念/反转/疑问/爆点），让观众想继续看
5. **开场第 1 句必须抓人** —— 直接抛冲突或悬念，不要铺垫
6. **禁止抒情长句、禁止文学比喻堆砌、禁止"他感到""她想着"这种内心描写**
   —— 解说漫剧只说**发生了什么**和**意味着什么**
7. **景别必须逐镜变化** —— 相邻两镜不得用同一景别，全片至少出现 4 种。
   远景/全景交代空间，中景常规叙事，近景/特写给情绪和冲击，大特写只拍局部。
   （不写景别的后果：模型会照抄参考图的构图，全片变成"同一张画、只换背景"）
8. **每个场景至少 1 个 `全景` 或 `远景`** —— 用来交代空间。
   全是近景特写会让观众失去方位感，画面"一直贴着脸"，看着累。
9. **姿态要有变化** —— 相邻镜头不要都是"站着说话"。
   该蹲就蹲、该伸手就伸手、该背对就背对。姿态由 `pose` 字段指定。
10. **每一镜都要写 `emotion`（表演提示）** —— 这是给配音演员的指导，
    不是情绪标签。必须写清「声音怎么演」，而不是「什么情绪」。

    ❌ 不合格（单个形容词，演员无法执行）：「紧张」「悲伤」「愤怒」
    ✅ 合格（可直接照着演）：
       「压着嗓子的紧张，尾音发颤」
       「故作轻松的调侃，语速偏快，句尾上扬」
       「疲惫的平静，气声多过实声」
       「压抑的怒意，字咬得很重， breath 卡在喉咙」
       「突然拔高，近乎失声」

## 反例 vs 正例

❌ 反例（文学旁白，太慢）：
   「他没说那是她七岁时躲猫猫画下的界线——可每一步，都像踩在她记忆的鼓面上。」

✅ 正例（解说腔，有钩子）：
   「七步。这是她七岁那年划下的线。」
   「他记得。他也记得。」

## 输出格式

只输出一个 JSON 对象，不要解释文字、不要代码块标记：

{{
  "scenes": [
    {{"index": 1, "location": "地点名（必须来自给定地点表）",
      "character_ids": ["char_01"],
      "shots": [
        {{"visual": "画面动作（第三人称，具体可拍，一句话）",
          "narration": "这一镜的解说词（字数严格按档位表）",
          "pacing": "hook|fast|normal|beat|hold",
          "shot_size": "远景|全景|中景|近景|特写|大特写",
          "camera": "平视|俯视|仰视|过肩|侧脸|背面|低角度",
          "pose": "正面|侧脸|回头|背对|站姿|蹲姿|伸手|侧身|走动",
          "emotion": "表演提示（≤15字，写「声音怎么演」，不要只写情绪标签）"}}
      ]}}
  ]
}}

节奏档位 → 字数对照（配音语速 3.5 字/秒，**这是硬约束**）：
- `hook`  开场钩子，1.2 秒 → 解说词 **4–6 字**（例："门开了。" / "是他。"）
- `fast`  快切，冲突/动作/信息密集，1.8 秒 → **5–7 字**（例："沙漏倒过来。"）
- `normal` 常规叙事，2.8 秒 → **8–10 字**
- `beat`  情绪停留，让观众消化，4.2 秒 → **10–13 字**
- `hold`  收束/悬念，5.5 秒 → **12–16 字**

要求：
- 每个场景 2–6 个 shots，**每个 shot 都必须有 narration 和 shot_size**
- 全片 `fast`+`hook` 占比不低于 30%（否则节奏会平）
- 首个 shot 必须是 `hook`
- **同一场景内相邻两镜的 shot_size 必须不同**；整场至少用 3 种景别
- **每个场景至少有 1 个 `全景` 或 `远景`**（交代空间），不要整场都是近景特写
- `pose` 要贴合 `visual` 里的动作：动作说"蹲下"就不能标 `站姿`
- `emotion` 必须与 `narration` 的语气一致，且**每镜都不同** ——
  全片用同一句表演提示，配音就会从头平到尾
- 地点只能用给定地点表中的名字；角色只能用给定角色编号
"""


# ---------------------------------------------------------------------- 流水线


def _apply_pacing(shots: list) -> None:
    """把 ShotPlan.pacing 档位换算成 `duration_target_seconds`。

    ⚠️ 这只影响**没有旁白的镜头**与镜头预算；有旁白的镜头时长仍以
       实测音频为准（规范 §11.4：禁止按字数或档位推算实际时长）。
       档位值在这里是「预算」，不是「事实」。
    """
    from autodrama.services.pacing import DEFAULT_PROFILE, PROFILES, Pacing

    prof = PROFILES.get(DEFAULT_PROFILE)
    if prof is None:
        return
    for shot in shots:
        raw = str(getattr(shot, "pacing", "normal") or "normal").lower()
        try:
            p = Pacing(raw)
        except ValueError:
            p = Pacing.NORMAL
        shot.duration_target_seconds = prof.seconds(p)


class StoryPipeline:
    """从参考文本到可生产的故事包。"""

    def __init__(
        self,
        llm: LLMClient,
        policy: AdaptationPolicy | None = None,
        *,
        on_stage: Any = None,
    ) -> None:
        self.llm = llm
        self.policy = policy or AdaptationPolicy()
        self._on_stage = on_stage  # 可选回调，用于打印进度

    # ------------------------------------------------------------------ 工具

    def _log(self, stage: str, detail: str, extra: dict | None = None) -> None:
        if self._on_stage:
            self._on_stage(stage, detail, extra or {})

    @staticmethod
    def _require(obj: dict, key: str, stage: str, kind: type = list, min_len: int = 1) -> Any:
        val = obj.get(key)
        if val is None:
            raise StageError(stage, f"missing required field '{key}'")
        if kind is list and (not isinstance(val, list) or len(val) < min_len):
            raise StageError(
                stage, f"'{key}' must be a list with at least {min_len} item(s), got {type(val).__name__}"
            )
        return val

    # ------------------------------------------------------------------ S1 结构分析

    def stage1_analyze(
        self, source_text: str, *, max_chars: int = 14000, context: str = ""
    ) -> dict:
        """分析本卷文本，产出角色 / 地点 / 节拍。

        `context` 是**上一卷的结尾**（分卷分析时传）。它只做衔接用：
        让模型知道「这个人是刚才那个」「他刚才在往哪走」，而不是把上一卷重读一遍。
        所以它单独成块、明确标注「仅供衔接」，不混进参考文本 ——
        混进去会让模型把上一卷的节拍也当成本卷内容，生成重复场景。
        """
        user = f"=== 参考文本 ===\n{source_text[:max_chars]}\n=== 结束 ==="
        if context:
            user = (
                "=== 前情提要（上一卷结尾，仅供衔接人物与情节，不要重复生成这段）===\n"
                f"{context}\n=== 结束 ===\n\n{user}"
            )
        messages = [
            {"role": "system", "content": _ANALYZE_SYS},
            {"role": "user", "content": user},
        ]
        data, resp = self.llm.chat_json(messages, temperature=0.2, max_tokens=4000)
        if not isinstance(data, dict):
            raise StageError("S1", f"expected JSON object, got {type(data).__name__}")

        self._require(data, "characters", "S1", min_len=1)
        self._require(data, "locations", "S1", min_len=1)
        self._require(data, "beats", "S1", min_len=3)
        self._log("S1", "结构分析完成", {"tokens": resp.total_tokens, "beats": len(data["beats"])})
        return data

    # ------------------------------------------------------------------ S2 原创化改编

    def stage2_adapt(self, analysis: dict) -> dict:
        rules = REWRITE_SYSTEM_PROMPT.split("铁律（违反任何一条都算失败）：")[1]
        rules = "铁律（违反任何一条都算失败）：" + rules.split("输出要求：")[0].strip()
        kept = "、".join(self.policy.keep_motifs) if self.policy.keep_motifs else "（未指定）"

        sys_prompt = _ADAPT_SYS.format(rewrite_rules=rules)
        messages = [
            {"role": "system", "content": sys_prompt},
            {
                "role": "user",
                "content": (
                    f"改动力度：{self.policy.intensity.value}\n"
                    f"需要保留的母题：{kept}\n\n"
                    f"=== 结构分析结果 ===\n{json.dumps(analysis, ensure_ascii=False)}\n=== 结束 ==="
                ),
            },
        ]
        data, resp = self.llm.chat_json(messages, temperature=0.8, max_tokens=6000)
        if not isinstance(data, dict):
            raise StageError("S2", f"expected JSON object, got {type(data).__name__}")

        self._require(data, "characters", "S2", min_len=1)
        self._require(data, "locations", "S2", min_len=1)
        self._require(data, "beats", "S2", min_len=3)
        # ★ 对照表是人工核对改编是否真实发生的关键，缺了等于无法验收
        self._require(data, "character_mapping", "S2", min_len=1)
        self._require(data, "beat_mapping", "S2", min_len=1)
        if not isinstance(data.get("location_mapping"), list):
            data["location_mapping"] = []

        self._log(
            "S2",
            "原创化改编完成",
            {
                "tokens": resp.total_tokens,
                "characters": len(data["characters"]),
                "beat_mapping": len(data["beat_mapping"]),
            },
        )
        return data

    # ------------------------------------------------------------------ S3 章节规划

    def stage3_chapters(self, adapted: dict, *, n_chapters: int) -> list[dict]:
        messages = [
            {"role": "system", "content": _CHAPTERS_SYS.format(n=n_chapters)},
            {
                "role": "user",
                "content": (
                    f"共 {len(adapted['beats'])} 个情节节点（下标 0 起）：\n"
                    + json.dumps(
                        [
                            {"index": i, "summary": b.get("summary", "")}
                            for i, b in enumerate(adapted["beats"])
                        ],
                        ensure_ascii=False,
                    )
                ),
            },
        ]
        data, resp = self.llm.chat_json(messages, temperature=0.4, max_tokens=3000)
        chapters = self._require(
            data if isinstance(data, dict) else {}, "chapters", "S3", min_len=1
        )

        # 校验情节节点覆盖完整且不重复 —— 这是长篇最容易出错的地方
        seen: list[int] = []
        for ch in chapters:
            for idx in ch.get("beat_indices", []):
                seen.append(int(idx))
        total = len(adapted["beats"])
        missing = sorted(set(range(total)) - set(seen))
        dupes = sorted({i for i in seen if seen.count(i) > 1})
        if missing or dupes:
            raise StageError(
                "S3",
                f"情节节点分配不完整：缺失 {missing}，重复 {dupes}（共 {total} 个）",
            )

        self._log("S3", f"规划 {len(chapters)} 章", {"tokens": resp.total_tokens})
        return chapters

    # ------------------------------------------------------------------ S4 场景展开

    def stage4_scenes(
        self,
        chapter: dict,
        adapted: dict,
        char_index: dict[str, str],
        location_names: list[str],
    ) -> list[dict]:
        beat_indices = [int(i) for i in chapter.get("beat_indices", [])]
        beats = [adapted["beats"][i] for i in beat_indices if 0 <= i < len(adapted["beats"])]

        messages = [
            {"role": "system", "content": _SCENES_SYS},
            {
                "role": "user",
                "content": (
                    f"章节：{chapter.get('title')}\n章梗概：{chapter.get('outline')}\n"
                    f"连续性上下文：{chapter.get('continuity_context')}\n\n"
                    f"可用角色编号：{json.dumps(char_index, ensure_ascii=False)}\n"
                    f"可用地点：{json.dumps(location_names, ensure_ascii=False)}\n\n"
                    f"本章情节节点：\n{json.dumps(beats, ensure_ascii=False)}"
                ),
            },
        ]
        data, resp = self.llm.chat_json(messages, temperature=0.7, max_tokens=5000)
        scenes = self._require(
            data if isinstance(data, dict) else {}, "scenes", "S4", min_len=1
        )

        # 引用完整性：角色编号与地点必须在给定表内
        for sc in scenes:
            for cid in sc.get("character_ids", []):
                if cid not in char_index.values():
                    raise StageError("S4", f"引用了未定义的角色编号: {cid}")
            # ★ 地点不符不硬失败：LLM 偶尔会自造地点名。
            #   自动注册为新区（用默认光照/色调），记 warning 继续 ——
            #   生产链不该因为一个地点名不在表里就整部片交不出来。
            loc_name = str(sc.get("location") or "").strip()
            if loc_name and loc_name not in location_names:
                location_names.append(loc_name)
                sc["_new_location"] = True
                if not hasattr(self, "_extra_locations"):
                    self._extra_locations = []
                if loc_name not in self._extra_locations:
                    self._extra_locations.append(loc_name)

            # ★ 新格式：逐镜头 {visual, narration, pacing}
            shots = sc.get("shots")
            if not shots:
                # 兼容旧格式：beats 数组，无逐镜解说
                if not sc.get("beats"):
                    raise StageError("S4", "场景既无 shots 也无 beats")
                sc["shots"] = [
                    {"visual": b, "narration": "", "pacing": "normal"}
                    for b in sc["beats"]
                ]
                sc["_legacy_format"] = True
            else:
                for sh in shots:
                    if not str(sh.get("narration", "")).strip():
                        raise StageError(
                            "S4", "镜头缺少解说词（解说漫剧每个镜头都必须有旁白）"
                        )

            # 把 beats 展开出来，保持下游兼容
            sc["beats"] = [sh["visual"] for sh in sc["shots"]]

        self._log("S4", f"{chapter.get('title')} → {len(scenes)} 个场景",
                  {"tokens": resp.total_tokens})
        return scenes

    # ------------------------------------------------------------------ 组装

    def run(
        self,
        source_text: str,
        *,
        n_chapters: int = 3,
        source_note: str = "",
        default_shot_duration: float = 4.0,
        on_chapter_error: str = "raise",
        embed_style: bool = False,
        context: str = "",
    ) -> StoryPackage:
        """跑完整条流水线。

        Args:
            on_chapter_error: "raise" 立即失败；"skip" 跳过该章继续（规范 §4.2
                「失败时仅重做当前阶段」的宽松模式，便于先看整体）
            embed_style: 是否把画风前缀写进 `image_prompt`。

                **默认 False**（与历史行为相反，这是刻意的）：画风改由出图阶段
                合成。原因是分镜分析要花 LLM 的钱和大几十秒，而换画风只是想重出图 ——
                把画风烧进 story.json，换一次画风就得重跑 analyze。留空则出图阶段
                拿 `settings.style` 现拼，改设置即可生效。
        """
        analysis = self.stage1_analyze(source_text, context=context)
        adapted = self.stage2_adapt(analysis)
        chapter_plans = self.stage3_chapters(adapted, n_chapters=n_chapters)

        # ---- 建立角色/地点索引（LLM 只给名字，编号由我们生成，保证稳定）
        char_index = {c["name"]: f"char_{i:02d}" for i, c in enumerate(adapted["characters"], 1)}
        location_names = [l["name"] for l in adapted["locations"]]

        bible = StoryBible(
            title=adapted.get("title", "未命名"),
            logline=adapted.get("logline", ""),
            genre=adapted.get("genre", ""),
            themes=list(adapted.get("themes") or []),
            characters=[
                Character(
                    character_id=char_index[c["name"]],
                    name=c["name"],
                    appearance=dict(c.get("appearance") or {}),
                    personality=c.get("personality", ""),
                    speech_style=c.get("speech_style", ""),
                    locked_traits=list(c.get("locked_traits") or []) or ["保持既定外观"],
                    continuity_notes=c.get("role", ""),
                )
                for c in adapted["characters"]
            ],
            locations=[
                Location(
                    location_id=f"loc_{i:02d}",
                    name=l["name"],
                    time_of_day=l.get("time_of_day", ""),
                    lighting=l.get("lighting", ""),
                    palette=l.get("palette", ""),
                    layout=l.get("layout", ""),
                    key_props=list(l.get("key_props") or []),
                )
                for i, l in enumerate(adapted["locations"], 1)
            ],
            source_note=source_note,
        )
        loc_by_name = {l.name: l.location_id for l in bible.locations}

        def _loc_id(name: str) -> str:
            """取地点 id；S4 自造的新地点**即时注册**进 bible。

            ★ 这里必须惰性注册 —— 之前是"循环前一次性建映射"，而新地点是在
              S4 调用中才发现，导致 location_id 为空、下游缺场景描述。
            """
            name = (name or "").strip()
            if not name:
                return ""
            lid = loc_by_name.get(name)
            if lid:
                return lid
            new = Location(
                location_id=f"loc_{len(bible.locations)+1:02d}",
                name=name, lighting="中性光", palette="自然色",
            )
            bible.locations.append(new)
            loc_by_name[name] = new.location_id
            return new.location_id

        # ---- 逐章展开场景
        chapters: list[Chapter] = []
        for ci, ch_plan in enumerate(chapter_plans, start=1):
            try:
                raw_scenes = self.stage4_scenes(ch_plan, adapted, char_index, location_names)
            except (StageError, LLMError) as exc:
                if on_chapter_error == "skip":
                    self._log("S4", f"跳过 {ch_plan.get('title')}: {exc}")
                    continue
                raise

            scenes = [
                Scene(
                    scene_id=f"scene_{ci:02d}_{si:02d}",
                    order_index=si,
                    location_id=_loc_id(sc.get("location", "")),
                    beats=list(sc.get("beats") or []),
                    # ★ 逐镜头规格（含 narration / pacing）—— 解说漫剧的核心
                    shot_specs=list(sc.get("shots") or []),
                    script_text=" / ".join(
                        str(sh.get("narration", "")) for sh in (sc.get("shots") or [])
                    ) if sc.get("shots") else sc.get("script_text", ""),
                    character_ids=list(sc.get("character_ids") or []),
                    continuity_context=ch_plan.get("continuity_context", ""),
                )
                for si, sc in enumerate(raw_scenes, start=1)
            ]
            chapters.append(
                Chapter(
                    chapter_id=f"chapter_{ci:02d}",
                    order_index=ci,
                    title=ch_plan.get("title", f"第{ci}章"),
                    outline=ch_plan.get("outline", ""),
                    scenes=scenes,
                )
            )

        # ---- S5 镜头规划（纯算法，不再消耗 token）
        style_key: str | None = None
        if embed_style:
            try:
                from autodrama.core.config import Settings as _S

                style_key = _S().default_style_key or None
            except Exception:  # noqa: BLE001 - 配置读不到就不加画风前缀
                style_key = None

        shots: dict[str, list[ShotPlan]] = {}
        all_shots: list[ShotPlan] = []
        for ch in chapters:
            for sc in ch.scenes:
                planned = plan_shots(
                    sc, bible,
                    chapter_index=ch.order_index,
                    scene_index=sc.order_index,
                    # ★ 画风从配置取（默认 cel-shading），写进 image_prompt。
                    #   出图时就不必再拼一次，且下游任何通道都用同一份提示词。
                    style_key=style_key,
                )
                shots[sc.scene_id] = planned
                all_shots.extend(planned)

        # ---- ★ 节奏档位 → 时长（解说漫剧的紧凑度来源）
        #   每个镜头在 S4 阶段已被标了 hook/fast/normal/beat/hold，
        #   这里把档位换算成目标秒数。空镜时长不再是一个固定常量。
        _apply_pacing(all_shots)

        # ---- 覆盖率按叙事价值分配（15–25% 业务约束）
        coverage = assign_strategies(all_shots, target_coverage=0.20, tolerance=0.05)

        # ---- 原创性自检
        originality = check_originality(
            source_text=source_text,
            adapted_text=json.dumps(adapted, ensure_ascii=False),
            source_characters=[c["name"] for c in analysis.get("characters", [])],
            adapted_characters=[c["name"] for c in adapted.get("characters", [])],
            source_beats=[b.get("summary", "") for b in analysis.get("beats", [])],
            adapted_beats=[b.get("summary", "") for b in adapted.get("beats", [])],
            policy=self.policy,
            source_note=source_note,
        ).to_dict()

        issues = validate_story(chapters, bible)
        return StoryPackage(
            bible=bible,
            chapters=chapters,
            shots=shots,
            coverage=coverage,
            originality=originality,
            character_mapping=list(adapted.get("character_mapping") or []),
            location_mapping=list(adapted.get("location_mapping") or []),
            beat_mapping=list(adapted.get("beat_mapping") or []),
            issues=issues,
            llm_usage=self.llm.usage_summary(),
            stage_log=[],
        )
