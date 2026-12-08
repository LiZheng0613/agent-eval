"""ARCH-010 v2.0 用例资产动态工作台 ORM 模型。

极简高自由度模型：不创建 ``case_category`` 分类树，也不在 ``test_case``
增加 ``category_id`` 外键。用例归类直接复用既有 ``tags`` 与 ``custom_fields``。

包含：

- ``case_execution_stat``：按环境口径隔离的执行态读模型；
- ``case_field_definition``：可动态扩展的项目级自定义字段目录；
- ``case_saved_view``：个人 / 团队保存视图（配置协议 v2）；
- ``case_view_default``：个人默认视图。

四张表全部继承 ``StrictProjectScopedMixin``，由迁移统一启用 PostgreSQL
``ENABLE + FORCE ROW LEVEL SECURITY``。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, StrictProjectScopedMixin, TimestampMixin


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
    """个人 / 团队保存视图（``config`` 为可扩展 v2 JSON）。"""

    __tablename__ = "case_saved_view"
    __table_args__ = (
        CheckConstraint(
            "scope IN ('PERSONAL', 'TEAM') "
            "AND (scope = 'TEAM' OR owner_user_id IS NOT NULL)",
            name="ck_case_saved_view_scope_owner",
        ),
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
        UniqueConstraint("project_id", "user_id", name="uq_case_view_default_user"),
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
    "CaseExecutionStat",
    "CaseFieldDefinition",
    "CaseSavedView",
    "CaseViewDefault",
]
