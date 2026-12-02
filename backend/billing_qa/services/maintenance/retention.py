"""数据保留策略：时间窗口、配置校验与批次参数。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from billing_qa.core.config import settings
from billing_qa.core.exceptions import ValidationError
from billing_qa.db.base import now


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """清理任务使用的保留策略。

    - ``trace_retention_days``：调用链重字段（报文/SSE/工具调用/取数证据）
      保留天数；到期只清空重字段，保留每轮 ``query`` / ``final_answer``。
    - ``execution_retention_days``：执行记录 + 轻量对话 + 裁判/事实保留天数。
    - ``task_retention_days``：历史批量任务保留天数；仍在启用的周期计划
      和未来定时任务不受此限制。
    """

    trace_retention_days: int = 14
    execution_retention_days: int = 30
    task_retention_days: int = 30
    batch_size: int = 500
    max_batches_per_cycle: int = 200
    sleep_ms: int = 50

    @classmethod
    def from_settings(cls) -> RetentionPolicy:
        policy = cls(
            trace_retention_days=int(settings.trace_retention_days),
            execution_retention_days=int(settings.execution_retention_days),
            task_retention_days=int(settings.task_retention_days),
            batch_size=max(1, int(settings.cleanup_batch_size)),
            max_batches_per_cycle=max(1, int(settings.cleanup_max_batches_per_cycle)),
            sleep_ms=max(0, int(settings.cleanup_sleep_ms)),
        )
        policy.validate()
        return policy

    def validate(self) -> None:
        if self.trace_retention_days < 1:
            raise ValidationError("TRACE_RETENTION_DAYS 必须大于等于 1")
        if self.execution_retention_days < self.trace_retention_days:
            raise ValidationError(
                "EXECUTION_RETENTION_DAYS 不能小于 TRACE_RETENTION_DAYS"
            )
        if self.task_retention_days < self.execution_retention_days:
            raise ValidationError(
                "TASK_RETENTION_DAYS 不能小于 EXECUTION_RETENTION_DAYS"
            )

    def cutoff(self, days: int, reference: datetime | None = None) -> datetime:
        return (reference or now()) - timedelta(days=days)

    def for_project(self, project: Any) -> RetentionPolicy:
        """按项目自身的三类留存窗口派生策略，批次参数沿用全局配置。"""
        trace_days = int(getattr(project, "trace_retention_days", self.trace_retention_days))
        execution_days = int(
            getattr(project, "execution_retention_days", self.execution_retention_days)
        )
        task_days = int(getattr(project, "task_retention_days", self.task_retention_days))
        policy = RetentionPolicy(
            trace_retention_days=trace_days,
            execution_retention_days=execution_days,
            task_retention_days=task_days,
            batch_size=self.batch_size,
            max_batches_per_cycle=self.max_batches_per_cycle,
            sleep_ms=self.sleep_ms,
        )
        policy.validate()
        return policy

    @property
    def trace_cutoff(self) -> datetime:
        return self.cutoff(self.trace_retention_days)

    @property
    def execution_cutoff(self) -> datetime:
        return self.cutoff(self.execution_retention_days)

    @property
    def task_cutoff(self) -> datetime:
        return self.cutoff(self.task_retention_days)

    def to_dict(self) -> dict[str, int]:
        return {
            "trace_retention_days": self.trace_retention_days,
            "execution_retention_days": self.execution_retention_days,
            "task_retention_days": self.task_retention_days,
            "batch_size": self.batch_size,
            "max_batches_per_cycle": self.max_batches_per_cycle,
            "sleep_ms": self.sleep_ms,
        }
