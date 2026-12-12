"""单用例重试请求：跨重启、跨实例持久化的重试队列。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, StrictProjectScopedMixin, TimestampMixin


class CaseRetryRequest(Base, TimestampMixin, StrictProjectScopedMixin):
    """一条单用例重试请求。

    status:
    - QUEUED：已受理，等待 worker 消费
    - RUNNING：worker 正在执行
    - DONE：执行完成（无论用例结果 PASS/FAIL）
    - ABORTED：任务终止或服务停止导致未完成
    """

    __tablename__ = "case_retry_request"
    __table_args__ = (
        Index("ix_case_retry_task_status", "task_id", "status", "id"),
        # 多租户阶段空间：重试队列按「项目 + 任务 + 状态 + id」扫描（迁移 b7d1f4a2c9e8）
        Index(
            "ix_case_retry_project_task_status",
            "project_id",
            "task_id",
            "status",
            "id",
        ),
        # 同一任务同一用例同时只允许一个活跃请求，防并发重复入队。
        Index(
            "ux_case_retry_active",
            "task_id",
            "case_id",
            unique=True,
            postgresql_where=text("status IN ('QUEUED', 'RUNNING')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("batch_task.id", ondelete="CASCADE"), nullable=False
    )
    case_id: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default="QUEUED", nullable=False, comment="QUEUED/RUNNING/DONE/ABORTED"
    )
    requested_by: Mapped[str | None] = mapped_column(String(64))
    # 重试触发前的任务状态：队列路径收口时据此保留原终态（如仅重试 ABORTED 任务
    # 的部分用例后仍保持 ABORTED），避免伪造 COMPLETED 并误拉起下一轮。
    origin_task_status: Mapped[str | None] = mapped_column(
        String(16), comment="重试触发前的 batch_task.status"
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    error_message: Mapped[str | None] = mapped_column(Text)
