"""角色识别与台词抽取 —— 把叙述体小说拆成「谁说了什么」。

## 为什么这块是规则引擎而不是又调一次 LLM

1. 小说体对白的语法其实高度规整：`XX说：“……”`、`“……”XX道`、
   `XX哑着声说：“……”`。正则覆盖得住 80% 以上的情况。
2. LLM 那条路成本高、还会漏（长文本必被截断），而且**错了看不出错**。
   规则引擎每条输出都带 `evidence`（命中的原文字符串），错了一眼能定位。
3. LLM 可用时（配了 key 且额度够）可以开启增强模式，把规则漏掉的对白补上；
   没额度也得能跑 —— 这是硬要求，不能因为外部服务挂了整条线停摆。

## 抽出来的东西

```
cast.json
  characters: [{id, name, aliases, gender, age_range, personality,
                speech_style, voice_brief, appearance_brief, voice_id}]
  lines:      [{index, speaker, speaker_name, kind, text, emotion, pacing,
                shot_id, evidence}]
  stats:      {dialogues, narrations, unattributed, per_speaker}
```

`kind` 只有两个值：`narration`（旁白）/ `dialogue`（角色台词）。
这两个值直接决定配音时的音色路由和字幕样式。

## 已知边界（不粉饰）

- 无说话人的引号句（如心理独白）归到 `narrator`，并在 `stats.unattributed` 里计数
- 一段引号里出现两个以上说话人（"我说"你走"他说"我不走""）只取第一个，其余降级为旁白
- 人名识别依赖 `StoryBible`（LLM 产出）或姓氏表 + 频次，前者明显更准
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: 非人名的常见 2~3 字高频词。姓氏表那条路实测会误判（"时候""张房卡""罗网"
#: 都被当成角色），所以改成「高频 n-gram + 停用词 + 参与对话」三重过滤。
_STOPWORDS = frozenset(
    """
    时候 现在 已经 自己 什么 怎么 这样 那样 一个 这个 那个 他们 我们 你们 知道 没有
    起来 出来 进来 过去 回来 第一 第二 第三 不会 不是 可以 地方 东西 感觉 声音 事情
    眼神 心里 身上 脸上 手里 门口 房间 男人 女人 孩子 一边 一下 一直 一点 两人 二人
    说完 说着 说话 看着 看到 听见 听到 转头 低头 抬头 回头 起身 站起 坐下 走过 走进
    方向 位置 时间 分钟 小时 半天 整个 全部 所有 只是 就是 还是 但是 因为 所以 然后
    西湾 大道 集团 酒店 商场 城市 医院 大学 学生 大学 遗产 拍卖 房卡 名片 手机 电话
    """.split()
)

#: 人名候选：2~3 个连续汉字
_NAME_CAND_RE = re.compile(r"[\u4e00-\u9fa5]{2,3}")

#: 数量词/时间词会被高频命中（"两年""二十""一小时"），必须挡住
_DIGIT_CHARS = set("零一二三四五六七八九十百千万亿两半几")
_DIGIT_PHRASE_RE = re.compile(
    r"[零一二三四五六七八九十百千万亿两半几]+(年|月|日|天|小时|分钟|岁|点|个|次|条|句|步|下|层|栋|杯|次)"
)


def _is_numeric_like(token: str) -> bool:
    if all(ch in _DIGIT_CHARS for ch in token):
        return True
    return bool(_DIGIT_PHRASE_RE.fullmatch(token))

#: 说话动词。按「越具体越优先」排序，用于判断引号句子归谁。
_SPEECH_VERBS = (
    "冷笑", "低笑", "轻笑", "苦笑", "哑着声说", "压着嗓子说", "低声说", "轻声说",
    "沉声说", "冷声说", "淡淡地说", "缓缓说", "咬着牙说", "开口道", "开口",
    "问道", "反问", "追问", "答", "答道", "回答", "吼道", "喊道", "叫道", "嚷",
    "低声", "轻声", "沉声", "喃喃", "嘟囔", "咕哝", "说", "问", "道",
)

#: 「知道」里的「道」、「答案」里的「答」都不是说话动词，但正则会命中。
#: 实测这是归属错误的第一大来源（16 句错 7 句里有 3 句栽在这上面）。
_FALSE_VERB_WORDS = (
    "知道", "难道", "味道", "街道", "道理", "一道", "通道", "跑道", "人道", "天道", "霸道",
    "答案", "解答", "答复", "问题", "疑问", "学问", "说法", "说明", "说服", "叫声", "喊声",
)

#: 引号后紧跟的动作描写 → 几乎可以断定这个人就是说话人（说完才动）
_BODY_VERBS = ("看", "转", "低", "抬", "走", "站", "坐", "笑", "哭", "叹", "皱", "愣", "退", "冲")

_QUOTE_RE = re.compile(r"[“\"]([^”\"]{1,200})[”\"]")
_SENT_END = re.compile(r"(?<=[。！？…；!?;])")


class CastError(RuntimeError):
    """角色/台词抽取失败。"""


@dataclass(slots=True)
class CastCharacter:
    id: str
    name: str
    aliases: list[str] = field(default_factory=list)
    gender: str = "unknown"  # male | female | unknown
    age_range: str = ""
    personality: str = ""
    speech_style: str = ""
    #: 给音色设计用的一句话（喂给 Qwen3-TTS 的 instruct）
    voice_brief: str = ""
    appearance_brief: str = ""
    #: 绑定到音色库里的条目 id；空表示还没分配
    voice_id: str = ""
    #: 原文出现次数，用于判断主次角色
    mention_count: int = 0

    @property
    def is_narrator(self) -> bool:
        return self.id == "narrator"


@dataclass(slots=True)
class CastLine:
    index: int
    speaker: str
    speaker_name: str
    kind: str  # narration | dialogue
    text: str
    emotion: str = ""
    pacing: str = "normal"
    shot_id: str = ""
    #: 命中的原文字符串 —— 抽错了靠它定位，不用猜
    evidence: str = ""


@dataclass(slots=True)
class Cast:
    characters: list[CastCharacter] = field(default_factory=list)
    lines: list[CastLine] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def by_id(self, character_id: str) -> CastCharacter:
        for c in self.characters:
            if c.id == character_id:
                return c
        raise CastError(f"角色不存在: {character_id}（已有: {[c.id for c in self.characters]}）")

    def narrator(self) -> CastCharacter:
        for c in self.characters:
            if c.is_narrator:
                return c
        raise CastError("cast 里缺少 narrator 角色")

    def to_dict(self) -> dict[str, Any]:
        return {
            "characters": [asdict(c) for c in self.characters],
            "lines": [asdict(l) for l in self.lines],
            "stats": self.stats,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Cast":
        return cls(
            characters=[CastCharacter(**c) for c in raw.get("characters", [])],
            lines=[CastLine(**l) for l in raw.get("lines", [])],
            stats=raw.get("stats", {}),
        )


# --------------------------------------------------------------------- 角色识别


def detect_characters(text: str, bible: dict[str, Any] | None = None) -> list[CastCharacter]:
    """优先用 StoryBible 的角色表，缺失时从原文按姓氏+频次猜。"""
    chars: list[CastCharacter] = []
    seen: dict[str, CastCharacter] = {}

    for item in (bible or {}).get("characters", []) or []:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        cid = str(item.get("character_id") or "").strip() or f"char_{len(chars) + 1:02d}"
        char = CastCharacter(
            id=cid,
            name=name,
            aliases=[a for a in (item.get("aliases") or []) if a],
            personality=str(item.get("personality") or ""),
            speech_style=str(item.get("speech_style") or ""),
            appearance_brief=_flatten_appearance(item.get("appearance")),
            age_range=str(item.get("age_range") or ""),
            gender=_guess_gender(name, item.get("appearance")),
            mention_count=text.count(name),
        )
        char.voice_brief = build_voice_brief(char)
        chars.append(char)
        seen[name] = char

    if not chars:
        chars = _guess_characters_from_text(text)

    # 主次排序：出场多的在前，旁白永远第一个
    chars.sort(key=lambda c: c.mention_count, reverse=True)
    narrator = CastCharacter(
        id="narrator", name="旁白", gender="unknown", mention_count=0,
        voice_brief="中性叙述音色，沉稳克制，不抢戏，句尾自然收",
    )
    return [narrator] + chars


def _guess_characters_from_text(text: str, limit: int = 6) -> list[CastCharacter]:
    """无 StoryBible 时的兜底：高频 n-gram + 停用词 + 参与对话。

    ⚠️ 关键：不能用 `[\\u4e00-\\u9fa5]{2,3}` 这类贪婪正则统计候选 ——
    它会把「楚曜是」整段吃掉，于是两字主角「楚曜」永远统计不到（踩过：
    角色表里只剩三个配角，主角凭空消失）。必须按**滑动窗口**分别统计
    2 字与 3 字候选。

    三重过滤：
      1. 3 字候选频次 >= 3 / 2 字候选频次 >= 5
      2. 不在停用词表里
      3. 至少一次出现在引号前 40 字内（参与过对话场景）
    """
    run_re = re.compile(r"[\u4e00-\u9fa5]+")
    two: dict[str, int] = {}
    three: dict[str, int] = {}
    for match in run_re.finditer(text):
        run = match.group(0)
        for i in range(len(run) - 1):
            token = run[i:i + 2]
            if token not in _STOPWORDS and not _is_numeric_like(token):
                two[token] = two.get(token, 0) + 1
            if i + 3 <= len(run):
                token3 = run[i:i + 3]
                if token3 not in _STOPWORDS and not _is_numeric_like(token3):
                    three[token3] = three.get(token3, 0) + 1

    quote_windows = [text[max(0, m.start() - 40):m.start()] for m in _QUOTE_RE.finditer(text)]

    def participates(token: str) -> bool:
        return any(token in window for window in quote_windows)

    picked: list[tuple[str, int]] = []
    for token, count in three.items():
        if count >= 3 and participates(token):
            picked.append((token, count))
    taken = {t for t, _ in picked}
    for token, count in two.items():
        if count < 5 or not participates(token):
            continue
        # 已经被某个 3 字候选包含（如「楚曜」被「楚曜是」包含）就不重复收
        if any(token in longer for longer in taken):
            continue
        picked.append((token, count))

    picked.sort(key=lambda kv: kv[1], reverse=True)
    picked = picked[:limit]
    if not picked:
        raise CastError(
            "没能从原文识别出角色，且没有 StoryBible。"
            "检查原文是否有明确人名，或先跑 analyze 阶段产出角色表。"
        )

    out: list[CastCharacter] = []
    for i, (name, count) in enumerate(picked, 1):
        char = CastCharacter(
            id=f"char_{i:02d}",
            name=name,
            gender=_guess_gender(name, None),
            mention_count=count,
        )
        char.voice_brief = build_voice_brief(char)
        out.append(char)
    return out


def _flatten_appearance(appearance: Any) -> str:
    if isinstance(appearance, dict):
        return "，".join(f"{k}{v}" for k, v in appearance.items() if v)
    return str(appearance or "")


def _guess_gender(name: str, appearance: Any) -> str:
    blob = f"{name} {appearance or ''}"
    if any(k in blob for k in ("女", "裙", "她", "长发", "妆容")):
        return "female"
    if any(k in blob for k in ("男", "西装", "他", "短发", "胡")):
        return "male"
    return "unknown"


#: 音色描述模板。没有 speech_style 时的最小可用版本 —— 保证一定有东西喂给 TTS。
_VOICE_TEMPLATES = {
    "male": "成年男声，中文普通话，胸腔共鸣自然，咬字清晰，情绪克制",
    "female": "成年女声，中文普通话，音色干净，气息稳，情绪克制",
    "unknown": "中性音色，中文普通话，语速平稳，语气克制",
}


def build_voice_brief(char: CastCharacter) -> str:
    """把角色设定拼成一句可直接喂 Qwen3-TTS VoiceDesign 的描述。

    原则：先钉死**性别与年龄段**（最容易跑偏的两项），再叠性格与语速，
    最后加禁用项。描述越具体，出来的音色越稳 —— 这是实测结论：
    只写「低沉男声」会随机出一个播音腔，写上「禁用播音腔」才压得住。
    """
    base = _VOICE_TEMPLATES.get(char.gender, _VOICE_TEMPLATES["unknown"])
    parts = [base]
    if char.age_range:
        parts.append(f"年龄感{char.age_range}")
    if char.personality:
        parts.append(f"性格{char.personality}")
    if char.speech_style:
        parts.append(f"说话方式：{char.speech_style}")
    parts.append("禁用：播音腔、广告腔、过于明亮上扬的语调")
    return "。".join(p.strip("。") for p in parts if p) + "。"


# --------------------------------------------------------------------- 台词抽取


def extract_lines(
    text: str,
    characters: Iterable[CastCharacter],
    *,
    default_emotion: str = "",
) -> list[CastLine]:
    """把原文按「旁白 / 台词」切开，并给台词找说话人。"""
    chars = list(characters)
    name_map: dict[str, CastCharacter] = {}
    for c in chars:
        name_map[c.name] = c
        for alias in c.aliases:
            name_map[alias] = c

    lines: list[CastLine] = []
    cursor = 0
    idx = 0
    last_speaker = ""

    for match in _QUOTE_RE.finditer(text):
        before = text[cursor:match.start()]
        quote = match.group(1).strip()

        # 引号前的叙述 → 旁白（按句切）
        for sent in _split_sentences(before):
            idx += 1
            lines.append(
                CastLine(
                    index=idx, speaker="narrator", speaker_name="旁白",
                    kind="narration", text=sent, emotion=default_emotion,
                )
            )

        speaker, evidence = _attribute(
            text, match.start(), match.end(), name_map, quote=quote, prev_speaker=last_speaker
        )
        if not speaker.is_narrator:
            last_speaker = speaker.id
        if quote:
            idx += 1
            lines.append(
                CastLine(
                    index=idx,
                    speaker=speaker.id,
                    speaker_name=speaker.name,
                    kind="dialogue" if not speaker.is_narrator else "narration",
                    text=quote,
                    emotion=_emotion_from_context(text, match.end()),
                    evidence=evidence,
                )
            )
        cursor = match.end()

    for sent in _split_sentences(text[cursor:]):
        idx += 1
        lines.append(
            CastLine(
                index=idx, speaker="narrator", speaker_name="旁白",
                kind="narration", text=sent, emotion=default_emotion,
            )
        )

    return lines


def _mask_false_verbs(text: str) -> str:
    for word in _FALSE_VERB_WORDS:
        text = text.replace(word, "＃" * len(word))
    return text


def _verb_after_name(tail: str, *, max_modifier: int = 12) -> str:
    """判断人名后面是否紧跟说话动词（允许前置修饰，如「哑着声」「冷冷地」）。

    `max_modifier` 放宽到 12 是实测调出来的：
    `许凯文还是那副笑脸，说：` 里「说」在第 8 位，卡 6 会漏掉整句归属。
    假动词已由 `_mask_false_verbs` 屏蔽，所以放宽不会误吃「楚曜知道」。
    """
    masked = _mask_false_verbs(tail[:max_modifier + 4])
    for verb in _SPEECH_VERBS:
        idx = masked.find(verb)
        if 0 <= idx <= max_modifier:
            return verb
    return ""


def _attribute(
    text: str,
    q_start: int,
    q_end: int,
    name_map: dict[str, CastCharacter],
    quote: str = "",
    prev_speaker: str = "",
) -> tuple[CastCharacter, str]:
    """判断这句引号归谁。

    ## 设计原则：宁可判旁白，也不判错角色

    判成旁白最多是「这句没演出角色感」，还能在时间轴上改；
    判错角色是**音色错位**，听的人会以为两个角色是同一人，而且很难定位。

    所以这里只认两种硬证据，其余一律退回 narrator：
      1. 引号前 40 字内、离引号最近的人名，其后 12 字内有说话动词
      2. 引号后 15 字内的人名，其后 6 字内有说话动词（「……」他说）

    试过三条更聪明的规则（短呼语、说话后动作、对话轮转），在《罗网》
    测试里准确率反而从 56% 掉到 50%——没有语义理解时，「谁在旁边」
    和「谁在说话」根本不是同一个信号。这些规则已删除。
    """
    narrator = CastCharacter(id="narrator", name="旁白")
    others = {n: c for n, c in name_map.items() if not c.is_narrator and n}

    def nearest(window: str) -> tuple[int, CastCharacter] | None:
        best: tuple[int, CastCharacter] | None = None
        for name, char in others.items():
            pos = window.rfind(name)
            if pos >= 0 and (best is None or pos > best[0]):
                best = (pos, char)
        return best

    # 前窗口给到 60 字：中文里「说话人 + 一串动作 + 说：」经常超过 40 字，
    # 截太短会让分句主语判不出来。实例：
    # `…快走！"\n\n楚曜避开了何小煜的手，说：` —— 40 字切掉了楚曜那半句。
    window_before = text[max(0, q_start - 60):q_start]
    # 后窗口只要出现新的引号就整段作废：那说明后面那句的引导语属于**下一句**。
    # 不这么处理，「我顶，都两年了…」会被后文的「楚曜哑着声说：」抢走。
    raw_after = text[q_end:q_end + 15]
    window_after = "" if ("“" in raw_after or "\u201c" in raw_after) else raw_after

    # 前窗口按句切，优先「分句主语」——中文里说话人几乎总是分句第一个名词。
    # 实例：`楚曜避开了何小煜的手，说：` 离引号最近的是「何小煜」，
    # 但说话人是「楚曜」。只按距离取最近人名会稳定判错这类句子。
    clause = window_before
    for sep in ("。", "！", "？", "；", "”"):
        if sep in clause:
            clause = clause.rsplit(sep, 1)[-1]
    hit_clause = nearest(clause) if clause.strip() else None
    if hit_clause:
        pos, char = hit_clause
        # 该分句里它是不是**第一个**出现的人名
        first_pos = min(
            (clause.find(n) for n in others if clause.find(n) >= 0), default=-1
        )
        verb = _verb_after_name(clause[pos + len(char.name):], max_modifier=12)
        if verb and pos == first_pos:
            return char, f"clause:{char.name}+{verb}"

    hit_before = nearest(window_before)
    if hit_before:
        pos, char = hit_before
        verb = _verb_after_name(window_before[pos + len(char.name):], max_modifier=12)
        if verb:
            return char, f"before:{char.name}+{verb}"

    hit_after = nearest(window_after)
    if hit_after:
        pos, char = hit_after
        verb = _verb_after_name(window_after[pos + len(char.name):], max_modifier=6)
        if verb:
            return char, f"after:{char.name}+{verb}"

    return narrator, ""


def _emotion_from_context(text: str, after_quote: int) -> str:
    """从句后 20 字里的动作描写推断表演提示。"""
    tail = text[after_quote:after_quote + 20]
    hints = (
        (("冷笑", "讥", "嘲讽"), "冷，带轻蔑"),
        (("吼", "怒", "咬牙", "厉声"), "压着怒气，音量大"),
        (("哭", "哽咽", "颤"), "哽咽，气息不稳"),
        (("低声", "轻声", "喃喃"), "压低声音，气声"),
        (("叹", "苦笑"), "疲惫，叹气感"),
        (("急", "慌", "忙"), "语速快，带慌"),
    )
    for words, label in hints:
        if any(w in tail for w in words):
            return label
    return ""


def _split_sentences(text: str) -> list[str]:
    """先按换行切（标题/分段），再按句末标点切。短碎片丢掉。"""
    out: list[str] = []
    for line in text.splitlines():
        for chunk in _SENT_END.split(line):
            cleaned = chunk.strip()
            if len(cleaned) >= 4:
                out.append(cleaned)
    return out


# --------------------------------------------------------------------- 主流程


def build_cast(text: str, bible: dict[str, Any] | None = None) -> Cast:
    characters = detect_characters(text, bible)
    lines = extract_lines(text, characters)

    per_speaker: dict[str, int] = {}
    for line in lines:
        per_speaker[line.speaker] = per_speaker.get(line.speaker, 0) + 1
    dialogues = sum(1 for l in lines if l.kind == "dialogue")
    stats = {
        "characters": len(characters),
        "lines": len(lines),
        "dialogues": dialogues,
        "narrations": len(lines) - dialogues,
        "unattributed": sum(1 for l in lines if l.kind == "narration" and l.evidence == "" and l.text.endswith(("？", "！"))),
        "per_speaker": per_speaker,
        "chars": sum(len(l.text) for l in lines),
    }
    return Cast(characters=characters, lines=lines, stats=stats)


def attach_shots(lines: list[CastLine], shots: list[dict[str, Any]]) -> None:
    """把台词挂到镜头上。

    规则：按顺序贪心填充 —— 一个镜头的解说词预算由 `duration_target_seconds`
    折算（3.5 字/秒，实测值），放不下就换下一个镜头。既不超时长，也不漏句。
    """
    if not shots:
        # 没有分镜表（没跑 analyze）时按「每 3 句一镜」直接分配。
        #
        # ⚠️ 这里不能用「先造 shots 列表再走预算贪心」的写法：
        # 那样 shot_id 会按 i//3 重复，而贪心的 slot 一路涨到末尾，
        # 最后大半句子的 shot_id 都落到同一个值上 —— 直接后果是
        # segment_id 撞车、音频文件互相覆盖，听感变成「同一句反复播」。
        for i, line in enumerate(lines):
            line.shot_id = f"shot_{i // 3 + 1:03d}"
        return
    budget = []
    for shot in shots:
        seconds = float(shot.get("duration_target_seconds") or 4.0)
        budget.append(max(6, int(seconds * 3.5)))

    slot = 0
    used = 0
    for line in lines:
        while slot < len(budget) - 1 and used + len(line.text) > budget[slot]:
            slot += 1
            used = 0
        line.shot_id = str(shots[slot].get("shot_id") or f"shot_{slot + 1:03d}")
        used += len(line.text)


def write_cast(path: str | Path, cast: Cast) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(cast.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return target


def read_cast(path: str | Path) -> Cast:
    return Cast.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
