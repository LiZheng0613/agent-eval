"""ARCH-006：外部底座多步鉴权与异步调用链回填（单次线性迁移）

Revision ID: f6c2a8d4e1b9
Revises: e5f7a9c3b1d2
Create Date: 2026-12-05 13:00:00.000000

依据 ``docs/architecture/006-auth-pipeline-and-telemetry-extensibility.md``：

- 新增 L2 三级共享表 ``telemetry_provider``（平台 / 业务域 / 阶段，含 RLS）；
- ``environment`` 扩展 ``pre_hooks`` / ``cookies_template`` /
  ``telemetry_provider_id`` / ``telemetry_binding``；
- ``execution_record`` 仅新增 3 个极轻异步调度列与一个部分索引；
- ``turn_trace`` 表**零新增列**（外部调用链多轨数据只写冷盘 ``.json.zst``）。

所有 DDL 仅针对 PostgreSQL，``downgrade()`` 完整可逆。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from billing_qa.db.rls import disable_rls, enable_hybrid_rls

revision: str = "f6c2a8d4e1b9"
down_revision: str | None = "e5f7a9c3b1d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ---------------- telemetry_provider（L2 三级共享） ----------------
    op.create_table(
        "telemetry_provider",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=True, comment="为空=平台/业务域共享；非空=阶段私有"),
        sa.Column("domain_id", sa.Integer(), nullable=True, comment="非空且 project_id 为空=业务域共享"),
        sa.Column("code", sa.String(length=64), nullable=False, comment="底座编码"),
        sa.Column("name", sa.String(length=128), nullable=False, comment="显示名称"),
        sa.Column(
            "provider_type",
            sa.String(length=48),
            nullable=False,
            server_default=sa.text("'GENERIC_HTTP'"),
            comment="GENERIC_HTTP（声明式内置）或自定义 SPI 注册名",
        ),
        sa.Column("base_url", sa.String(length=512), nullable=False, comment="观测平台根地址"),
        sa.Column("auth_config", sa.JSON(), nullable=True, comment="底座独立鉴权（敏感字段加密）"),
        sa.Column(
            "sync_timeout_seconds",
            sa.Float(),
            nullable=False,
            server_default=sa.text("3.0"),
            comment="阶段 A 同步尝试最大等待秒数",
        ),
        sa.Column("async_retry_delays", sa.JSON(), nullable=True, comment="阶段 B 退避延迟秒数序列"),
        sa.Column("collector_config", sa.JSON(), nullable=True, comment="声明式管线或插件参数"),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("forked_from_id", sa.Integer(), nullable=True),
        sa.Column("forked_from_version", sa.Integer(), nullable=True),
        sa.Column("deprecated_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["domain_id"], ["agent_domain.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["forked_from_id"], ["telemetry_provider.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "project_id IS NULL OR domain_id IS NULL",
            name="ck_telemetry_provider_scope_exclusive",
        ),
    )
    op.create_index("ix_telemetry_provider_project_id", "telemetry_provider", ["project_id"])
    op.create_index("ix_telemetry_provider_domain_id", "telemetry_provider", ["domain_id"])
    op.create_index(
        "uq_telemetry_provider_code_platform",
        "telemetry_provider",
        ["code"],
        unique=True,
        postgresql_where=sa.text("project_id IS NULL AND domain_id IS NULL"),
    )
    op.create_index(
        "uq_telemetry_provider_code_domain",
        "telemetry_provider",
        ["domain_id", "code"],
        unique=True,
        postgresql_where=sa.text("project_id IS NULL AND domain_id IS NOT NULL"),
    )
    op.create_index(
        "uq_telemetry_provider_code_project",
        "telemetry_provider",
        ["project_id", "code"],
        unique=True,
        postgresql_where=sa.text("project_id IS NOT NULL"),
    )
    op.create_index(
        "ix_telemetry_provider_scope", "telemetry_provider", ["project_id", "domain_id"]
    )
    enable_hybrid_rls(op, "telemetry_provider")

    # ---------------- environment 扩展 ----------------
    op.add_column(
        "environment",
        sa.Column("pre_hooks", sa.JSON(), nullable=True, comment="有序多步前置配置数组"),
    )
    op.add_column(
        "environment",
        sa.Column("cookies_template", sa.JSON(), nullable=True, comment="主对话显式 Cookie 映射"),
    )
    op.add_column(
        "environment",
        sa.Column("telemetry_provider_id", sa.Integer(), nullable=True, comment="绑定的外部底座"),
    )
    op.add_column(
        "environment",
        sa.Column("telemetry_binding", sa.JSON(), nullable=True, comment="环境级底座绑定参数"),
    )
    op.create_foreign_key(
        "fk_environment_telemetry_provider_id_telemetry_provider",
        "environment",
        "telemetry_provider",
        ["telemetry_provider_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # ---------------- execution_record 轻量调度列 ----------------
    op.add_column(
        "execution_record",
        sa.Column(
            "telemetry_status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'NONE'"),
            comment="NONE / PENDING / PARTIAL / ENRICHED / FAILED",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "telemetry_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="异步回填已尝试次数",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "telemetry_next_retry_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="下一次异步回填时间",
        ),
    )
    op.create_index(
        "ix_execution_telemetry_due",
        "execution_record",
        ["telemetry_status", "telemetry_next_retry_at"],
        postgresql_where=sa.text("telemetry_status IN ('PENDING', 'PARTIAL')"),
    )


def downgrade() -> None:
    op.drop_index("ix_execution_telemetry_due", table_name="execution_record")
    op.drop_column("execution_record", "telemetry_next_retry_at")
    op.drop_column("execution_record", "telemetry_attempts")
    op.drop_column("execution_record", "telemetry_status")

    op.drop_constraint(
        "fk_environment_telemetry_provider_id_telemetry_provider",
        "environment",
        type_="foreignkey",
    )
    op.drop_column("environment", "telemetry_binding")
    op.drop_column("environment", "telemetry_provider_id")
    op.drop_column("environment", "cookies_template")
    op.drop_column("environment", "pre_hooks")

    disable_rls(op, "telemetry_provider")
    op.drop_index("ix_telemetry_provider_scope", table_name="telemetry_provider")
    op.drop_index("uq_telemetry_provider_code_project", table_name="telemetry_provider")
    op.drop_index("uq_telemetry_provider_code_domain", table_name="telemetry_provider")
    op.drop_index("uq_telemetry_provider_code_platform", table_name="telemetry_provider")
    op.drop_index("ix_telemetry_provider_domain_id", table_name="telemetry_provider")
    op.drop_index("ix_telemetry_provider_project_id", table_name="telemetry_provider")
    op.drop_table("telemetry_provider")
