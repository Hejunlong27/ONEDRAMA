"""文本分段器 —— 字幕方案的地基（规范 §11.2 / §11.4）。

## 为什么这个模块存在

IndexTTS-2.5 不返回时间戳（已实测确认）。所以字幕方案定案为
**「分段累加」**：自己控制分段边界 → 逐段合成 → ffprobe 实测每段时长
→ 累加得到绝对时间轴。

这个方案成立的前提是**分段边界必须由我们决定，且在标点处切**：

  - 在标点处切 → 每段是一个完整语块，段级时间戳对齐到句意，字幕可读
  - 切在词中间 → 段边界无意义，累加出来的时间轴对不齐语义

模型内部也会自己切段（`max_text_tokens_per_segment=120`，`interval_silence=200ms`），
但它切在哪里我们不知道。**我们先把文本切成小段、逐段送进去，
模型内部的切分就不会触发**（每段都在阈值内），边界完全可控。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: 分句标点，按「切分优先级」从高到低
_SENTENCE_END = "。！？!?…"
_CLAUSE = "；;：:"
_COMMA = "，,、"

#: 引号与括号：切分时要保证成对，不切开对白
_QUOTE_PAIRS = (("「", "」"), ("“", "”"), ("『", "』"), ("（", "）"), ("(", ")"))


@dataclass(slots=True)
class TextSegment:
    """一个待合成的文本段。"""

    index: int
    text: str
    #: 该段字符数（中文按字，英文按字符）
    char_count: int
    #: 切分原因，便于排查「为什么这里断了」
    reason: str = ""

    def __str__(self) -> str:
        return f"[{self.index}] ({self.char_count}字) {self.text[:30]}"


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def estimate_units(text: str) -> int:
    """估算 IndexTTS 的 token 消耗。

    中文字符通常 1 个字 ≈ 1 token；英文子词会多一些。
    这里给一个保守加权：中日韩字符 ×1.0，字母数字 ×0.4（按单词计），标点忽略。
    ⚠️ 这是近似值 —— 真实 token 数取决于模型 tokenizer。
       取保守值（宁可多切一段，也不要让模型自己切）。
    """
    units = 0.0
    word_buf = 0
    for ch in text:
        if _is_cjk(ch):
            units += 1.0
            word_buf = 0
        elif ch.isalnum():
            word_buf += 1
        else:
            if word_buf:
                units += max(1.0, word_buf * 0.4)
                word_buf = 0
    if word_buf:
        units += max(1.0, word_buf * 0.4)
    return int(round(units))


def split_text(
    text: str,
    *,
    max_units: int = 100,
    min_units: int = 8,
) -> list[TextSegment]:
    """把长文本切成适合逐段合成的语块。

    Args:
        max_units: 单段上限（保守取 100，低于模型默认的 120，
                   以确保模型内部不会再自行切分）
        min_units: 单段下限；低于它不单独成段（避免碎片段）

    切分优先级：句末标点 → 分号/冒号 → 逗号 → 硬切（最后手段）
    """
    text = (text or "").strip()
    if not text:
        return []

    segments: list[TextSegment] = []
    buf = ""
    reason = ""
    #: 硬上限：超过它无论如何都要切，避免无标点长串把一段撑爆
    hard_limit = int(max_units * 1.6)

    def flush(r: str) -> None:
        nonlocal buf, reason
        s = buf.strip()
        if s:
            segments.append(
                TextSegment(
                    index=len(segments) + 1,
                    text=s,
                    char_count=len(s),
                    reason=r or reason or "auto",
                )
            )
        buf = ""
        reason = ""

    for ch in text:
        buf += ch
        units = estimate_units(buf)

        if units < max_units:
            # 未到上限：只在句末标点处提前断句（保持语块完整）
            if ch in _SENTENCE_END and units >= min_units:
                flush("sentence_end")
            continue

        # 已到上限：优先在标点处断。
        # ★ 关键：**不要一超限就硬切** —— 那会让绝大多数段都切在词中间，
        #   段级时间戳就失去语义意义，字幕也就没法用了。
        #   正确做法是继续吃到最近一个标点，用 hard_limit 兜底。
        if ch in _SENTENCE_END:
            flush("sentence_end")
        elif ch in _CLAUSE:
            flush("clause")
        elif ch in _COMMA:
            flush("comma_at_limit")
        elif units >= hard_limit:
            flush("hard_cut_at_hard_limit")

    flush("tail")

    # 合并过短的尾段，避免出现「嗯。」这种碎片
    if len(segments) >= 2 and estimate_units(segments[-1].text) < min_units:
        tail = segments.pop()
        prev = segments[-1]
        prev.text = prev.text + tail.text
        prev.char_count = len(prev.text)
        prev.reason += "+merged_tail"

    # 重排索引
    for i, seg in enumerate(segments, start=1):
        seg.index = i
    return segments


def has_unbalanced_quotes(text: str) -> bool:
    """检查引号是否成对 —— 切开对白会导致模型语气断层。"""
    for left, right in _QUOTE_PAIRS:
        if text.count(left) != text.count(right):
            return True
    return False


def split_respecting_quotes(
    text: str, *, max_units: int = 100, min_units: int = 8
) -> list[TextSegment]:
    """先按标点切，再修复「把对白切开」的段。

    如果某段引号不成对，就把它与下一段合并 —— 宁可某段超长
    （模型内部会处理），也不要把一句对白劈成两半。
    """
    segs = split_text(text, max_units=max_units, min_units=min_units)
    if len(segs) < 2:
        return segs

    merged: list[TextSegment] = []
    pending = ""
    for seg in segs:
        candidate = pending + seg.text
        if pending and not has_unbalanced_quotes(candidate):
            merged.append(
                TextSegment(
                    index=0,
                    text=candidate,
                    char_count=len(candidate),
                    reason=seg.reason + "+quote_merge",
                )
            )
            pending = ""
        elif pending:
            pending = candidate
        elif has_unbalanced_quotes(seg.text):
            pending = seg.text
        else:
            merged.append(seg)

    if pending:
        if merged:
            merged[-1].text += pending
            merged[-1].char_count = len(merged[-1].text)
            merged[-1].reason += "+quote_tail"
        else:
            merged.append(TextSegment(0, pending, len(pending), "quote_only"))

    for i, seg in enumerate(merged, start=1):
        seg.index = i
    return merged


def segment_stats(segments: list[TextSegment]) -> dict:
    if not segments:
        return {"count": 0}
    units = [estimate_units(s.text) for s in segments]
    return {
        "count": len(segments),
        "total_chars": sum(s.char_count for s in segments),
        "max_units": max(units),
        "min_units": min(units),
        "avg_units": round(sum(units) / len(units), 1),
        "unbalanced_quote_segments": sum(
            1 for s in segments if has_unbalanced_quotes(s.text)
        ),
    }
