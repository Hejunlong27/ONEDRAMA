"""状态机单测（规范 §16.1：任务状态转换）。"""

from __future__ import annotations

import pytest

from autodrama.core.states import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    InvalidTransition,
    JobState,
    assert_transition,
    can_transition,
)


def test_nine_standard_states_defined():
    assert len(JobState) == 9


def test_happy_path_transitions():
    path = [
        (JobState.PENDING, JobState.QUEUED),
        (JobState.QUEUED, JobState.RUNNING),
        (JobState.RUNNING, JobState.SUCCEEDED),
    ]
    for frm, to in path:
        assert can_transition(frm, to), f"{frm} -> {to} should be allowed"


def test_retry_loop_is_legal():
    assert can_transition(JobState.RUNNING, JobState.RETRY_WAIT)
    assert can_transition(JobState.RETRY_WAIT, JobState.QUEUED)
    assert can_transition(JobState.RETRY_WAIT, JobState.FAILED)


def test_cancel_flow():
    assert can_transition(JobState.QUEUED, JobState.CANCEL_REQUESTED)
    assert can_transition(JobState.RUNNING, JobState.CANCEL_REQUESTED)
    assert can_transition(JobState.CANCEL_REQUESTED, JobState.CANCELLED)


@pytest.mark.parametrize(
    "frm,to",
    [
        (JobState.SUCCEEDED, JobState.RUNNING),
        (JobState.CANCELLED, JobState.QUEUED),
        (JobState.SKIPPED, JobState.RUNNING),
        (JobState.PENDING, JobState.RUNNING),  # 必须先经过 queued
        (JobState.PENDING, JobState.SUCCEEDED),
    ],
)
def test_illegal_transitions_are_rejected(frm, to):
    assert not can_transition(frm, to)
    with pytest.raises(InvalidTransition):
        assert_transition(frm, to)


def test_illegal_transition_message_is_informative():
    with pytest.raises(InvalidTransition) as exc:
        assert_transition(JobState.SUCCEEDED, JobState.RUNNING)
    assert "succeeded -> running" in str(exc.value)


def test_terminal_states_have_no_outgoing_except_manual_retry():
    # 终态中只有 failed 允许被显式人工 retry 复活
    for state in TERMINAL_STATES:
        allowed = ALLOWED_TRANSITIONS[state]
        if state is JobState.FAILED:
            assert allowed == frozenset({JobState.QUEUED})
        else:
            assert allowed == frozenset(), f"{state} should be a hard terminal"
