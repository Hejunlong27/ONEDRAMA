"""改编层：从参考文本到「我们自己的故事」（含原创性自检）。

## 定位与边界（必须先说清楚）

本模块提供两件事：

1. **原创化重构策略** —— 把参考文本转成自己的故事骨架。
   策略是**结构性重构**（人物重设 / 情节重排 / 场景重建 / 台词原创），
   不是同义词替换式的伪原创。
2. **原创性自检** —— 纯算法计算输出与参考文本的重合度，输出风险报告。

## 为什么不做「轻度改编」

项目负责人最初的表述是「参考其内容做轻度改编」。这里必须直说风险：
**改编越轻，可识别性越高，风险越大。**

著作权保护的是**表达**，不保护**思想/创意**。这意味着：

| 做法 | 是否降低风险 |
|---|---|
| 把原文的句子换同义词、调语序 | ❌ 基本无效 —— 仍属同一表达的演绎 |
| 保留人物名 + 保留情节序列 + 重写语句 | ❌ 高风险 —— 人物关系与情节脉络本身就是受保护的表达 |
| 重构人物设定 + 重排情节节点 + 原创台词 + 换场景语境 | ✅ 有效 —— 输出是「受启发的新作品」而非「原作改写」 |
| 只取类型、题材、母题（如「复仇」「重生」） | ✅ 安全 —— 这些属于思想范畴 |

因此本模块默认 `intensity="moderate"`，并把「轻度」明确标记为高风险档。
**最终是否侵权是法律判断，本模块只做工程侧的风控自检，不构成法律意见。**
原创性报告的作用是让 boss 知道哪里还像原作，而不是宣称「改完就安全」。

## 还需要注意的一点

自检只能发现**文本层面**的相似（人名、句子、情节序列）。
它发现不了「换皮但内核完全一致」的情况 —— 那需要人工判断。
报告中会明确标注这一点，不给出虚假的确定性。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from enum import Enum


class AdaptationIntensity(str, Enum):
    """改动力度。

    ⚠️ LIGHT 是**风险最高**的档位 —— 名字与情节骨架基本保留，可识别性极强。
    """

    LIGHT = "light"  # 高风险：仅表面改写
    MODERATE = "moderate"  # 默认：结构性重构
    HEAVY = "heavy"  # 低风险：只保留母题与类型


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class AdaptationPolicy:
    """改编策略。默认走结构性重构。"""

    intensity: AdaptationIntensity = AdaptationIntensity.MODERATE
    #: 人物重命名 + 属性置换（职业、年龄、关系结构）
    restructure_characters: bool = True
    #: 情节节点重排 / 合并 / 替换关键转折的实现方式
    restructure_plot: bool = True
    #: 台词完全重新创作（不参考原文句子）
    rewrite_dialogue: bool = True
    #: 场景与世界观语境替换（时代、地域、职业体系）
    relocate_settings: bool = True
    #: 允许保留的母题（这些属于思想范畴，不受保护）
    keep_motifs: tuple[str, ...] = ()

    def warnings(self) -> list[str]:
        out: list[str] = []
        if self.intensity is AdaptationIntensity.LIGHT:
            out.append(
                "intensity=LIGHT：仅做表面改写，保留人物骨架与情节序列，"
                "可识别性极高。强烈建议至少使用 MODERATE。"
            )
        if not self.restructure_characters:
            out.append("未重构人物设定 —— 人物关系与性格是受保护表达的一部分。")
        if not self.restructure_plot:
            out.append("未重排情节 —— 情节的具体序列是判断侵权时的重要依据。")
        if not self.rewrite_dialogue:
            out.append("未重写台词 —— 原文台词几乎必然构成侵权。")
        return out


# ---------------------------------------------------------------------- 相似度度量


def normalize(text: str) -> str:
    """归一化：去空白、去标点，保留中日韩字符与字母数字。"""
    return re.sub(r"[^\w\u4e00-\u9fff]+", "", text, flags=re.UNICODE).lower()


def char_ngrams(text: str, n: int = 8) -> Counter[str]:
    s = normalize(text)
    if len(s) < n:
        return Counter()
    return Counter(s[i : i + n] for i in range(len(s) - n + 1))


def ngram_overlap_ratio(a: str, b: str, n: int = 8) -> float:
    """A 中有多大比例（按 n-gram 计）同时出现在 B 中。

    n=8 时对「顺手改几个词」高度敏感：改写少量词就会大幅降低重合率。
    但对「打散语序的重述」不够敏感 —— 所以它只是多项指标之一。
    """
    ga, gb = char_ngrams(a, n), char_ngrams(b, n)
    if not ga:
        return 0.0
    total_a = sum(ga.values())
    shared = sum(min(cnt, gb.get(gram, 0)) for gram, cnt in ga.items())
    return shared / total_a


def longest_common_substring_ratio(a: str, b: str) -> float:
    """最长公共子串占较短文本的比例。用于揪出整段照搬。"""
    sa, sb = normalize(a), normalize(b)
    if not sa or not sb:
        return 0.0
    shorter = min(len(sa), len(sb))
    # 滚动数组 DP，O(len(a)*len(b)) 时间、O(len(b)) 空间
    prev = [0] * (len(sb) + 1)
    best = 0
    for i in range(1, len(sa) + 1):
        cur = [0] * (len(sb) + 1)
        ai = sa[i - 1]
        for j in range(1, len(sb) + 1):
            if ai == sb[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best / shorter


def name_overlap(a_names: list[str], b_names: list[str]) -> float:
    """人物名重合率。

    ⚠️ 人名本身通常不受著作权保护，但**高重合的人名集合**是「这是同一部作品」
    的强信号，实务中会被当作情节与人物关系被沿用的证据。
    """
    sa, sb = {n.strip() for n in a_names if n.strip()}, {n.strip() for n in b_names if n.strip()}
    if not sa:
        return 0.0
    return len(sa & sb) / len(sa)


def beat_sequence_similarity(a: list[str], b: list[str]) -> float:
    """情节节点序列相似度（按二元组顺序匹配）。

    顺序比集合更重要 —— 情节的**具体排列**是受保护表达的核心。
    """
    if len(a) < 2 or len(b) < 2:
        return 0.0
    na = [normalize(x) for x in a]
    nb = [normalize(x) for x in b]
    seta = {(na[i], na[i + 1]) for i in range(len(na) - 1)}
    setb = {(nb[i], nb[i + 1]) for i in range(len(nb) - 1)}
    if not seta:
        return 0.0
    # 用集合交集衡量「顺序对内重复」；这里用子串存在性近似
    hits = sum(1 for x, y in seta if any(x in p and y in q for p, q in setb))
    return hits / len(seta)


# ---------------------------------------------------------------------- 报告


@dataclass(slots=True)
class SimilaritySignal:
    name: str
    value: float
    threshold: float
    detail: str = ""

    @property
    def exceeded(self) -> bool:
        return self.value > self.threshold


@dataclass(slots=True)
class OriginalityReport:
    risk: RiskLevel
    signals: list[SimilaritySignal] = field(default_factory=list)
    policy_warnings: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    source_note: str = ""

    @property
    def exceeded(self) -> list[SimilaritySignal]:
        return [s for s in self.signals if s.exceeded]

    def to_dict(self) -> dict:
        return {
            "risk": self.risk.value,
            "signals": [
                {
                    "name": s.name,
                    "value": round(s.value, 4),
                    "threshold": s.threshold,
                    "exceeded": s.exceeded,
                    "detail": s.detail,
                }
                for s in self.signals
            ],
            "policy_warnings": self.policy_warnings,
            "limitations": self.limitations,
            "source_note": self.source_note,
        }


DEFAULT_LIMITATIONS = [
    "自检只能发现文本层面的相似（人名、句子、情节序列）。",
    "「换皮但内核完全一致」的情况算法发现不了，必须人工复核。",
    "本报告是工程侧风控自检，不构成法律意见。",
    "最终是否侵权由法律判断；如需商用发行，建议取得专业法律意见。",
]


def check_originality(
    *,
    source_text: str,
    adapted_text: str,
    source_characters: list[str] | None = None,
    adapted_characters: list[str] | None = None,
    source_beats: list[str] | None = None,
    adapted_beats: list[str] | None = None,
    policy: AdaptationPolicy | None = None,
    source_note: str = "",
    ngram_size: int = 8,
) -> OriginalityReport:
    """计算输出与参考文本的相似度并给出风险等级。

    阈值经过校准，目的不是「合格线」，而是**报警线**：
    超过阈值就说明这里还明显像原作，需要继续重构或人工复核。
    """
    policy = policy or AdaptationPolicy()
    signals = [
        SimilaritySignal(
            "char_ngram_overlap",
            ngram_overlap_ratio(source_text, adapted_text, ngram_size),
            0.10,
            f"{ngram_size}-gram 重合率（顺手改几个词就会明显下降）",
        ),
        SimilaritySignal(
            "longest_common_substring",
            longest_common_substring_ratio(source_text, adapted_text),
            0.05,
            "最长公共子串占比（揪整段照搬）",
        ),
    ]

    if source_characters is not None and adapted_characters is not None:
        signals.append(
            SimilaritySignal(
                "character_name_overlap",
                name_overlap(source_characters, adapted_characters),
                0.10,
                "人物名重合率（高重合是「同一部作品」的强信号）",
            )
        )

    if source_beats and adapted_beats:
        signals.append(
            SimilaritySignal(
                "beat_sequence_similarity",
                beat_sequence_similarity(source_beats, adapted_beats),
                0.40,
                "情节节点顺序相似度（情节序列是受保护表达的核心）",
            )
        )

    exceeded = [s for s in signals if s.exceeded]
    if len(exceeded) >= 2:
        risk = RiskLevel.HIGH
    elif len(exceeded) == 1:
        risk = RiskLevel.MEDIUM
    elif not signals:
        risk = RiskLevel.UNKNOWN
    else:
        risk = RiskLevel.LOW

    # 策略本身的缺陷会把风险往上顶
    policy_warnings = policy.warnings()
    if policy.intensity is AdaptationIntensity.LIGHT and risk is RiskLevel.LOW:
        risk = RiskLevel.MEDIUM

    return OriginalityReport(
        risk=risk,
        signals=signals,
        policy_warnings=policy_warnings,
        limitations=list(DEFAULT_LIMITATIONS),
        source_note=source_note,
    )


# ---------------------------------------------------------------------- 提示词

REWRITE_SYSTEM_PROMPT = """你是故事改编引擎。任务是把参考文本转化为**独立的原创故事**。

铁律（违反任何一条都算失败）：
1. **人物全部重命名**，并置换其身份、年龄、职业或关系结构中的至少两项。
2. **情节节点必须重排或合并**，关键转折的实现方式必须换一种。
3. **台词从头创作**，不得参考原文句子 —— 只依据情节意图重写。
4. **场景与世界观语境必须迁移**（时代、地域、行业体系至少换一项）。
5. 允许保留的只有类型、题材与母题（如复仇、重生、救赎），这些属于思想范畴。

禁止事项：
- 禁止同义词替换式改写（换词不换句）。
- 禁止保留原文的段落顺序与场景划分。
- 禁止输出与原文高度重合的句子片段。

输出要求：
- 先给出人物对照表（原名 → 新名 → 设定变更点），便于人工核对。
- 再给出情节对照表（原标题节点 → 新情节节点 → 变更方式）。
- 最后给出改编后的故事骨架。

如果不确定某处是否可以保留，**选择改动**，并在输出中标注该处供人工复核。
"""


def build_rewrite_prompt(
    source_text: str,
    policy: AdaptationPolicy | None = None,
    *,
    max_chars: int = 12000,
) -> list[dict[str, str]]:
    """构造改编提示词。返回 messages 结构，可直接交给 LLM 适配层。

    `max_chars` 截断是为了控制单次上下文；长篇应按章节分别调用，
    而不是一次性塞进去（与规范 §4.2「不得一次性让 LLM 输出整部剧本」一致）。
    """
    policy = policy or AdaptationPolicy()
    kept = "、".join(policy.keep_motifs) if policy.keep_motifs else "（未指定）"
    user = f"""改动力度：{policy.intensity.value}
需要保留的母题：{kept}

请按下列顺序处理参考文本，并严格遵守系统提示中的铁律。

=== 参考文本（仅供理解，不得沿用其表达）===
{source_text[:max_chars]}
=== 参考文本结束 ===
"""
    return [
        {"role": "system", "content": REWRITE_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]
