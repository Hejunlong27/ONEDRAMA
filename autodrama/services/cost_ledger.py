"""成本账本（规范 §6.13 / §17.2）。

三条不可妥协的纪律：
1. 每一次真实收费、重试收费、存储/计算费用都要落一条记录。
2. **无法获取真实价格时，标记为 `unknown`，禁止填 0 冒充**。
   填 0 会让「单片成本」看起来达标，是自欺。
3. 区分 `actual`（真实账单）/ `estimated`（估算）/ `unknown`（未知）
   —— 报告里必须分开统计，不能混在一起报一个数。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone


class BudgetExceeded(RuntimeError):
    """预算已耗尽。用于在创建新的付费任务之前硬拦截（规范 §9.6 第 6 条）。"""


@dataclass(slots=True)
class CostEntry:
    provider: str
    service_type: str
    amount: float | None
    currency: str | None
    cost_type: str  # actual | estimated | unknown
    project_id: str | None = None
    job_id: str | None = None
    attempt_id: str | None = None
    quantity: float | None = None
    unit: str | None = None
    metadata: str | None = None

    def __post_init__(self) -> None:
        if self.cost_type not in ("actual", "estimated", "unknown"):
            raise ValueError(f"invalid cost_type: {self.cost_type}")
        if self.cost_type == "unknown":
            # unknown 必须 amount=None；反之 amount=None 必须是 unknown。
            if self.amount is not None:
                raise ValueError("cost_type='unknown' must not carry an amount")
        elif self.amount is None:
            raise ValueError(f"cost_type='{self.cost_type}' requires an amount")


class CostLedger:
    """成本账本。持有 sqlite3 连接。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def record(self, entry: CostEntry) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO cost_ledger
              (project_id, job_id, attempt_id, provider, service_type,
               quantity, unit, amount, currency, cost_type, recorded_at, metadata_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                entry.project_id,
                entry.job_id,
                entry.attempt_id,
                entry.provider,
                entry.service_type,
                entry.quantity,
                entry.unit,
                entry.amount,
                entry.currency,
                entry.cost_type,
                datetime.now(timezone.utc).isoformat(),
                entry.metadata,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    # ------------------------------------------------------------------ 汇总

    def totals(self, project_id: str) -> dict[str, float]:
        """按 cost_type 分别汇总。

        ★ unknown 单列，绝不折算进总计。报告需同时展示「已知花费」与
          「未知项数量」，让 boss 知道这个数字可不可信。
        """
        rows = self.conn.execute(
            """
            SELECT cost_type, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS s
            FROM cost_ledger WHERE project_id = ?
            GROUP BY cost_type
            """,
            (project_id,),
        ).fetchall()
        out = {"actual": 0.0, "estimated": 0.0}
        counts = {"actual": 0, "estimated": 0, "unknown": 0}
        for cost_type, n, s in rows:
            counts[cost_type] = n
            if cost_type in out:
                out[cost_type] = float(s)
        out["unknown_count"] = float(counts["unknown"])
        out["known_total"] = out["actual"] + out["estimated"]
        return out

    def spend_so_far(self, project_id: str) -> float:
        """已确定的支出（actual + estimated）。`unknown` 不计入，避免虚报。"""
        return self.totals(project_id)["known_total"]

    def assert_within_budget(self, project_id: str, limit: float, upcoming: float = 0.0) -> None:
        """创建付费任务前的硬拦截。

        ⚠️ 若存在 unknown 项，预算判断是**不完整的** —— 调用方可据此降级策略。
        """
        spent = self.spend_so_far(project_id)
        if spent + upcoming > limit:
            totals = self.totals(project_id)
            raise BudgetExceeded(
                f"project={project_id} spent={spent:.4f} + upcoming={upcoming:.4f} "
                f"> limit={limit:.4f} (unknown_entries={int(totals['unknown_count'])})"
            )

    def has_unknown(self, project_id: str) -> bool:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM cost_ledger WHERE project_id=? AND cost_type='unknown'",
            (project_id,),
        ).fetchone()
        return bool(row and row[0])

    # ------------------------------------------------------------------ 报表

    def report(self, project_id: str) -> dict:
        """规范 §17.2 要求的最小成本报告字段。"""
        rows = self.conn.execute(
            """
            SELECT provider, service_type, cost_type,
                   COUNT(*) AS n,
                   COALESCE(SUM(amount), 0) AS amount
            FROM cost_ledger WHERE project_id = ?
            GROUP BY provider, service_type, cost_type
            ORDER BY provider, service_type
            """,
            (project_id,),
        ).fetchall()
        breakdown = [
            {
                "provider": r[0],
                "service_type": r[1],
                "cost_type": r[2],
                "count": r[3],
                "amount": float(r[4]),
            }
            for r in rows
        ]
        totals = self.totals(project_id)
        return {
            "project_id": project_id,
            "known_total": totals["known_total"],
            "actual_total": totals["actual"],
            "estimated_total": totals["estimated"],
            "unknown_entries": int(totals["unknown_count"]),
            "budget_is_complete": totals["unknown_count"] == 0,
            "breakdown": breakdown,
        }
