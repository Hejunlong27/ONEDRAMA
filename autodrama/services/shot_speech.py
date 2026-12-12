"""把场景旁白分配到镜头（故事引擎 → TTS 的桥）。

## 为什么需要这一层

故事引擎产出的是「场景级 `script_text`」+「若干个镜头」，
而 TTS 是逐段合成的。两者之间需要一个明确的映射规则：

  - 旁白段数 **少于** 镜头数 → 部分镜头是**纯画面**（无旁白），
    静音镜头要**分散**在场景里，不能全堆在末尾
  - 旁白段数 **多于** 镜头数 → 相邻段合并给同一镜头（画面停留，旁白连续）

规则显式写出来，不靠隐式兜底 —— 否则时间线长度会对不上，成片出现空镜或截断。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from autodrama.providers.tts.segmenter import TextSegment, split_respecting_quotes


@dataclass(slots=True)
class ShotSpeech:
    """某个镜头的旁白分配结果。"""

    shot_id: str
    #: 该镜头要念的文本；空串表示纯画面镜头
    text: str = ""
    segments: list[TextSegment] = field(default_factory=list)

    @property
    def is_silent(self) -> bool:
        return not self.text.strip()


def assign_text_to_shots(
    script_text: str,
    shot_ids: list[str],
    *,
    max_units: int = 100,
    min_units: int = 8,
) -> list[ShotSpeech]:
    """把一段场景旁白分配到该场景的镜头上。

    分配策略：按比例把旁白段映射到镜头序号，**保证旁白连续**——
    第 i 段旁白落在第 `i * n_shots // n_segs` 个镜头上。
    这样段数少时静音镜头会分散开，段数多时相邻段自然归到同一镜头。
    """
    if not shot_ids:
        return []
    if not script_text.strip():
        return [ShotSpeech(shot_id=sid) for sid in shot_ids]

    segs = split_respecting_quotes(script_text, max_units=max_units, min_units=min_units)
    n_shots, n_segs = len(shot_ids), len(segs)

    groups: list[list[TextSegment]] = [[] for _ in range(n_shots)]
    for i, seg in enumerate(segs):
        slot = min(n_shots - 1, i * n_shots // max(1, n_segs))
        groups[slot].append(seg)

    out: list[ShotSpeech] = []
    for sid, group in zip(shot_ids, groups):
        text = "".join(s.text for s in group).strip()
        out.append(ShotSpeech(shot_id=sid, text=text, segments=group))
    return out


def allocation_stats(assignments: list[ShotSpeech]) -> dict:
    silent = [a for a in assignments if a.is_silent]
    return {
        "shots": len(assignments),
        "with_narration": len(assignments) - len(silent),
        "silent": len(silent),
        "silent_shot_ids": [a.shot_id for a in silent],
        "total_chars": sum(len(a.text) for a in assignments),
    }
