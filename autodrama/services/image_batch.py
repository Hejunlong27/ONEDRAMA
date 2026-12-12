"""并发出图调度（主力方案）。

## 方案来源

实测结论（见 `docs/IMAGE_THROUGHPUT_STRATEGY.md`）：

| 方案 | 4 镜头 | 积分 | 稳定性 |
|---|---|---|---|
| 串行 i2i | ~160 s | 0 | 高 |
| **并发 i2i** | **~39 s** | **0** | 高 |
| 4K 宫格 | 75 s | −2 | 格数不稳 |

所以主力选**并发 i2i**：更快、免费、稳、分辨率够。

## 每个镜头做什么

    1. **i2i**，参考图按 `shot_size` 从「角色参考图组」里选 ← 主路径
    2. 视觉模型自动质检（性别/发色/义眼/服装/画风/构图）
    3. 不合格 → 重生成（最多 max_attempts 次）
    4. i2i 技术失败 → t2i 兜底；再失败 → 纯色占位（不阻断成片）

**为什么是「i2i + 多景别参考图」**（2026-10-18 三轮实测）：

| 方案 | 构图会变 | 角色保真 |
|---|---|---|
| i2i + 单张半身参考图 | ❌ 6/6 同一构图 | ✅ |
| t2i 直出（含场景动作） | ✅ | ❌ 质检 0/13 |
| **i2i + 按景别选参考图** | ✅ 四景别明显不同 | ✅ 质检 4/4 |

关键认识：**参考图决定构图**。所以不是去和 i2i 的构图倾向对抗
（提示词压不过参考图，CLI 也没有权重参数），而是**给每个景别准备
取景范围匹配的参考图**。参考图组由 `character_refs.py` 生成。

**关键**：全程无人工。质检用 `qwen3-vl-plus`，成本约 2700 tokens/次。
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from autodrama.providers.image.dreamina import DreaminaImageProvider
from autodrama.services.image_qc import ImageQC


@dataclass(slots=True)
class ShotImageTask:
    shot_id: str
    prompt: str
    #: 中文旁白（仅用于日志）
    text: str = ""
    #: ★ 本镜专用的角色参考图（按景别从参考图组里选）。
    #:   参考图决定构图 —— 想让构图随景别变，就得给它对应取景的参考图。
    ref_image: Path | None = None
    allow_i2i: bool = True


@dataclass(slots=True)
class ShotImageResult:
    shot_id: str
    ok: bool
    path: Path | None = None
    method: str = ""          # i2i | t2i | fallback
    attempts: int = 0
    qc_passed: bool = False
    qc_reason: str = ""
    elapsed: float = 0.0
    error: str = ""
    #: ★ 逐次尝试记录 [{attempt, method, qc_passed, reason}]。
    #:   没有这个就无法回答"t2i 那次到底为什么没过" —— 最终理由会被
    #:   后续成功的那次覆盖，诊断信息就丢了。
    attempt_log: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "shot_id": self.shot_id, "ok": self.ok,
            "path": str(self.path) if self.path else None,
            "method": self.method, "attempts": self.attempts,
            "qc_passed": self.qc_passed, "qc_reason": self.qc_reason[:120],
            "elapsed": round(self.elapsed, 1), "error": self.error,
            "attempt_log": self.attempt_log,
        }


@dataclass(slots=True)
class BatchReport:
    results: list[ShotImageResult] = field(default_factory=list)
    wall_seconds: float = 0.0
    max_workers: int = 6

    def by_method(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.results:
            out[r.method or "failed"] = out.get(r.method or "failed", 0) + 1
        return out

    def first_attempt_methods(self) -> dict[str, int]:
        """首次尝试用了哪条路径 —— 用来判断主路径是否真的在用。"""
        out: dict[str, int] = {}
        for r in self.results:
            first = r.attempt_log[0]["method"] if r.attempt_log else "unknown"
            out[first] = out.get(first, 0) + 1
        return out

    def retried(self) -> int:
        return sum(1 for r in self.results if len(r.attempt_log) > 1)

    def summary(self) -> dict:
        ok = [r for r in self.results if r.ok]
        return {
            "shots": len(self.results),
            "ok": len(ok),
            "failed": len(self.results) - len(ok),
            "by_method": self.by_method(),
            "qc_passed": sum(1 for r in self.results if r.qc_passed),
            "qc_checked": sum(1 for r in self.results if r.qc_reason),
            "first_attempt": self.first_attempt_methods(),
            "retried": self.retried(),
            "wall_seconds": round(self.wall_seconds, 1),
            "max_workers": self.max_workers,
            "avg_per_shot": round(self.wall_seconds / max(1, len(self.results)), 2),
        }


def generate_shots_concurrent(
    provider: DreaminaImageProvider,
    tasks: list[ShotImageTask],
    *,
    base_image: Path | None,
    out_dir: str | Path,
    qc: ImageQC | None = None,
    character_spec: str = "",
    max_workers: int = 6,
    max_attempts: int = 2,
    fallback_color: str = "0x1b2a3a",
    poll_seconds: int = 600,
    on_done=None,
) -> BatchReport:
    """并发出图 + 自动质检 + 自动重试。

    Args:
        base_image: 角色基准图。有则走 i2i（保角色一致），无则直接 t2i。
        qc: 质检器。为 None 时跳过质检（会快一些，但不设防）。
        max_attempts: 每个镜头最多生成几次（含质检不通过后的重试）。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    report = BatchReport(max_workers=max_workers)
    lock = threading.Lock()
    t0 = time.time()
    done_count = 0

    def work(task: ShotImageTask) -> ShotImageResult:
        nonlocal done_count
        st = time.time()
        res = ShotImageResult(shot_id=task.shot_id, ok=False)

        for attempt in range(1, max_attempts + 1):
            res.attempts = attempt
            got = None

            # ---- ★ 路径策略（2026-10-18 三轮实测后定型）
            #
            #   主路径 i2i，但**参考图按景别选**（task.ref_image）。
            #   参考图决定构图，所以给它对应取景的参考图，构图就会跟着变。
            #
            #   走过的弯路，记在这里免得重蹈：
            #     ① i2i + 单张半身参考图 → 6/6 帧同一构图（参考图把构图锁死了，
            #        提示词写"特写/俯拍"、显式要求"不要沿用参考图构图"都没用，
            #        即梦 CLI 没有参考权重参数）
            #     ② t2i 主路径（含场景动作）→ 构图自由了，但角色保真崩了：
            #        13 镜的 t2i 质检 0/13 通过，被迫全部回退 i2i
            #     ③ 多景别参考图 + i2i → 构图四景别明显不同 + 质检 4/4 通过 ✅
            #
            #   t2i 只在 i2i **技术失败**时兜底（保证有图，不阻断成片）；
            #   它不做质检重试路径 —— 保真更差，重试没意义。
            ref = task.ref_image or base_image
            if ref is not None and task.allow_i2i:
                r = provider.edit(
                    _i2i_prompt(task.prompt), [ref], out,
                    tag=task.shot_id,
                    poll_seconds=poll_seconds, record_credit=False,
                )
                if r.ok and r.images:
                    got, res.method = r.images[0], "i2i"
                else:
                    res.error = r.error or "i2i failed"

            if got is None:
                r = provider.generate(
                    task.prompt, out, tag=f"{task.shot_id}_t2i",
                    poll_seconds=poll_seconds, record_credit=False,
                )
                if r.ok and r.images:
                    got, res.method = r.images[0], "t2i"
                else:
                    res.error = r.error or "t2i failed"

            if got is None:
                res.attempt_log.append({
                    "attempt": attempt, "method": "error",
                    "qc_passed": False, "reason": res.error[:160],
                })
                continue

            # ---- 自动质检
            if qc is not None and character_spec:
                v = qc.check_character(got, character_spec)
                res.qc_passed = v.passed
                res.qc_reason = v.reason or (v.error or "")
                res.attempt_log.append({
                    "attempt": attempt, "method": res.method,
                    "qc_passed": v.passed, "reason": res.qc_reason[:200],
                })
                if not v.passed and attempt < max_attempts:
                    # 不合格：删掉重来
                    try:
                        got.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
            else:
                res.attempt_log.append({
                    "attempt": attempt, "method": res.method,
                    "qc_passed": True, "reason": "未质检",
                })

            res.ok = True
            res.path = got
            res.elapsed = time.time() - st
            return res

        # ---- 最终兜底：占位图，保证成片不中断
        fb = _make_fallback(out / f"{task.shot_id}.png", fallback_color)
        res.ok = bool(fb)
        res.path = fb
        res.method = "fallback"
        res.elapsed = time.time() - st
        return res

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(work, t): t for t in tasks}
        for fut in as_completed(futures):
            r = fut.result()
            with lock:
                report.results.append(r)
                done_count += 1
                if on_done:
                    on_done(r, done_count, len(tasks))

    report.wall_seconds = time.time() - t0
    report.results.sort(key=lambda x: x.shot_id)
    return report


#: ★ i2i 必须显式要求换构图。
#: 实测：不加这句时，模型会沿用参考图的机位与景别，
#: 全片变成"同一张画、只换背景"（角色一致性满分，但画面是死的）。
_I2I_CAMERA_HINT = (
    "必须使用提示词中指定的景别与机位重新构图，不要沿用参考图的构图与角度；"
    "只严格保持角色的脸型、发型、发色、五官、服装与标志性特征不变。"
)


def _i2i_prompt(prompt: str) -> str:
    return f"{prompt}。{_I2I_CAMERA_HINT}"


def _make_fallback(path: Path, color: str) -> Path | None:
    import subprocess

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
             "-i", f"gradients=s=1920x1080:c0={color}:c1=0x0d0d12",
             "-frames:v", "1", "-threads", "1", "-filter_threads", "1", str(path)],
            check=True, capture_output=True, timeout=120,
        )
        return path
    except Exception:  # noqa: BLE001
        return None
