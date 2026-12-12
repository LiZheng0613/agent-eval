"""批量任务逐用例处理（triage）模型。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, StrictProjectScopedMixin, TimestampMixin, now


class CaseTriage(Base, TimestampMixin, StrictProjectScopedMixin):
    """一条失败/异常执行对应的处理记录。"""

    __tablename__ = "case_triage"
    __table_args__ = (
        UniqueConstraint("execution_id", name="uq_case_triage_execution"),
        Index("ix_case_triage_task_stage", "project_id", "task_id", "stage"),
        Index("ix_case_triage_task_assignee", "project_id", "task_id", "assignee", "stage"),
        Index(
            "ix_case_triage_due",
            "project_id",
            "task_id",
            "stage",
            "due_at",
            postgresql_where=text("closed_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("batch_task.id", ondelete="CASCADE"), nullable=False, comment="批量任务"
    )
    execution_id: Mapped[int] = mapped_column(
        ForeignKey("execution_record.id", ondelete="CASCADE"),
        nullable=False,
        comment="执行记录（一条执行最多一条处理记录）",
    )
    case_id: Mapped[int] = mapped_column(
        ForeignKey("test_case.id", ondelete="CASCADE"), nullable=False, comment="用例"
    )
    stage: Mapped[str] = mapped_column(
        String(16),
        default="UNASSIGNED",
        server_default="UNASSIGNED",
        nullable=False,
        comment="UNASSIGNED / IN_PROGRESS / PENDING_VERIFY / DONE / IGNORED",
    )
    assignee: Mapped[str | None] = mapped_column(String(64), comment="处理人 username")
    case_owner: Mapped[str | None] = mapped_column(String(64), comment="执行时用例负责人快照")
    assign_source: Mapped[str] = mapped_column(
        String(16),
        default="NONE",
        server_default="NONE",
        nullable=False,
        comment="OWNER / MANUAL / BALANCE / NONE",
    )
    auto_assigned: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False, comment="是否由负责人自动承接"
    )
    priority: Mapped[str] = mapped_column(
        String(4), default="P1", server_default="P1", nullable=False, comment="P0 / P1 / P2"
    )
    issue_type: Mapped[str | None] = mapped_column(
        String(16), comment="CASE / SYSTEM / ENVIRONMENT / DATA / PROMPT / UNKNOWN"
    )
    root_cause: Mapped[str | None] = mapped_column(String(300), comment="人工根因")
    note: Mapped[str | None] = mapped_column(Text, comment="处理说明")
    due_at: Mapped[datetime | None] = mapped_column(DateTime, comment="SLA 截止时间")
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, comment="关闭时间")
    version: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False, comment="乐观锁版本"
    )
    created_by: Mapped[str | None] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(String(64))


class CaseTriageEvent(Base, StrictProjectScopedMixin):
    """处理记录时间线。"""

    __tablename__ = "case_triage_event"
    __table_args__ = (
        Index("ix_case_triage_event_triage", "triage_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    triage_id: Mapped[int] = mapped_column(
        ForeignKey("case_triage.id", ondelete="CASCADE"), nullable=False
    )
    from_stage: Mapped[str | None] = mapped_column(String(16))
    to_stage: Mapped[str | None] = mapped_column(String(16))
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
