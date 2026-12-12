"""Provider 统一接口与统一返回结构（规范 §5.3 / §8.1）。

硬性纪律：
1. 上层业务**只**依赖这里的接口，不直接碰任何厂商 SDK 细节。
2. 服务不支持的能力（如 cancel / health_check）必须返回明确的「不支持」，
   **禁止假装成功**（规范 §8.1）。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class ProviderStatus(str, Enum):
    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    #: 请求超时且无法确认是否已提交 —— 规范 §7.3 要求单列此状态，
    #: 禁止盲目重新提交可能已开始生成的任务。
    SUBMISSION_UNKNOWN = "submission_unknown"


class UnsupportedOperation(RuntimeError):
    """服务方不支持该操作。抛出即为「明确的拒绝」，不是失败。"""


class ProviderNotReady(RuntimeError):
    """Provider 未就绪（缺权重 / 缺 GPU / 缺 Key）。

    规范要求：不允许把「未就绪」伪装成「成功」或「空结果」。
    """


@dataclass(slots=True)
class CostRecord:
    """真实费用记录。无法获取时必须 amount=None + cost_type='unknown'。"""

    amount: float | None = None
    currency: str | None = None
    #: "actual" 真实账单 | "estimated" 估算 | "unknown" 未知（禁止填 0 冒充）
    cost_type: str = "unknown"
    unit: str | None = None
    quantity: float | None = None


@dataclass(slots=True)
class ProviderResult:
    """规范 §5.3 的统一返回结构。"""

    provider: str
    provider_task_id: str | None = None
    status: ProviderStatus = ProviderStatus.PENDING
    result_assets: list[str] = field(default_factory=list)
    cost: CostRecord = field(default_factory=CostRecord)
    error_code: str | None = None
    error_message: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    #: 供应商原始响应，用于留档与排障（**密钥已在写入前剔除**）
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status is ProviderStatus.SUCCEEDED


class Provider(ABC):
    """所有外部 / 本地推理能力的统一接口。"""

    #: 供日志与账本使用的稳定标识
    name: str = "unnamed"

    @abstractmethod
    def submit(self, request: dict[str, Any]) -> ProviderResult:
        """提交任务。**必须先持久化本地记录再调用**（规范 §7.2 第 1 条）。"""

    @abstractmethod
    def get_status(self, provider_task_id: str) -> ProviderResult:
        """查询任务状态。"""

    @abstractmethod
    def fetch_result(self, provider_task_id: str) -> ProviderResult:
        """取回产物。"""

    def cancel(self, provider_task_id: str) -> ProviderResult:
        """取消任务。默认不支持 —— 子类支持时才覆写。"""
        raise UnsupportedOperation(f"{self.name}: cancel is not supported by this provider")

    def health_check(self) -> dict[str, Any]:
        """健康检查。默认不支持 —— 子类支持时才覆写。"""
        raise UnsupportedOperation(
            f"{self.name}: health_check is not supported by this provider"
        )
