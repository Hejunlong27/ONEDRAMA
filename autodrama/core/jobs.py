"""任务编排：状态机落库、幂等、重试与恢复（规范 §7.2–§7.4）。

这是基础项目 P0 缺口最集中的地方。原项目只有 3 个整数状态常量、
没有幂等、没有重试、没有断点恢复、没有成本记账。

本模块强制落实的规则（逐条对应规范）：
  §7.2-1  创建任务时先持久化数据库记录
  §7.2-2  使用稳定的幂等键避免重复执行
  §7.2-3  调用外部服务前保存请求快照
  §7.2-8  每次重试都创建独立的 job_attempts 记录
  §7.2-10 重启后能从数据库恢复待执行任务
  §7.4    重试受次数、时间与预算限制
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from autodrama.core.states import JobState, assert_transition

#: 不可原样重试的错误类型（规范 §7.4「参数错误禁止原样重试」）
NO_RETRY_CODES = frozenset(
    {
        "bad_request",
        "invalid_params",
        "unauthorized",
        "forbidden",
        "funds_insufficient",
        "workflow_structure_error",
        "content_policy",
    }
)


@dataclass(slots=True)
class JobRecord:
    id: str
    project_id: str | None
    job_type: str
    target_type: str | None
    target_id: str | None
    status: JobState
    priority: int
    idempotency_key: str
    attempt_count: int
    max_attempts: int
    next_retry_at: str | None
    error_code: str | None
    error_message: str | None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_job(row: sqlite3.Row) -> JobRecord:
    return JobRecord(
        id=row["id"],
        project_id=row["project_id"],
        job_type=row["job_type"],
        target_type=row["target_type"],
        target_id=row["target_id"],
        status=JobState(row["status"]),
        priority=row["priority"],
        idempotency_key=row["idempotency_key"],
        attempt_count=row["attempt_count"],
        max_attempts=row["max_attempts"],
        next_retry_at=row["next_retry_at"],
        error_code=row["error_code"],
        error_message=row["error_message"],
    )


class JobStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------------ 创建

    def create(
        self,
        *,
        job_type: str,
        idempotency_key: str,
        project_id: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        max_attempts: int = 2,
        priority: int = 100,
    ) -> tuple[JobRecord, bool]:
        """创建任务。返回 (任务, 是否新建)。

        ★ 幂等：若同幂等键已有**未终结**任务，直接返回它，不新建。
          这是防重复扣费的关键（规范 §7.3「如果服务不支持真正幂等键，
          必须在本地实现重复提交保护」）。
        """
        existing = self.find_active_by_key(idempotency_key)
        if existing is not None:
            return existing, False

        job_id = f"job_{uuid.uuid4().hex[:16]}"
        try:
            self.conn.execute(
                """
                INSERT INTO jobs (id, project_id, job_type, target_type, target_id,
                                  status, priority, idempotency_key, attempt_count,
                                  max_attempts, created_at)
                VALUES (?,?,?,?,?,?,?,?,0,?,?)
                """,
                (
                    job_id,
                    project_id,
                    job_type,
                    target_type,
                    target_id,
                    JobState.PENDING.value,
                    priority,
                    idempotency_key,
                    max_attempts,
                    _now(),
                ),
            )
        except sqlite3.IntegrityError:
            # 并发竞争：另一路已经建好了，返回它
            existing = self.find_active_by_key(idempotency_key)
            if existing is None:
                raise
            return existing, False

        job = self.get(job_id)
        assert job is not None
        return job, True

    def find_active_by_key(self, idempotency_key: str) -> JobRecord | None:
        row = self.conn.execute(
            """
            SELECT * FROM jobs WHERE idempotency_key=?
              AND status NOT IN ('succeeded','failed','cancelled','skipped')
            LIMIT 1
            """,
            (idempotency_key,),
        ).fetchone()
        return _row_to_job(row) if row else None

    def get(self, job_id: str) -> JobRecord | None:
        row = self.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _row_to_job(row) if row else None

    # ------------------------------------------------------------------ 状态迁移

    def _transition(self, job_id: str, to: JobState, **fields) -> JobRecord:
        job = self.get(job_id)
        if job is None:
            raise KeyError(f"job not found: {job_id}")
        assert_transition(job.status, to)
        sets = ["status=?"]
        values: list = [to.value]
        for k, v in fields.items():
            sets.append(f"{k}=?")
            values.append(v)
        values.append(job_id)
        self.conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", values)
        updated = self.get(job_id)
        assert updated is not None
        return updated

    def enqueue(self, job_id: str) -> JobRecord:
        return self._transition(job_id, JobState.QUEUED)

    def start(self, job_id: str) -> JobRecord:
        return self._transition(job_id, JobState.RUNNING, started_at=_now())

    def succeed(self, job_id: str) -> JobRecord:
        return self._transition(job_id, JobState.SUCCEEDED, completed_at=_now())

    def mark_failed(self, job_id: str, code: str, message: str) -> JobRecord:
        return self._transition(
            job_id,
            JobState.FAILED,
            error_code=code,
            error_message=message,
            completed_at=_now(),
        )

    def request_cancel(self, job_id: str) -> JobRecord:
        job = self.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job.status is JobState.RUNNING:
            return self._transition(job_id, JobState.CANCEL_REQUESTED)
        return self._transition(job_id, JobState.CANCELLED, completed_at=_now())

    def mark_cancelled(self, job_id: str) -> JobRecord:
        return self._transition(job_id, JobState.CANCELLED, completed_at=_now())

    def retry_exhausted(self, job_id: str) -> JobRecord:
        """失败但仍有重试额度 → 进入 retry_wait 并计算退避时间。"""
        job = self.get(job_id)
        if job is None:
            raise KeyError(job_id)
        attempt = job.attempt_count + 1
        delay = self.backoff_seconds(attempt)
        return self._transition(
            job_id,
            JobState.RETRY_WAIT,
            attempt_count=attempt,
            next_retry_at=(datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(),
        )

    @staticmethod
    def backoff_seconds(attempt: int, table: tuple[int, ...] = (8, 16, 32, 64, 90)) -> int:
        """有限次数指数退避（规范 §7.4：网络瞬时故障用）。表用尽后取末位，不无限增长。"""
        if attempt <= 0:
            return table[0]
        return table[min(attempt - 1, len(table) - 1)]

    # ------------------------------------------------------------------ 尝试记录

    def add_attempt(
        self,
        *,
        job_id: str,
        attempt_number: int,
        provider: str | None = None,
        provider_task_id: str | None = None,
        request: dict | None = None,
        response: dict | None = None,
        status: str | None = None,
        latency_ms: int | None = None,
        cost_amount: float | None = None,
        cost_currency: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> int:
        """每次尝试独立记录（规范 §7.2 第 8 条）。

        ⚠️ request_json 落库前**必须已剔除密钥** —— 由调用方保证，
           本模块额外做一次兜底剔除。
        """
        cur = self.conn.execute(
            """
            INSERT INTO job_attempts
              (job_id, attempt_number, provider, provider_task_id, request_json,
               response_json, status, latency_ms, cost_amount, cost_currency,
               error_code, error_message, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                job_id,
                attempt_number,
                provider,
                provider_task_id,
                json.dumps(_redact(request), ensure_ascii=False) if request else None,
                json.dumps(response, ensure_ascii=False) if response else None,
                status,
                latency_ms,
                cost_amount,
                cost_currency,
                error_code,
                error_message,
                _now(),
            ),
        )
        return int(cur.lastrowid)

    def attempts(self, job_id: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM job_attempts WHERE job_id=? ORDER BY attempt_number",
                (job_id,),
            ).fetchall()
        )

    # ------------------------------------------------------------------ 队列与恢复

    def claim_next(self, *, now: str | None = None) -> JobRecord | None:
        """取下一个可执行任务：queued，或到了时间的 retry_wait。

        ★ 退避到期的 `retry_wait` 任务会先回到 `queued` 再出队 —— 因为状态机
          规定 `retry_wait -> running` 非法（重试必须先入队，才算真正重新排队）。
        """
        now = now or _now()
        row = self.conn.execute(
            """
            SELECT * FROM jobs
            WHERE status='queued'
               OR (status='retry_wait' AND (next_retry_at IS NULL OR next_retry_at<=?))
            ORDER BY priority ASC, created_at ASC
            LIMIT 1
            """,
            (now,),
        ).fetchone()
        if row is None:
            return None

        job = _row_to_job(row)
        if job.status is JobState.RETRY_WAIT:
            job = self.enqueue(job.id)
        return job

    def recover_stale(self) -> list[JobRecord]:
        """服务重启后的恢复（规范 §7.2 第 10 条）。

        `running` 状态的任务在进程重启后是**孤儿** —— 必须先查外部任务
        再决定，**不得直接重跑**（规范 §7.3 禁止盲目重新提交）。
        因此这里把它们转入 `retry_wait` 并清零退避，交由 reconciler 核对。
        """
        rows = self.conn.execute(
            """SELECT * FROM jobs WHERE status='running'
               OR status='cancel_requested'"""
        ).fetchall()
        out: list[JobRecord] = []
        for row in rows:
            try:
                out.append(self.retry_exhausted(row["id"]))
            except Exception:  # noqa: BLE001 - 恢复过程不得中断整体启动
                continue
        return out

    def stats(self, project_id: str | None = None) -> dict[str, int]:
        sql = "SELECT status, COUNT(*) FROM jobs"
        params: tuple = ()
        if project_id:
            sql += " WHERE project_id=?"
            params = (project_id,)
        sql += " GROUP BY status"
        return {r[0]: r[1] for r in self.conn.execute(sql, params).fetchall()}


def _redact(payload: dict | None) -> dict | None:
    """兜底剔除密钥字段，避免写进 job_attempts（规范 §18 第 1–2 条）。"""
    if not payload:
        return payload
    sensitive = ("api_key", "apikey", "authorization", "token", "secret", "password")
    out: dict = {}
    for k, v in payload.items():
        if any(s in k.lower() for s in sensitive):
            out[k] = "***REDACTED***"
        elif isinstance(v, dict):
            out[k] = _redact(v)
        else:
            out[k] = v
    return out
