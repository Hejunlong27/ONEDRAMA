"""任务编排单测（规范 §16.1：幂等键冲突 / 状态转换；§7.3 恢复）。"""

from __future__ import annotations

import pytest

from autodrama.core.db import connect_memory
from autodrama.core.jobs import JobStore, _redact
from autodrama.core.states import JobState


@pytest.fixture()
def store() -> JobStore:
    return JobStore(connect_memory())


def test_create_then_idempotent_second_call_returns_same_job(store: JobStore):
    job1, created1 = store.create(job_type="tts", idempotency_key="k1", project_id="p1")
    job2, created2 = store.create(job_type="tts", idempotency_key="k1", project_id="p1")

    assert created1 is True
    assert created2 is False, "重复提交必须复用已有任务，否则会重复扣费"
    assert job1.id == job2.id


def test_idempotency_key_can_be_reused_after_terminal_state(store: JobStore):
    job, _ = store.create(job_type="tts", idempotency_key="k2")
    store.enqueue(job.id)
    store.start(job.id)
    store.succeed(job.id)

    job2, created = store.create(job_type="tts", idempotency_key="k2")
    assert created is True
    assert job2.id != job.id, "已终结的任务不应阻塞同键的新任务"


def test_full_lifecycle(store: JobStore):
    job, _ = store.create(job_type="image", idempotency_key="k3")
    assert job.status is JobState.PENDING

    assert store.enqueue(job.id).status is JobState.QUEUED
    assert store.start(job.id).status is JobState.RUNNING
    assert store.succeed(job.id).status is JobState.SUCCEEDED


def test_retry_backoff_is_finite(store: JobStore):
    job, _ = store.create(job_type="video", idempotency_key="k4", max_attempts=5)
    store.enqueue(job.id)
    store.start(job.id)
    retried = store.retry_exhausted(job.id)

    assert retried.status is JobState.RETRY_WAIT
    assert retried.attempt_count == 1
    assert retried.next_retry_at is not None

    # 退避表用尽后取末位，不无限增长（规范 §7.4 禁止无限重试）
    assert JobStore.backoff_seconds(1) == 8
    assert JobStore.backoff_seconds(3) == 32
    assert JobStore.backoff_seconds(99) == 90


def test_attempts_are_recorded_individually(store: JobStore):
    job, _ = store.create(job_type="video", idempotency_key="k5")
    for n in (1, 2):
        store.add_attempt(
            job_id=job.id,
            attempt_number=n,
            provider="runninghub",
            provider_task_id=f"t{n}",
            request={"workflowId": "wf-1"},
            status="failed",
            error_code="timeout",
        )
    rows = store.attempts(job.id)
    assert len(rows) == 2
    assert [r["attempt_number"] for r in rows] == [1, 2]


def test_secrets_are_redacted_before_persisting(store: JobStore):
    job, _ = store.create(job_type="video", idempotency_key="k6")
    store.add_attempt(
        job_id=job.id,
        attempt_number=1,
        request={"apiKey": "super-secret-value", "nested": {"token": "abc"}},
    )
    raw = store.attempts(job.id)[0]["request_json"]
    assert "super-secret-value" not in raw
    assert "abc" not in raw
    assert "REDACTED" in raw


def test_redact_handles_none_and_nested():
    assert _redact(None) is None
    out = _redact({"Authorization": "Bearer x", "ok": "keep", "d": {"password": "p"}})
    assert out["ok"] == "keep"
    assert out["Authorization"] == "***REDACTED***"
    assert out["d"]["password"] == "***REDACTED***"


def test_claim_next_respects_priority(store: JobStore):
    low, _ = store.create(job_type="a", idempotency_key="low", priority=200)
    high, _ = store.create(job_type="b", idempotency_key="high", priority=10)
    store.enqueue(low.id)
    store.enqueue(high.id)

    claimed = store.claim_next()
    assert claimed is not None and claimed.id == high.id, "优先级数字小的先出队"


def test_claim_next_skips_unmatured_retry(store: JobStore):
    job, _ = store.create(job_type="a", idempotency_key="r1")
    store.enqueue(job.id)
    store.start(job.id)
    store.retry_exhausted(job.id)

    # retry_wait 且退避时间未到 → 不应被取出
    assert store.claim_next() is None


def test_claim_next_picks_up_matured_retry(store: JobStore):
    """退避到期的重试任务会被取出，且已回到 queued 状态。

    状态机规定 retry_wait -> running 非法，因此出队前必须先入队。
    """
    job, _ = store.create(job_type="a", idempotency_key="r2")
    store.enqueue(job.id)
    store.start(job.id)
    store.retry_exhausted(job.id)

    future = "2999-01-01T00:00:00+00:00"
    claimed = store.claim_next(now=future)
    assert claimed is not None and claimed.id == job.id
    assert claimed.status is JobState.QUEUED, "重试任务出队时必须先回到 queued"
    # 回到 queued 后可以正常 start，不会触发非法转移
    assert store.start(claimed.id).status is JobState.RUNNING


def test_recover_stale_finds_orphan_running_jobs(store: JobStore):
    """服务重启后，running 任务必须能被找回（规范 §7.2 第 10 条）。"""
    job, _ = store.create(job_type="video", idempotency_key="orphan")
    store.enqueue(job.id)
    store.start(job.id)

    recovered = store.recover_stale()
    assert len(recovered) == 1
    assert recovered[0].id == job.id
    # ★ 转入 retry_wait 而非直接 queued —— 必须先核对外部任务再决定是否重跑
    assert recovered[0].status is JobState.RETRY_WAIT


def test_stats_aggregates_by_status(store: JobStore):
    for i in range(3):
        j, _ = store.create(job_type="t", idempotency_key=f"s{i}", project_id="p")
        store.enqueue(j.id)
    stats = store.stats("p")
    assert stats.get(JobState.QUEUED.value) == 3
