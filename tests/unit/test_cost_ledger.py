"""成本账本单测（规范 §16.1：预算计算 / 成本账本累计）。"""

from __future__ import annotations

import pytest

from autodrama.core.db import connect_memory
from autodrama.services.cost_ledger import BudgetExceeded, CostEntry, CostLedger


@pytest.fixture()
def ledger() -> CostLedger:
    return CostLedger(connect_memory())


def test_unknown_cost_must_not_carry_amount():
    """★ 规范纪律：无法获取真实价格时必须标记 unknown，禁止填 0 冒充。"""
    with pytest.raises(ValueError, match="must not carry an amount"):
        CostEntry(
            provider="runninghub",
            service_type="video_generation",
            amount=0.0,
            currency="CNY",
            cost_type="unknown",
        )


def test_known_cost_requires_amount():
    with pytest.raises(ValueError, match="requires an amount"):
        CostEntry(
            provider="p",
            service_type="s",
            amount=None,
            currency=None,
            cost_type="actual",
        )


def test_invalid_cost_type_rejected():
    with pytest.raises(ValueError, match="invalid cost_type"):
        CostEntry(provider="p", service_type="s", amount=1.0, currency="CNY", cost_type="guess")


def test_totals_separate_unknown_from_known(ledger: CostLedger):
    ledger.record(
        CostEntry(
            provider="runninghub",
            service_type="video_generation",
            amount=0.36,
            currency="CNY",
            cost_type="actual",
            project_id="p1",
        )
    )
    ledger.record(
        CostEntry(
            provider="indextts-2.5",
            service_type="tts",
            amount=None,
            currency=None,
            cost_type="unknown",
            project_id="p1",
        )
    )

    totals = ledger.totals("p1")
    assert totals["actual"] == pytest.approx(0.36)
    assert totals["unknown_count"] == 1
    # unknown 不折算进 known_total，避免虚报
    assert totals["known_total"] == pytest.approx(0.36)


def test_spend_so_far_excludes_unknown(ledger: CostLedger):
    ledger.record(
        CostEntry(
            provider="p",
            service_type="s",
            amount=None,
            currency=None,
            cost_type="unknown",
            project_id="p",
        )
    )
    assert ledger.spend_so_far("p") == 0.0


def test_budget_gate_blocks_overspend(ledger: CostLedger):
    ledger.record(
        CostEntry(
            provider="p",
            service_type="video",
            amount=9.5,
            currency="CNY",
            cost_type="actual",
            project_id="p2",
        )
    )
    # 还有 0.5 空间，再花 0.6 应被拦
    with pytest.raises(BudgetExceeded, match="limit"):
        ledger.assert_within_budget("p2", limit=10.0, upcoming=0.6)

    # 花 0.4 可以通过
    ledger.assert_within_budget("p2", limit=10.0, upcoming=0.4)


def test_budget_exceeded_message_reports_unknown_entries(ledger: CostLedger):
    ledger.record(
        CostEntry(
            provider="p",
            service_type="v",
            amount=20.0,
            currency="CNY",
            cost_type="actual",
            project_id="p3",
        )
    )
    ledger.record(
        CostEntry(
            provider="p",
            service_type="v",
            amount=None,
            currency=None,
            cost_type="unknown",
            project_id="p3",
        )
    )
    with pytest.raises(BudgetExceeded) as exc:
        ledger.assert_within_budget("p3", limit=10.0)
    assert "unknown_entries=1" in str(exc.value)


def test_report_marks_budget_incomplete_when_unknown_present(ledger: CostLedger):
    ledger.record(
        CostEntry(
            provider="runninghub",
            service_type="image",
            amount=0.05,
            currency="CNY",
            cost_type="estimated",
            project_id="p4",
        )
    )
    ledger.record(
        CostEntry(
            provider="runninghub",
            service_type="image",
            amount=None,
            currency=None,
            cost_type="unknown",
            project_id="p4",
        )
    )

    rep = ledger.report("p4")
    assert rep["estimated_total"] == pytest.approx(0.05)
    assert rep["unknown_entries"] == 1
    assert rep["budget_is_complete"] is False
    assert any(b["provider"] == "runninghub" for b in rep["breakdown"])


def test_report_is_complete_without_unknown(ledger: CostLedger):
    ledger.record(
        CostEntry(
            provider="indextts-2.5",
            service_type="tts",
            amount=0.0,
            currency="CNY",
            cost_type="actual",
            project_id="p5",
            metadata="local_gpu: self-hosted, marginal cost ~0",
        )
    )
    rep = ledger.report("p5")
    assert rep["budget_is_complete"] is True
    assert ledger.has_unknown("p5") is False
