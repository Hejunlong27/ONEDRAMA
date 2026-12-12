"""干跑演示：一条完整任务流，不调用任何外部付费服务。

用途：
  1. 证明骨架**真的能跑**（而非只是「看起来能用」）
  2. 让 boss 一眼看到任务状态机、幂等、重试、成本账本的实际行为
  3. 作为后续接真实 provider 的行为基线

运行：
  ./.venv/Scripts/python.exe -m autodrama.sim.dry_run
"""

from __future__ import annotations

import json
from pathlib import Path

from autodrama.core.config import Capability, ComputeBackend, Settings
from autodrama.core.db import connect_memory
from autodrama.core.jobs import JobStore
from autodrama.core.states import JobState
from autodrama.services.cost_ledger import BudgetExceeded, CostEntry, CostLedger

SEP = "=" * 72


def _title(text: str) -> None:
    print(f"\n{SEP}\n{text}\n{SEP}")


def main() -> int:
    settings = Settings()
    settings.paths.ensure()

    conn = connect_memory()
    jobs = JobStore(conn)
    ledger = CostLedger(conn)

    project_id = "proj_demo_001"

    # ------------------------------------------------------------------ 1. 选型与算力位置
    _title("1. 当前模型绑定（迁移只改这里）")
    for cap in (Capability.TTS, Capability.IMAGE, Capability.VIDEO):
        b = settings.binding_for(cap)
        where = "云端工作流" if b.is_remote() else "本地推理"
        print(f"  {cap.value:6s} | {b.key:16s} | {where:10s} | {b.backend.value}")
        print(f"         └ 许可: {b.license_name}")

    print("\n  ★ 迁移演示：把 image 切到自租独占 GPU（业务代码零改动）")
    migrated = settings.migrate_backend(Capability.IMAGE, ComputeBackend.LOCAL_GPU)
    print(f"    迁移前: {settings.image.backend.value}")
    print(f"    迁移后: {migrated.image.backend.value}  (模型仍是 {migrated.image.key})")

    # ------------------------------------------------------------------ 2. 建任务 + 幂等
    _title("2. 任务创建与幂等保护")
    shots = ["shot_ch01_sc01_0001", "shot_ch01_sc01_0002", "shot_ch01_sc02_0001"]

    for i, shot in enumerate(shots, start=1):
        for cap, key in (
            (Capability.TTS, "tts"),
            (Capability.IMAGE, "image"),
            (Capability.VIDEO, "video"),
        ):
            j, created = jobs.create(
                job_type=key,
                idempotency_key=f"{project_id}:{shot}:{key}",
                project_id=project_id,
                target_type="shot",
                target_id=shot,
                max_attempts=2,
            )
            jobs.enqueue(j.id)
            if created:
                print(f"  新建  {shot} [{key}]")

    print(f"\n  当前任务统计: {jobs.stats(project_id)}")
    total_before = sum(jobs.stats(project_id).values())

    # ★ 幂等：重复提交同一批任务，不应产生新任务
    print("\n  ★ 重复提交同一批任务（模拟网络重试导致的重复请求）...")
    dup_new = 0
    for shot in shots:
        for key in ("tts", "image", "video"):
            _, created = jobs.create(
                job_type=key,
                idempotency_key=f"{project_id}:{shot}:{key}",
                project_id=project_id,
                max_attempts=2,
            )
            dup_new += int(created)
    total_after = sum(jobs.stats(project_id).values())
    print(f"    新增任务数: {dup_new}（期望 0）")
    print(f"    任务总数: {total_before} -> {total_after}")
    assert dup_new == 0 and total_before == total_after, "幂等保护失效！"
    print("    ✅ 幂等保护生效 —— 不会重复调用外部服务、不会重复扣费")

    # ------------------------------------------------------------------ 3. 执行 + 重试
    _title("3. 任务执行、失败与有限重试")

    # 每个 shot 的脚本：成功 / 第一次失败后成功 / 彻底失败
    plan: dict[str, str] = {
        "shot_ch01_sc01_0001": "ok",
        "shot_ch01_sc01_0002": "retry_then_ok",
        "shot_ch01_sc02_0001": "always_fail",
    }
    attempt_counter: dict[str, int] = {}

    while True:
        job = jobs.claim_next()
        if job is None:
            break
        jobs.start(job.id)
        attempt_counter[job.id] = attempt_counter.get(job.id, 0) + 1
        n = attempt_counter[job.id]
        behavior = plan.get(job.target_id or "", "ok")

        if behavior == "always_fail":
            error_code, error_msg = "bad_request", "工作流节点参数不匹配（不可原样重试）"
        elif behavior == "retry_then_ok" and n == 1:
            error_code, error_msg = "upstream_timeout", "上游超时（可重试）"
        else:
            error_code, error_msg = None, None

        jobs.add_attempt(
            job_id=job.id,
            attempt_number=n,
            provider=settings.binding_for(Capability(job.job_type)).key,
            provider_task_id=None if error_code else f"local:{job.id}",
            request={"job_type": job.job_type, "target": job.target_id},
            status="failed" if error_code else "succeeded",
            latency_ms=120 * n,
            error_code=error_code,
            error_message=error_msg,
        )

        if error_code is None:
            jobs.succeed(job.id)
            print(f"  ✅ {job.target_id} [{job.job_type}] 第 {n} 次尝试成功")
            continue

        # 不可重试错误 → 直接失败；可重试 → 看额度
        if error_code in ("bad_request",) or n >= job.max_attempts:
            jobs.mark_failed(job.id, error_code, error_msg)
            print(f"  ❌ {job.target_id} [{job.job_type}] 失败（{error_code}）")
        else:
            retried = jobs.retry_exhausted(job.id)
            print(
                f"  ⏳ {job.target_id} [{job.job_type}] {error_code} "
                f"→ retry_wait（退避 {JobStore.backoff_seconds(retried.attempt_count)}s，"
                f"额度 {retried.attempt_count}/{retried.max_attempts}）"
            )
            # 干跑：把退避时间人为置为已到期，避免真的等待
            conn.execute(
                "UPDATE jobs SET next_retry_at='2000-01-01T00:00:00+00:00' WHERE id=?",
                (job.id,),
            )

    print(f"\n  终态统计: {jobs.stats(project_id)}")

    # ------------------------------------------------------------------ 4. 成本账本
    _title("4. 成本账本与预算硬拦截")

    ledger.record(
        CostEntry(
            project_id=project_id,
            provider="indextts-2.5",
            service_type="tts",
            amount=0.0,
            currency="CNY",
            cost_type="actual",
            quantity=38.0,
            unit="seconds_audio",
            metadata="本地 GPU 自托管，边际成本 ~0",
        )
    )
    ledger.record(
        CostEntry(
            project_id=project_id,
            provider="runninghub",
            service_type="image_generation",
            amount=0.02,
            currency="CNY",
            cost_type="actual",
            quantity=3.0,
            unit="image",
        )
    )
    ledger.record(
        CostEntry(
            project_id=project_id,
            provider="runninghub",
            service_type="video_generation",
            amount=None,
            currency=None,
            cost_type="unknown",
            quantity=1.0,
            unit="clip",
            metadata="单价未实测（需充值后跑基准测试）",
        )
    )

    report = ledger.report(project_id)
    print(json.dumps(report, ensure_ascii=False, indent=2))

    print(
        f"\n  ⚠️ 注意 budget_is_complete={report['budget_is_complete']}："
        "\n     存在 unknown 项时，成本报告是**不完整**的 —— 系统明确告知这一点，"
        "\n     而不是把未知项当 0 让自己看起来达标。"
    )

    print("\n  ★ 预算硬拦截测试（上限 ¥0.05）：")
    try:
        ledger.assert_within_budget(project_id, limit=0.05, upcoming=0.10)
    except BudgetExceeded as exc:
        print(f"    🛑 已拦截: {exc}")
        print("    → 超过硬上限时停止创建新的付费任务（规范 §9.6 第 6 条）")

    # ------------------------------------------------------------------ 5. 恢复演练
    _title("5. 进度盘点")
    print(f"  项目任务分布: {jobs.stats(project_id)}")

    failed = conn.execute(
        "SELECT target_id, job_type, error_code FROM jobs WHERE status='failed'"
    ).fetchall()
    print(f"  失败任务（需人工介入或降级）: {len(failed)}")
    for row in failed:
        print(f"    - {row['target_id']} [{row['job_type']}] {row['error_code']}")

    print("\n干跑结束 —— 全流程未调用任何外部付费服务。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
