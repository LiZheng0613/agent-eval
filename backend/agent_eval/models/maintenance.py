"""数据清理运行记录。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, StrictProjectScopedMixin, now


class MaintenanceRun(Base, StrictProjectScopedMixin):
    """一次数据清理/预览运行的审计记录。

    只记录运行元数据与统计，不保存被清理的数据本身。
    """

    __tablename__ = "maintenance_run"
    __table_args__ = (
        Index("ix_maintenance_run_started", "started_at"),
        Index("ix_maintenance_run_status", "status", "started_at"),
        # 多租户阶段空间：运维记录按「项目 + 开始时间」分页（迁移 b7d1f4a2c9e8）
        Index("ix_maintenance_run_project_started", "project_id", "started_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_name: Mapped[str] = mapped_column(String(64), nullable=False, default="data_cleanup")
    trigger_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="MANUAL", comment="MANUAL / SCHEDULE / CLI"
    )
    operator: Mapped[str | None] = mapped_column(String(64))
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="RUNNING", comment="PENDING / RUNNING / COMPLETED / FAILED"
    )
    categories: Mapped[list | None] = mapped_column(JSON, comment="本次处理的类别")
    stats: Mapped[dict | None] = mapped_column(JSON, comment="各类别处理行数")
    started_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    error_message: Mapped[str | None] = mapped_column(Text)
