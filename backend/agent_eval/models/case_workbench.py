"""ARCH-010 用例资产动态工作台 ORM 模型。

包含业务分类树、按环境口径隔离的执行态读模型、自定义字段定义、
个人 / 团队保存视图与个人默认视图。所有表均继承 ``StrictProjectScopedMixin``，
由迁移统一启用 PostgreSQL ``FORCE RLS``。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, StrictProjectScopedMixin, TimestampMixin


class CaseCategory(Base, TimestampMixin, StrictProjectScopedMixin):
    """用例业务分类树（最多 5 级，物化路径 ``/1/3/``）。"""

    __tablename__ = "case_category"
    __table_args__ = (
        Index("ix_case_category_parent", "project_id", "parent_id", "sort_order"),
        Index("ix_case_category_path", "project_id", "path"),
        # 同父级下未软删除分类名称唯一；NULL 归一为 0，避免 PostgreSQL NULL != NULL。
        Index(
            "uq_case_category_sibling",
            "project_id",
            text("COALESCE(parent_id, 0)"),
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("case_category.id", ondelete="RESTRICT"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    path: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    depth: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1)
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    color: Mapped[str | None] = mapped_column(String(16))
    created_by: Mapped[str | None] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)


class CaseExecutionStat(Base, StrictProjectScopedMixin):
    """用例执行态读模型：``env_scope_key=0`` 为全正式环境汇总。

    ``env_scope_key`` 使用 ``0`` 而不是 NULL 表示汇总口径，避免 PostgreSQL
    ``NULL != NULL`` 破坏 ``ON CONFLICT`` 幂等写入。
    """

    __tablename__ = "case_execution_stat"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "case_id",
            "env_scope_key",
            name="uq_case_exec_stat_scope",
        ),
        Index(
            "ix_case_exec_stat_status",
            "project_id",
            "env_scope_key",
            "last_status",
            "last_finished_at",
        ),
        Index(
            "ix_case_exec_stat_pass_rate",
            "project_id",
            "env_scope_key",
            "pass_rate_20",
        ),
        Index(
            "ix_case_exec_stat_fail_streak",
            "project_id",
            "env_scope_key",
            "fail_streak",
        ),
        Index("ix_case_exec_stat_case_id", "case_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    case_id: Mapped[int] = mapped_column(
        ForeignKey("test_case.id", ondelete="CASCADE"), nullable=False
    )
    environment_id: Mapped[int | None] = mapped_column(
        ForeignKey("environment.id", ondelete="CASCADE"), nullable=True
    )
    env_scope_key: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    last_execution_id: Mapped[int | None] = mapped_column(BigInteger)
    last_status: Mapped[str | None] = mapped_column(String(32))
    last_pass_flag: Mapped[bool | None] = mapped_column(Boolean)
    last_lucky_pass: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    last_finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_latency_ms: Mapped[float | None] = mapped_column(Float)
    last_ttft_ms: Mapped[float | None] = mapped_column(Float)
    last_operator: Mapped[str | None] = mapped_column(String(64))
    last_task_id: Mapped[int | None] = mapped_column(BigInteger)
    last_failure_root: Mapped[str | None] = mapped_column(String(256))
    last_gates_json: Mapped[dict | None] = mapped_column(JSON)
    pass_rate_20: Mapped[float | None] = mapped_column(Numeric(5, 4))
    pass_rate_50: Mapped[float | None] = mapped_column(Numeric(5, 4))
    sample_count_20: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    fail_streak: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    flaky_score: Mapped[float | None] = mapped_column(Numeric(5, 4))
    avg_latency_ms: Mapped[float | None] = mapped_column(Float)
    coverage_30d: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    trend: Mapped[list | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.now, onupdate=datetime.now
    )


class CaseFieldDefinition(Base, TimestampMixin, StrictProjectScopedMixin):
    """单项目自定义字段定义（启用上限 30 个）。"""

    __tablename__ = "case_field_definition"
    __table_args__ = (
        Index(
            "uq_case_field_definition_key",
            "project_id",
            "key",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_case_field_definition_order", "project_id", "sort_order"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(40), nullable=False)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    field_type: Mapped[str] = mapped_column(String(24), nullable=False, default="TEXT")
    options: Mapped[list | None] = mapped_column(JSON)
    required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    default_value: Mapped[object | None] = mapped_column(JSON)
    applies_to: Mapped[str] = mapped_column(
        String(24), nullable=False, default="ALL", server_default="ALL"
    )
    show_in_list: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    is_system: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_by: Mapped[str | None] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)


class CaseSavedView(Base, TimestampMixin, StrictProjectScopedMixin):
    """个人 / 团队保存视图。"""

    __tablename__ = "case_saved_view"
    __table_args__ = (
        Index(
            "uq_case_saved_view_name",
            "project_id",
            text("COALESCE(owner_user_id, 0)"),
            "scope",
            "name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_case_saved_view_scope", "project_id", "scope"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=True
    )
    scope: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PERSONAL", server_default="PERSONAL"
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512))
    config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_by: Mapped[str | None] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)


class CaseViewDefault(Base, StrictProjectScopedMixin):
    """个人默认视图（每个用户在项目内最多一条）。"""

    __tablename__ = "case_view_default"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "user_id", name="uq_case_view_default_user"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=False
    )
    view_id: Mapped[int] = mapped_column(
        ForeignKey("case_saved_view.id", ondelete="CASCADE"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=datetime.now, onupdate=datetime.now
    )


__all__ = [
    "CaseCategory",
    "CaseExecutionStat",
    "CaseFieldDefinition",
    "CaseSavedView",
    "CaseViewDefault",
]