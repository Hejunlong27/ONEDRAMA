"""节奏校验器。

## 为什么需要一个校验器

节奏问题是**软性**的 —— 不会报错、不会崩，但成片就是不好看。
如果只靠"我配了个节奏模型"，下次改参数或换题材时很可能悄悄退化成
「所有镜头一样长」而没人发现。

所以把「什么是紧凑」写成**可判定的检查项**，每次生产都自动跑，
不通过就给出**具体该改哪里**，而不是一句"节奏不好"。

规范 §12.4 的质量门只查技术指标（分辨率/时长/音轨），
本模块补的是**叙事节奏**这一层。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from autodrama.services.pacing import DEFAULT_PROFILE, PROFILES, Pacing, PacingProfile


@dataclass(slots=True)
class PacingCheck:
    name: str
    ok: bool
    detail: str
    severity: str = "error"   # error | warning
    #: 不通过时给出的具体修正方向
    fix_hint: str = ""


@dataclass(slots=True)
class PacingReport:
    profile: str
    checks: list[PacingCheck] = field(default_factory=list)
    stats: dict = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(c.ok for c in self.checks if c.severity == "error")

    @property
    def failures(self) -> list[PacingCheck]:
        return [c for c in self.checks if not c.ok]

    def to_dict(self) -> dict:
        return {
            "profile": self.profile,
            "passed": self.passed,
            "stats": self.stats,
            "checks": [
                {"name": c.name, "ok": c.ok, "severity": c.severity,
                 "detail": c.detail, "fix_hint": c.fix_hint}
                for c in self.checks
            ],
        }


@dataclass(slots=True)
class ShotPacing:
    """校验器的输入：一个镜头的节奏事实。"""

    shot_id: str
    seconds: float
    has_narration: bool
    scene_id: str = ""
    pacing: str = ""


def check_pacing(
    shots: list[ShotPacing],
    *,
    profile: PacingProfile | None = None,
    opening_seconds: float = 5.0,
    max_consecutive_silent: int = 2,
) -> PacingReport:
    """对一条时间线做节奏体检。

    Args:
        shots: 按时间顺序排列的镜头
        opening_seconds: 开场多少秒内必须出现旁白
        max_consecutive_silent: 最长允许的连续纯画面镜头数
    """
    prof = profile or PROFILES[DEFAULT_PROFILE]
    rep = PacingReport(profile=prof.name)

    if not shots:
        rep.checks.append(PacingCheck("non_empty", False, "没有镜头", "error",
                                      "检查上游镜头规划是否产出为空"))
        return rep

    durs = [s.seconds for s in shots]
    total = sum(durs)
    avg = total / len(shots)
    narrated = [s for s in shots if s.has_narration]
    coverage = len(narrated) / len(shots)
    fast_cut_max = prof.seconds(Pacing.FAST) * 1.05
    fast_like = [s for s in shots if s.seconds <= fast_cut_max]

    rep.stats = {
        "shots": len(shots),
        "total_seconds": round(total, 2),
        "avg_shot_seconds": round(avg, 2),
        "min_seconds": round(min(durs), 2),
        "max_seconds": round(max(durs), 2),
        "narration_coverage": round(coverage, 3),
        "duration_stdev": round(statistics.pstdev(durs), 2) if len(durs) > 1 else 0.0,
        "fast_ratio": round(len(fast_like) / len(shots), 3),
    }

    # ---- 1. 平均镜头时长
    lo, hi = prof.avg_shot_range
    rep.checks.append(PacingCheck(
        "avg_shot_duration", lo <= avg <= hi,
        f"平均 {avg:.2f}s（目标 {lo}–{hi}s，档位表 {prof.name}）",
        fix_hint=(
            f"平均偏{'长' if avg > hi else '短'}。缩短方向：把 pacing=NORMAL 的镜头降为 FAST；"
            f"或减少纯画面镜头（它们的时长由节奏档位决定，不受音频约束）。"
        ),
    ))

    # ---- 2. 旁白覆盖率
    rep.checks.append(PacingCheck(
        "narration_coverage", coverage >= prof.narration_coverage,
        f"旁白覆盖 {coverage:.0%}（目标 ≥{prof.narration_coverage:.0%}）",
        fix_hint=(
            "纯画面镜头过多 —— 解说漫剧靠旁白推进。"
            "改法：让镜头数向旁白段数对齐（一个镜头配一段旁白），"
            "或在 S4 阶段要求每镜头都有解说词。"
        ),
    ))

    # ---- 3. 必须存在快切
    fast_min = prof.seconds(Pacing.FAST)
    rep.checks.append(PacingCheck(
        "has_fast_cuts", min(durs) <= fast_min + 0.05,
        f"最短镜头 {min(durs):.2f}s（需 ≤ {fast_min + 0.05:.2f}s 才算有快切）",
        fix_hint=(
            "全片没有快切 = 没有冲击力。节奏模型会把开场与高潮判为 FAST；"
            "若仍无快切，检查是否所有镜头都被对白/音频时长绑住了。"
        ),
    ))

    # ---- 4. 快切比例
    ratio = len(fast_like) / len(shots)
    rep.checks.append(PacingCheck(
        "fast_ratio", ratio >= prof.min_fast_shots_ratio,
        f"快切占比 {ratio:.0%}（目标 ≥{prof.min_fast_shots_ratio:.0%}）",
        severity="warning",
        fix_hint="适当增加冲突/动作镜头的数量，或把它们判为 FAST。",
    ))

    # ---- 5. 时长要有对比（不能全一样）
    stdev = statistics.pstdev(durs) if len(durs) > 1 else 0.0
    rep.checks.append(PacingCheck(
        "duration_variance", stdev >= 0.5,
        f"时长标准差 {stdev:.2f}s（需 ≥0.5 才有快慢对比）",
        fix_hint=(
            "★ 这是「平」的最直接信号：所有镜头长度接近。"
            "检查是否仍在使用固定时长常量，而不是按 pacing 档位给时长。"
        ),
    ))

    # ---- 6. 最长连续纯画面
    longest = run = 0
    for s in shots:
        run = 0 if s.has_narration else run + 1
        longest = max(longest, run)
    rep.checks.append(PacingCheck(
        "no_long_silent_run", longest <= max_consecutive_silent,
        f"最长连续纯画面 {longest} 个镜头（允许 ≤{max_consecutive_silent}）",
        fix_hint="连续空镜会让观众出戏。把旁白重新分配到这些镜头上，或合并镜头。",
    ))

    # ---- 7. 开场必须有旁白（钩子）
    t = 0.0
    opening_has_narration = False
    for s in shots:
        if t >= opening_seconds:
            break
        if s.has_narration:
            opening_has_narration = True
            break
        t += s.seconds
    rep.checks.append(PacingCheck(
        "opening_hook", opening_has_narration,
        f"开场 {opening_seconds:.0f}s 内{'有' if opening_has_narration else '没有'}旁白",
        fix_hint=(
            "解说漫剧必须开口就抓人。把第一段旁白提前，"
            "或让第 1 个镜头就带解说（pacing=HOOK）。"
        ),
    ))

    return rep
