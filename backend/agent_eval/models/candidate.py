"""用例候选池、判分器自检与业务口径字典。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import (
    Base,
    HybridProjectScopedMixin,
    StrictProjectScopedMixin,
    TimestampMixin,
    deprecated_at_column,
    forked_from_column,
    forked_from_version_column,
    now,
)


class CaseCandidate(Base, TimestampMixin, StrictProjectScopedMixin):
    """待转正的用例候选（生产日志 / 轨迹 / 手工）。"""

    __tablename__ = "case_candidate"
    __table_args__ = (
        Index("ix_case_candidate_status", "status", "created_at"),
        Index("ix_case_candidate_dedupe", "dedupe_hash"),
        # 多租户阶段空间：候选箱按「项目 + 状态 + 创建时间」分页（迁移 b7d1f4a2c9e8）
        Index(
            "ix_case_candidate_project_status",
            "project_id",
            "status",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(
        String(24), default="MANUAL", comment="PRODUCTION/TRACE/LLM/MANUAL"
    )
    raw_question: Mapped[str] = mapped_column(Text, nullable=False)
    context: Mapped[dict | None] = mapped_column(JSON, comment="环境/客户/账期等标准槽位")
    trace_uid: Mapped[str | None] = mapped_column(String(36))
    environment_id: Mapped[int | None] = mapped_column(
        ForeignKey("environment.id", ondelete="SET NULL"), nullable=True
    )
    draft: Mapped[dict | None] = mapped_column(JSON, comment="预填的用例草稿")
    status: Mapped[str] = mapped_column(
        String(16), default="NEW", comment="NEW/TRIAGED/PROMOTED/REJECTED"
    )
    dedupe_hash: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    promoted_case_id: Mapped[int | None] = mapped_column(
        ForeignKey("test_case.id", ondelete="SET NULL"), nullable=True
    )


class GraderEval(Base):
    """判分器自检（变异测试 / 人工校准）结果。"""

    __tablename__ = "grader_eval"
    __table_args__ = (
        Index("ix_grader_eval_version", "grader_version", "run_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dataset_version: Mapped[str | None] = mapped_column(String(32))
    grader_version: Mapped[str] = mapped_column(String(32), nullable=False)
    mutant_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    total: Mapped[int] = mapped_column(Integer, default=0)
    detected: Mapped[int] = mapped_column(Integer, default=0)
    false_kills: Mapped[int] = mapped_column(Integer, default=0)
    run_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
    details: Mapped[dict | None] = mapped_column(JSON)


class Caliber(Base, TimestampMixin, HybridProjectScopedMixin):
    """业务口径字典：每次口径裁定沉淀一条，缺省以业务系统 UI 为准。"""

    __tablename__ = "caliber"
    __table_args__ = (
        Index(
            "uq_caliber_key_platform",
            "key",
            unique=True,
            postgresql_where=text("project_id IS NULL AND domain_id IS NULL"),
        ),
        Index(
            "uq_caliber_key_domain",
            "domain_id",
            "key",
            unique=True,
            postgresql_where=text("project_id IS NULL AND domain_id IS NOT NULL"),
        ),
        Index(
            "uq_caliber_key_project",
            "project_id",
            "key",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        Index("ix_caliber_scope", "project_id", "domain_id"),
        CheckConstraint(
            "project_id IS NULL OR domain_id IS NULL",
            name="scope_exclusive",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    definition: Mapped[str | None] = mapped_column(Text)
    canonical_source: Mapped[str] = mapped_column(
        String(32), default="BUSINESS_UI", comment="缺省基准来源"
    )
    owner: Mapped[str | None] = mapped_column(String(64))
    # ---- ARCH-001 §4.2 统一协作字段 ----
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1"), comment="口径版本号，发布入域时递增"
    )
    forked_from_id: Mapped[int | None] = forked_from_column("caliber", "派生来源口径")
    forked_from_version: Mapped[int | None] = forked_from_version_column()
    deprecated_at: Mapped[datetime | None] = deprecated_at_column()
