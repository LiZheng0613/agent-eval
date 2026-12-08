"""ARCH-010 用例资产动态工作台：分类树 / 执行态读模型 / 自定义字段 / 保存视图。

Revision ID: k6f7a8b9c0d1
Revises: j5e6f7a8b9c0
Create Date: 2026-12-08 18:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from agent_eval.db.rls import disable_rls, enable_strict_rls

revision: str = "k6f7a8b9c0d1"
down_revision: str | None = "j5e6f7a8b9c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RLS_TABLES = (
    "case_category",
    "case_execution_stat",
    "case_field_definition",
    "case_saved_view",
    "case_view_default",
)


def upgrade() -> None:
    # ---------------- case_category（业务分类树） ----------------
    op.create_table(
        "case_category",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("parent_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("path", sa.String(length=512), nullable=False),
        sa.Column("depth", sa.SmallInteger(), nullable=False),
        sa.Column(
            "sort_order", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("color", sa.String(length=16), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["parent_id"], ["case_category.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_case_category_project_id", "case_category", ["project_id"]
    )
    op.create_index(
        "ix_case_category_parent",
        "case_category",
        ["project_id", "parent_id", "sort_order"],
    )
    op.create_index(
        "ix_case_category_path", "case_category", ["project_id", "path"]
    )
    op.execute(
        sa.text(
            "CREATE UNIQUE INDEX uq_case_category_sibling "
            "ON case_category (project_id, COALESCE(parent_id, 0), name) "
            "WHERE deleted_at IS NULL"
        )
    )

    # ---------------- case_execution_stat（按环境口径执行态读模型） ----------------
    op.create_table(
        "case_execution_stat",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("environment_id", sa.Integer(), nullable=True),
        sa.Column(
            "env_scope_key",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
            comment="0=全正式环境汇总；正整数=具体 environment_id",
        ),
        sa.Column("last_execution_id", sa.BigInteger(), nullable=True),
        sa.Column("last_status", sa.String(length=32), nullable=True),
        sa.Column("last_pass_flag", sa.Boolean(), nullable=True),
        sa.Column(
            "last_lucky_pass",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("last_finished_at", sa.DateTime(), nullable=True),
        sa.Column("last_latency_ms", sa.Float(), nullable=True),
        sa.Column("last_ttft_ms", sa.Float(), nullable=True),
        sa.Column("last_operator", sa.String(length=64), nullable=True),
        sa.Column("last_task_id", sa.BigInteger(), nullable=True),
        sa.Column("last_failure_root", sa.String(length=256), nullable=True),
        sa.Column("last_gates_json", sa.JSON(), nullable=True),
        sa.Column("pass_rate_20", sa.Numeric(precision=5, scale=4), nullable=True),
        sa.Column("pass_rate_50", sa.Numeric(precision=5, scale=4), nullable=True),
        sa.Column(
            "sample_count_20", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "fail_streak", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("flaky_score", sa.Numeric(precision=5, scale=4), nullable=True),
        sa.Column("avg_latency_ms", sa.Float(), nullable=True),
        sa.Column(
            "coverage_30d", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("trend", sa.JSON(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["case_id"], ["test_case.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["environment_id"], ["environment.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "project_id",
            "case_id",
            "env_scope_key",
            name="uq_case_exec_stat_scope",
        ),
    )
    op.create_index(
        "ix_case_execution_stat_project_id", "case_execution_stat", ["project_id"]
    )
    op.create_index(
        "ix_case_exec_stat_case_id", "case_execution_stat", ["case_id"]
    )
    op.create_index(
        "ix_case_exec_stat_status",
        "case_execution_stat",
        ["project_id", "env_scope_key", "last_status", "last_finished_at"],
    )
    op.create_index(
        "ix_case_exec_stat_pass_rate",
        "case_execution_stat",
        ["project_id", "env_scope_key", "pass_rate_20"],
    )
    op.create_index(
        "ix_case_exec_stat_fail_streak",
        "case_execution_stat",
        ["project_id", "env_scope_key", "fail_streak"],
    )

    # ---------------- case_field_definition（自定义字段目录） ----------------
    op.create_table(
        "case_field_definition",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=40), nullable=False),
        sa.Column("label", sa.String(length=80), nullable=False),
        sa.Column("field_type", sa.String(length=24), nullable=False),
        sa.Column("options", sa.JSON(), nullable=True),
        sa.Column(
            "required", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("default_value", sa.JSON(), nullable=True),
        sa.Column(
            "applies_to", sa.String(length=24), nullable=False, server_default="ALL"
        ),
        sa.Column(
            "show_in_list",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "sort_order", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "is_system", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_case_field_definition_project_id",
        "case_field_definition",
        ["project_id"],
    )
    op.create_index(
        "ix_case_field_definition_order",
        "case_field_definition",
        ["project_id", "sort_order"],
    )
    op.execute(
        sa.text(
            "CREATE UNIQUE INDEX uq_case_field_definition_key "
            "ON case_field_definition (project_id, key) WHERE deleted_at IS NULL"
        )
    )

    # ---------------- case_saved_view（个人 / 团队保存视图） ----------------
    op.create_table(
        "case_saved_view",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("owner_user_id", sa.Integer(), nullable=True),
        sa.Column(
            "scope", sa.String(length=16), nullable=False, server_default="PERSONAL"
        ),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=512), nullable=True),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["owner_user_id"], ["sys_user.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_case_saved_view_project_id", "case_saved_view", ["project_id"]
    )
    op.create_index(
        "ix_case_saved_view_scope", "case_saved_view", ["project_id", "scope"]
    )
    op.execute(
        sa.text(
            "CREATE UNIQUE INDEX uq_case_saved_view_name ON case_saved_view ("
            "project_id, COALESCE(owner_user_id, 0), scope, name"
            ") WHERE deleted_at IS NULL"
        )
    )

    # ---------------- case_view_default（个人默认视图） ----------------
    op.create_table(
        "case_view_default",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("view_id", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["sys_user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["view_id"], ["case_saved_view.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "project_id", "user_id", name="uq_case_view_default_user"
        ),
    )
    op.create_index(
        "ix_case_view_default_project_id", "case_view_default", ["project_id"]
    )

    # ---------------- test_case 扩展列 ----------------
    op.add_column(
        "test_case",
        sa.Column("category_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_test_case_category_id_case_category",
        "test_case",
        "case_category",
        ["category_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "test_case",
        sa.Column(
            "custom_fields",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
            comment="自定义字段值字典",
        ),
    )
    op.create_index(
        "ix_test_case_project_category",
        "test_case",
        ["project_id", "category_id", "updated_at"],
    )
    op.create_index(
        "ix_test_case_custom_fields_gin",
        "test_case",
        ["custom_fields"],
        postgresql_using="gin",
        postgresql_ops={"custom_fields": "jsonb_path_ops"},
    )

    # ---------------- FORCE RLS ----------------
    for table in _RLS_TABLES:
        enable_strict_rls(op, table)


def downgrade() -> None:
    op.drop_index("ix_test_case_custom_fields_gin", table_name="test_case")
    op.drop_index("ix_test_case_project_category", table_name="test_case")
    op.drop_constraint(
        "fk_test_case_category_id_case_category",
        "test_case",
        type_="foreignkey",
    )
    op.drop_column("test_case", "custom_fields")
    op.drop_column("test_case", "category_id")

    for table in reversed(_RLS_TABLES):
        disable_rls(op, table)

    op.drop_index("ix_case_view_default_project_id", table_name="case_view_default")
    op.drop_table("case_view_default")

    op.drop_index("uq_case_saved_view_name", table_name="case_saved_view")
    op.drop_index("ix_case_saved_view_scope", table_name="case_saved_view")
    op.drop_index("ix_case_saved_view_project_id", table_name="case_saved_view")
    op.drop_table("case_saved_view")

    op.drop_index(
        "uq_case_field_definition_key", table_name="case_field_definition"
    )
    op.drop_index(
        "ix_case_field_definition_order", table_name="case_field_definition"
    )
    op.drop_index(
        "ix_case_field_definition_project_id", table_name="case_field_definition"
    )
    op.drop_table("case_field_definition")

    op.drop_index("ix_case_exec_stat_fail_streak", table_name="case_execution_stat")
    op.drop_index("ix_case_exec_stat_pass_rate", table_name="case_execution_stat")
    op.drop_index("ix_case_exec_stat_status", table_name="case_execution_stat")
    op.drop_index("ix_case_exec_stat_case_id", table_name="case_execution_stat")
    op.drop_index(
        "ix_case_execution_stat_project_id", table_name="case_execution_stat"
    )
    op.drop_table("case_execution_stat")

    op.drop_index("uq_case_category_sibling", table_name="case_category")
    op.drop_index("ix_case_category_path", table_name="case_category")
    op.drop_index("ix_case_category_parent", table_name="case_category")
    op.drop_index("ix_case_category_project_id", table_name="case_category")
    op.drop_table("case_category")