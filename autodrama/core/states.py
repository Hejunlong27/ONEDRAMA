"""任务状态机（规范 §7.1 / §7.2）。

设计要点：
1. 状态集合与转移表集中定义，禁止业务代码里散写字符串。
2. 资产质量状态与任务状态分离（规范 §7.1 明确要求）。
   —— 一个 job 可以 `succeeded`，但它产出的 asset 是 `rejected`。
"""

from __future__ import annotations

from enum import Enum


class JobState(str, Enum):
    """规范 §7.1 的九个标准状态。"""

    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RETRY_WAIT = "retry_wait"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


class AssetQuality(str, Enum):
    """资产质量状态 —— 与任务状态严格分离。"""

    UNVERIFIED = "unverified"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


#: 合法状态转移表。key = 当前状态，value = 允许迁移到的状态集合。
ALLOWED_TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    JobState.PENDING: frozenset({JobState.QUEUED, JobState.SKIPPED, JobState.CANCELLED}),
    JobState.QUEUED: frozenset(
        {JobState.RUNNING, JobState.CANCEL_REQUESTED, JobState.SKIPPED}
    ),
    JobState.RUNNING: frozenset(
        {
            JobState.SUCCEEDED,
            JobState.FAILED,
            JobState.RETRY_WAIT,
            JobState.CANCEL_REQUESTED,
        }
    ),
    JobState.RETRY_WAIT: frozenset({JobState.QUEUED, JobState.FAILED, JobState.CANCELLED}),
    JobState.CANCEL_REQUESTED: frozenset({JobState.CANCELLED, JobState.SUCCEEDED}),
    # 终态
    JobState.SUCCEEDED: frozenset(),
    JobState.FAILED: frozenset({JobState.QUEUED}),  # 仅显式人工 retry 才允许复活
    JobState.CANCELLED: frozenset(),
    JobState.SKIPPED: frozenset(),
}

#: 终态集合
TERMINAL_STATES = frozenset(
    {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.SKIPPED}
)


class InvalidTransition(RuntimeError):
    """非法状态迁移。允许抛出，不允许静默改状态。"""

    def __init__(self, frm: JobState, to: JobState) -> None:
        super().__init__(f"illegal transition: {frm.value} -> {to.value}")
        self.frm = frm
        self.to = to


def can_transition(frm: JobState, to: JobState) -> bool:
    return to in ALLOWED_TRANSITIONS.get(frm, frozenset())


def assert_transition(frm: JobState, to: JobState) -> None:
    if not can_transition(frm, to):
        raise InvalidTransition(frm, to)
