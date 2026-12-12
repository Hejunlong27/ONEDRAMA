"""节奏模型（解说漫剧专用）。

## 为什么要单独一层

boss 反馈「剧情不够紧凑，解说漫剧节奏要快、爽感明确」。实测诊断当前样片：

| 指标 | 实测 | 解说漫剧应有 |
|---|---|---|
| 平均镜头时长 | **3.55 s** | 1.5–3.0 s |
| 最短镜头 | **3.00 s** | ≤ 1.2 s（要有快切） |
| 纯画面镜头占比 | **65%**（11/17） | < 15%（旁白要贯穿） |
| 时长分布 | 11 个固定 3.00 s + 6 个 3.3–7.6 s | 快慢交替，有明显对比 |

**根因**：镜头时长是**写死的常量**（纯画面统一 3.0 s），既没有节奏档位，
也没有"快慢对比"。观众感觉平，是因为整片只有一种速度。

## 一个容易被忽略的点

节奏不是「把所有镜头都变短」。全片都快 = 没有快。

真正的节奏是**对比**：大部分镜头 2–3 秒，关键冲击点 1 秒，情绪点 5–6 秒。
所以本模块给的是**档位表**，而不是一个平均值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Pacing(str, Enum):
    """镜头节奏档位。数值是「目标时长（秒）」。"""

    HOOK = "hook"      # 开场钩子：极短，抓注意力
    FAST = "fast"      # 快切：冲突/动作/信息密集
    NORMAL = "normal"  # 常规叙事
    BEAT = "beat"      # 情绪停留：让观众消化
    HOLD = "hold"      # 长停留：收束、悬念、片尾钩子

    @property
    def wants_motion(self) -> bool:
        """短视频给「无运动」硬切，长停留才用缓慢推拉。

        - 快切（≤2 s）：Ken Burns 的位移量小到看不出来，反而增加渲染成本
          和糊感 —— 直接静态帧更锐利
        - 长镜头：缓慢推拉才有意义，能撑住时长
        """
        return self in (Pacing.BEAT, Pacing.HOLD)


@dataclass(slots=True)
class PacingProfile:
    """节奏配置。做成数据，方便按题材切换而不用改代码。"""

    name: str
    durations: dict[Pacing, float]
    #: 目标：有旁白的镜头占比
    narration_coverage: float
    #: 校验用的目标区间
    avg_shot_range: tuple[float, float]
    #: 全片至少要有这么多「快切」镜头
    min_fast_shots_ratio: float = 0.15

    def seconds(self, p: Pacing) -> float:
        return self.durations[p]


#: ★ 解说漫剧（默认）。特点：快、旁白贯穿、关键点极短
EXPLAINER_DRAMA = PacingProfile(
    name="explainer_drama",
    durations={
        Pacing.HOOK: 1.2,
        Pacing.FAST: 1.8,
        Pacing.NORMAL: 2.8,
        Pacing.BEAT: 4.2,
        Pacing.HOLD: 5.5,
    },
    narration_coverage=0.90,
    avg_shot_range=(1.8, 3.0),
    min_fast_shots_ratio=0.20,
)

#: 情绪向（慢一些，留白多）
EMOTIONAL_DRAMA = PacingProfile(
    name="emotional_drama",
    durations={
        Pacing.HOOK: 1.5, Pacing.FAST: 2.2, Pacing.NORMAL: 3.5,
        Pacing.BEAT: 5.5, Pacing.HOLD: 7.5,
    },
    narration_coverage=0.80,
    avg_shot_range=(2.5, 4.5),
    min_fast_shots_ratio=0.10,
)

#: 信息向（更快，密）
INFO_DENSE = PacingProfile(
    name="info_dense",
    durations={
        Pacing.HOOK: 1.0, Pacing.FAST: 1.5, Pacing.NORMAL: 2.2,
        Pacing.BEAT: 3.5, Pacing.HOLD: 4.5,
    },
    narration_coverage=0.95,
    avg_shot_range=(1.5, 2.5),
    min_fast_shots_ratio=0.30,
)

PROFILES = {
    p.name: p
    for p in (EXPLAINER_DRAMA, EMOTIONAL_DRAMA, INFO_DENSE)
}
DEFAULT_PROFILE = EXPLAINER_DRAMA.name


# ---------------------------------------------------------------------- 分配


@dataclass(slots=True)
class PacingAssignment:
    shot_id: str
    pacing: Pacing
    seconds: float
    reason: str


def assign_pacing(
    shots: list,
    *,
    profile: PacingProfile = EXPLAINER_DRAMA,
    scene_ids: list[str] | None = None,
) -> list[PacingAssignment]:
    """按叙事位置与重要性给每个镜头分配节奏档位。

    规则（优先级从高到低）：

      1. **全片第 1 个镜头** → HOOK —— 开场必须抓人
      2. **有对白的镜头** → BEAT —— 台词需要呼吸，不能快切
      3. **场景首个镜头** → FAST —— 快速切入新场景
      4. **场景末尾镜头** → HOLD —— 收束 / 留悬念
      5. **高叙事价值（≥0.75）** → FAST —— 高潮用快切制造冲击
      6. **低叙事价值（≤0.4）** → NORMAL —— 过渡
      7. 其余 → NORMAL

    ⚠️ 这是**启发式**。真实项目里「哪里该快」应由编剧/导演判断。
       启发式的作用是让流程先跑起来，且**输出可人工覆盖**。
    """
    if not shots:
        return []

    scene_ids = scene_ids or [getattr(s, "scene_id", "") for s in shots]
    out: list[PacingAssignment] = []

    # 找出每个场景的首尾位置
    first_idx: dict[str, int] = {}
    last_idx: dict[str, int] = {}
    for i, sid in enumerate(scene_ids):
        first_idx.setdefault(sid, i)
        last_idx[sid] = i

    for i, shot in enumerate(shots):
        sid = scene_ids[i]
        importance = float(getattr(shot, "narrative_importance", 0.5))
        has_dialogue = bool(getattr(shot, "has_dialogue", False))

        if i == 0:
            pacing, reason = Pacing.HOOK, "全片开场"
        elif has_dialogue:
            pacing, reason = Pacing.BEAT, "有对白，需留呼吸"
        elif i == first_idx.get(sid) and i != 0:
            pacing, reason = Pacing.FAST, "场景切入"
        elif i == last_idx.get(sid) and last_idx[sid] != first_idx.get(sid):
            pacing, reason = Pacing.HOLD, "场景收束"
        elif importance >= 0.75:
            pacing, reason = Pacing.FAST, f"高叙事价值 {importance:.2f}"
        elif importance <= 0.40:
            pacing, reason = Pacing.NORMAL, f"过渡 {importance:.2f}"
        else:
            pacing, reason = Pacing.NORMAL, "常规"

        # ---- 保证全片有足够的快切（否则又会变平）
        out.append(PacingAssignment(shot.shot_id, pacing,
                                    profile.seconds(pacing), reason))

    _ensure_fast_ratio(out, profile)
    return out


def _ensure_fast_ratio(assignments: list[PacingAssignment], profile: PacingProfile) -> None:
    """如果快切镜头不足，把一部分 NORMAL 降档为 FAST。

    ★ 这一步是刻意的：节奏模型最容易的失败模式不是「太慢」，
      而是**所有镜头都被判成 NORMAL** —— 那和写死常量没区别。
    """
    if not assignments:
        return
    need = int(len(assignments) * profile.min_fast_shots_ratio)
    have = sum(1 for a in assignments if a.pacing in (Pacing.HOOK, Pacing.FAST))
    if have >= need:
        return

    candidates = [a for a in assignments if a.pacing is Pacing.NORMAL]
    # 优先让中段变快（开场已经够抓人，中段最容易拖）
    candidates.sort(key=lambda a: 0 if 0 < assignments.index(a) < len(assignments) - 1 else 1)
    for a in candidates[: need - have]:
        a.pacing = Pacing.FAST
        a.seconds = profile.seconds(Pacing.FAST)
        a.reason += " + 补齐快切比例"


def apply_pacing_to_shots(
    shots: list,
    *,
    profile: PacingProfile = EXPLAINER_DRAMA,
) -> list[PacingAssignment]:
    """把节奏档位写回 `ShotPlan.duration_target_seconds` 与 motion 建议。

    返回分配记录，供报告使用。
    """
    assigns = assign_pacing(shots, profile=profile)
    by_id = {a.shot_id: a for a in assigns}
    for shot in shots:
        a = by_id.get(shot.shot_id)
        if a is None:
            continue
        shot.duration_target_seconds = a.seconds
        try:
            shot.pacing = a.pacing.value  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
    return assigns


def pacing_stats(assignments: list[PacingAssignment]) -> dict:
    if not assignments:
        return {"count": 0}
    total = sum(a.seconds for a in assignments)
    dist: dict[str, int] = {}
    for a in assignments:
        dist[a.pacing.value] = dist.get(a.pacing.value, 0) + 1
    fast = sum(1 for a in assignments if a.pacing in (Pacing.HOOK, Pacing.FAST))
    return {
        "count": len(assignments),
        "total_seconds": round(total, 2),
        "avg_shot_seconds": round(total / len(assignments), 2),
        "min_seconds": round(min(a.seconds for a in assignments), 2),
        "max_seconds": round(max(a.seconds for a in assignments), 2),
        "distribution": dist,
        "fast_ratio": round(fast / len(assignments), 3),
    }
