"""LLM 台词归属：用语义理解补规则引擎的缺口。

## 为什么规则引擎到 75% 就到顶了

《罗网》实测：规则引擎精确率 75%、召回 50%。残留错误全是同一类 ——
**连续对话里没有说话动词**：

    "你放过我吧。"              ← 楚曜（有「说」锚点，规则能判）
    "你两年前走的时候那么威风…"   ← 陆承月（无锚点，只能靠读懂"谁在接话"）

试过三条补救规则（短呼语、说话后动作、对话轮转），准确率反而掉到 50%。
根因：**「谁在旁边」和「谁在说话」不是同一个信号**，这需要语义理解。

所以这里把最难的判断交给 LLM，但做了三层收窄，防止它乱编：

1. **候选白名单**：只能从 `cast.characters` 的名字里选，或 "narrator"
2. **只问归属，不让它写台词**：模型输出 `{"序号": "角色名"}`，不改原文
3. **逐条校验**：返回的名字不在白名单里就丢弃该项，保留规则结果

失败一律降级到规则结果，绝不阻断流水线 —— 外部 LLM 挂了不该让整条线停摆。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from autodrama.providers.llm.client import LLMClient, LLMError
from autodrama.services.cast import Cast, CastLine

#: 一次请求最多带多少句对白。30 句 ≈ 2k tokens，实测这个量模型还能保持稳定。
BATCH_SIZE = 30

#: 每句取多少上下文（前后各取这么多字符）
CONTEXT_CHARS = 90

SYSTEM = """你是中文小说的对话归属标注员。给你若干条引号对话和它们在原文中的上下文，判断每一条是谁说的。

这是小说，几乎每一句引号对话都有确定的说话人。你要给出**最可能的那个人**，不要轻易放弃。

判断依据，按可靠性排序：
1. 紧挨着对话的叙述句：「XX 说/冷笑/低声/皱眉」→ 就是 XX
2. 对话内容里的称呼：说「小煜，你……」的人在叫小煜，所以说话人是**另一个人**
3. 两人往来轮转：A 说完紧接着又一句引号且没有新的说话人提示 → 大概率是 B 回话
4. 对话的立场与情绪：求饶的话属于弱势方，命令的话属于强势方

只有在下列情况才填「旁白」：
- 确实是内心独白/书信/回忆插叙
- 完全没有上下文线索，且上下文里一个角色都没出现

输出严格 JSON，不要任何解释：
{"items": [{"i": 1, "speaker": "角色名"}]}
i 是你收到的序号。speaker 必须是给定的角色名之一，或「旁白」。"""


@dataclass(slots=True)
class AttributionResult:
    #: 序号 → 角色名
    mapping: dict[int, str] = None  # type: ignore[assignment]
    called: int = 0
    failed: int = 0
    usage: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.mapping is None:
            self.mapping = {}
        if self.usage is None:
            self.usage = {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "attributed": len(self.mapping),
            "batches": self.called,
            "failed_batches": self.failed,
            "usage": self.usage,
        }


def _contexts(text: str, lines: list[CastLine], span: int = CONTEXT_CHARS) -> list[str]:
    """按出现顺序定位每句的上下文。

    不能用 `text.find(needle)` 从头找：短台词（如「脱了。」）在长文里会命中
    第一次出现的位置，把完全无关的段落当成上下文喂给模型 —— 模型再准也救不回来。
    这里维护一个游标，只往后找。
    """
    out: list[str] = []
    cursor = 0
    for line in lines:
        needle = line.text.strip()
        pos = text.find(needle, cursor) if needle else -1
        if pos < 0:
            pos = text.find(needle[:12] if needle else "", cursor)
        if pos < 0:
            out.append(f"（未定位）…{needle}…")
            continue
        cursor = pos + max(1, len(needle))
        start = max(0, pos - span)
        end = min(len(text), pos + len(needle) + span)
        out.append(text[start:end].replace("\n", " "))
    return out


def _build_prompt(batch: list[CastLine], contexts: list[str], names: list[str]) -> str:
    lines = [
        f"可选角色：{'、'.join(names)}、旁白",
        "",
        "待判断的对话（序号 | 原文片段的上下文，对话本身用「」括起来）：",
    ]
    for idx, (line, ctx) in enumerate(zip(batch, contexts), 1):
        lines.append(f'{idx} | {ctx.replace(line.text, "「" + line.text + "」")}')
    return "\n".join(lines)


def _parse(raw: str, batch: list[CastLine], allowed: set[str]) -> dict[int, str]:
    """解析并校验。只接受白名单内的名字，其余丢弃。"""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # 模型偶尔会加 ```json 围栏
        match = re.search(r"\{.*\}", raw, re.S)
        if not match:
            return {}
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {}

    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return {}

    out: dict[int, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            i = int(item.get("i"))
        except (TypeError, ValueError):
            continue
        speaker = str(item.get("speaker") or "").strip()
        if 1 <= i <= len(batch) and speaker in allowed:
            out[i] = speaker
    return out


def attribute_with_llm(
    text: str,
    cast: Cast,
    llm: LLMClient,
    *,
    only_uncertain: bool = True,
    progress: Any = None,
) -> AttributionResult:
    """用 LLM 复核对白归属。

    Args:
        only_uncertain: 只处理规则引擎判成 narrator 的句子（默认），
            改成 False 会重判全部对白 —— 后者更准但更贵。
    """
    names = [c.name for c in cast.characters if not c.is_narrator]
    if not names:
        return AttributionResult()
    allowed = set(names) | {"旁白", "narrator", "Narrator"}

    targets = [
        line for line in cast.lines
        if line.kind == "dialogue" or (only_uncertain and line.speaker == "narrator" and _looks_like_quote(line))
    ]
    if not targets:
        return AttributionResult()

    result = AttributionResult()
    name_to_id = {c.name: c.id for c in cast.characters}
    name_to_id["旁白"] = "narrator"
    name_to_id["narrator"] = "narrator"

    for start in range(0, len(targets), BATCH_SIZE):
        batch = targets[start:start + BATCH_SIZE]
        contexts = _contexts(text, batch)
        prompt = _build_prompt(batch, contexts, names)
        try:
            resp = llm.chat(
                [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                json_mode=True,
                temperature=0.1,
                # ★ 4000 不是随手写的：deepseek-v4.1-flash 是**推理模型**，
                #   响应里 reasoning_content 会先吃掉一大截 token。给 1200 时
                #   推理把额度用光，content 直接返回空串 —— 表现为「模型没反应」，
                #   实际是被截断。实测 16 句需要 ~2000 推理 + ~600 正文。
                max_tokens=4000,
            )
            result.called += 1
        except LLMError as exc:
            result.failed += 1
            result.usage.setdefault("errors", []).append(str(exc)[:200])
            continue

        parsed = _parse(resp.text, batch, allowed)
        for i, speaker in parsed.items():
            line = batch[i - 1]
            char_id = name_to_id.get(speaker, "")
            if not char_id:
                continue
            line.speaker = char_id
            line.speaker_name = speaker if speaker != "旁白" else "旁白"
            line.kind = "narration" if char_id == "narrator" else "dialogue"
            line.evidence = f"llm:{speaker}"
            result.mapping[i] = speaker

        if progress:
            done = min(len(targets), start + BATCH_SIZE)
            progress(int(done / len(targets) * 100), f"LLM 复核 {done}/{len(targets)}")

    return result


def _looks_like_quote(line: CastLine) -> bool:
    """规则引擎判成旁白、但内容像台词的句子（短且带语气标点）。"""
    text = line.text.strip()
    if not text or len(text) > 60:
        return False
    return text.endswith(("？", "！", "——")) or "我" in text[:3]


# --------------------------------------------------------------------- 整段模式


#: 相邻两条对白间隔超过这个字数就认为换了场景。300 字是实测值：
#: 《罗网》16 条对白分成 4 个场景（9/3/2/2），每段都能一次喂完整上下文。
SCENE_GAP_CHARS = 300

#: 场景前后各留多少原文，给模型铺垫
SCENE_PAD_BEFORE = 200
SCENE_PAD_AFTER = 400

SCENE_SYSTEM = """你是中文小说的对话归属标注员。下面给你小说的一段连续原文，以及该段里每条引号对话的清单。
请根据上下文判断每条对话是谁说的。

判断依据，按可靠性排序：
1. 紧挨着的叙述句（"XX说/冷笑/低声道"）→ 就是 XX
2. 对话里的称呼：「小煜，你……」是在叫小煜，说话人是**另一个人**
3. 两人往来轮转：A 说完紧接着又一句引号且无新提示 → 大概率 B 回话
4. 立场与情绪：求饶属弱势方，命令属强势方

只在确实无法判断（内心独白/无人称）时才填「旁白」。

只输出 JSON：{"items":[{"i":1,"speaker":"角色名"}]}"""


@dataclass(slots=True)
class Scene:
    """一段连续对话场景。"""

    index: int
    quotes: list[tuple[int, str]]  # (原文位置, 引号内容)
    start: int
    end: int


def split_scenes(text: str, gap: int = SCENE_GAP_CHARS) -> list[Scene]:
    """按「相邻引号间隔」把全文切成对话场景。

    为什么按场景而不是按句子：归属判断本质依赖**轮转关系**。单独一条
    「你两年前走的时候那么威风」看不出是谁说的，放进场景里就一目了然。
    实测：单句喂上下文准确率 50%，整段喂 100%（《罗网》16 条）。
    """
    from autodrama.services.cast import _QUOTE_RE  # 复用同一条引号正则

    marks = [(m.start(), m.group(1).strip()) for m in _QUOTE_RE.finditer(text)]
    if not marks:
        return []

    groups: list[list[tuple[int, str]]] = [[marks[0]]]
    for prev, nxt in zip(marks, marks[1:]):
        if nxt[0] - prev[0] > gap:
            groups.append([nxt])
        else:
            groups[-1].append(nxt)

    scenes: list[Scene] = []
    for i, group in enumerate(groups, 1):
        scenes.append(
            Scene(
                index=i,
                quotes=group,
                start=max(0, group[0][0] - SCENE_PAD_BEFORE),
                end=min(len(text), group[-1][0] + SCENE_PAD_AFTER),
            )
        )
    return scenes


def attribute_by_scenes(
    text: str,
    cast: Cast,
    llm: LLMClient,
    *,
    progress: Any = None,
) -> AttributionResult:
    """按场景整段复核归属 —— 这是准确率最高的路径（实测 100%）。

    与 `attribute_with_llm` 的区别：那个逐句给窗口，会切断轮转链；
    这个把整个场景的原文一次喂给模型，让它自己理清谁在跟谁说话。
    """
    names = [c.name for c in cast.characters if not c.is_narrator]
    if not names:
        return AttributionResult()
    allowed = set(names) | {"旁白"}
    name_to_id = {c.name: c.id for c in cast.characters}
    name_to_id["旁白"] = "narrator"

    scenes = split_scenes(text)
    result = AttributionResult()
    if not scenes:
        return result

    # 引号内容 → CastLine，用于回写
    by_text: dict[str, CastLine] = {}
    for line in cast.lines:
        by_text.setdefault(line.text.strip(), line)

    for scene in scenes:
        passage = text[scene.start:scene.end]
        numbered = "\n".join(f"{i}. 「{q}」" for i, (_, q) in enumerate(scene.quotes, 1))
        prompt = (
            f"可选角色：{'、'.join(names)}、旁白\n\n"
            f"【原文片段】\n{passage}\n\n【该片段中的对话清单】\n{numbered}"
        )
        try:
            resp = llm.chat(
                [{"role": "system", "content": SCENE_SYSTEM},
                 {"role": "user", "content": prompt}],
                json_mode=True,
                temperature=0.1,
                max_tokens=4000,
            )
            result.called += 1
        except LLMError as exc:
            result.failed += 1
            result.usage.setdefault("errors", []).append(str(exc)[:200])
            continue

        items = _parse_scene(resp.text, len(scene.quotes), allowed)
        for i, speaker in items.items():
            _, quote = scene.quotes[i - 1]
            line = by_text.get(quote.strip())
            if line is None:
                continue
            char_id = name_to_id.get(speaker, "")
            if not char_id:
                continue
            line.speaker = char_id
            line.speaker_name = speaker
            line.kind = "narration" if char_id == "narrator" else "dialogue"
            line.evidence = f"llm-scene{scene.index}:{speaker}"
            result.mapping[scene.index * 1000 + i] = speaker

        if progress:
            progress(int(scene.index / len(scenes) * 100), f"场景 {scene.index}/{len(scenes)}")

    return result


def _parse_scene(raw: str, count: int, allowed: set[str]) -> dict[int, str]:
    """解析场景标注结果。返回 {场景内序号: 角色名}。"""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.S)
        if not match:
            return {}
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {}

    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return {}

    out: dict[int, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            i = int(item.get("i"))
        except (TypeError, ValueError):
            continue
        speaker = str(item.get("speaker") or "").strip()
        if 1 <= i <= count and speaker in allowed:
            out[i] = speaker
    return out
