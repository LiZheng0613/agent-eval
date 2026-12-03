"""L2 domain-level shared assets (PLATFORM / DOMAIN / STAGE)

Revision ID: f4c9d2a7b6e1
Revises: e1a7c3d9b5f2
Create Date: 2026-12-03 12:00:00.000000

在 L2 六张混合共享资产表上增加可空 ``domain_id``，形成三级作用域：

- ``PLATFORM``：project_id IS NULL AND domain_id IS NULL
- ``DOMAIN``：  project_id IS NULL AND domain_id IS NOT NULL
- ``STAGE``：   project_id IS NOT NULL AND domain_id IS NULL

同时把全局唯一索引改为按作用域的局部唯一索引，并重写 RLS 策略：
业务域共享行对同 domain 的所有阶段可见/可写，平台共享行仅 bypass 可写。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4c9d2a7b6e1"
down_revision: str | None = "e1a7c3d9b5f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

L2_TABLES = (
    "model_config",
    "prompt_template",
    "prompt_template_version",
    "data_source",
    "capability",
    "caliber",
)

UNIQUE_COLUMNS = (
    ("model_config", "code"),
    ("prompt_template", "code"),
    ("data_source", "code"),
    ("capability", "key"),
    ("caliber", "key"),
)

HYBRID_SELECT_POLICY = "p_hybrid_select"
HYBRID_WRITE_POLICY = "p_hybrid_write"


def _enable_hybrid_rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS {HYBRID_SELECT_POLICY} ON {table}")
    op.execute(f"DROP POLICY IF EXISTS {HYBRID_WRITE_POLICY} ON {table}")
    op.execute(
        f"""
        CREATE POLICY {HYBRID_SELECT_POLICY} ON {table}
        FOR SELECT
        USING (
            current_setting('app.bypass_rls', true) = 'on'
            OR (project_id IS NULL AND domain_id IS NULL)
            OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            OR (
                project_id IS NULL
                AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
            )
        )
        """
    )
    op.execute(
        f"""
        CREATE POLICY {HYBRID_WRITE_POLICY} ON {table}
        FOR ALL
        USING (
            current_setting('app.bypass_rls', true) = 'on'
            OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            OR (
                project_id IS NULL
                AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
            )
        )
        WITH CHECK (
            current_setting('app.bypass_rls', true) = 'on'
            OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            OR (
                project_id IS NULL
                AND domain_id = NULLIF(current_setting('app.current_domain_id', true), '')::integer
            )
        )
        """
    )


def upgrade() -> None:
    bind = op.get_bind()

    for table in L2_TABLES:
        op.add_column(table, sa.Column("domain_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            f"fk_{table}_domain_id_agent_domain",
            table,
            "agent_domain",
            ["domain_id"],
            ["id"],
            ondelete="CASCADE",
        )
        op.create_index(f"ix_{table}_domain_id", table, ["domain_id"])
        op.create_check_constraint(
            f"ck_{table}_scope_exclusive",
            table,
            "project_id IS NULL OR domain_id IS NULL",
        )

    # 全局唯一索引 → 平台作用域唯一索引；新增业务域作用域唯一索引。
    # 历史数据 project_id IS NULL 视为平台共享，domain_id 保持 NULL。
    for table, column in UNIQUE_COLUMNS:
        op.drop_index(f"uq_{table}_{column}_global", table_name=table)
        op.create_index(
            f"uq_{table}_{column}_platform",
            table,
            [column],
            unique=True,
            postgresql_where=sa.text("project_id IS NULL AND domain_id IS NULL"),
        )
        op.create_index(
            f"uq_{table}_{column}_domain",
            table,
            ["domain_id", column],
            unique=True,
            postgresql_where=sa.text("project_id IS NULL AND domain_id IS NOT NULL"),
        )
        op.create_index(
            f"ix_{table}_scope",
            table,
            ["project_id", "domain_id"],
        )

    bind.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS ix_prompt_template_version_domain_tpl "
            "ON prompt_template_version (domain_id, template_id)"
        )
    )

    for table in L2_TABLES:
        _enable_hybrid_rls(table)


def downgrade() -> None:
    bind = op.get_bind()

    for table in L2_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {HYBRID_SELECT_POLICY} ON {table}")
        op.execute(f"DROP POLICY IF EXISTS {HYBRID_WRITE_POLICY} ON {table}")
        op.execute(
            f"""
            CREATE POLICY {HYBRID_SELECT_POLICY} ON {table}
            FOR SELECT
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR project_id IS NULL
                OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            )
            """
        )
        op.execute(
            f"""
            CREATE POLICY {HYBRID_WRITE_POLICY} ON {table}
            FOR ALL
            USING (
                current_setting('app.bypass_rls', true) = 'on'
                OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            )
            WITH CHECK (
                current_setting('app.bypass_rls', true) = 'on'
                OR project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            )
            """
        )

    bind.execute(
        sa.text("DROP INDEX IF EXISTS ix_prompt_template_version_domain_tpl")
    )

    for table, column in UNIQUE_COLUMNS:
        op.drop_index(f"ix_{table}_scope", table_name=table)
        op.drop_index(f"uq_{table}_{column}_domain", table_name=table)
        op.drop_index(f"uq_{table}_{column}_platform", table_name=table)
        op.create_index(
            f"uq_{table}_{column}_global",
            table,
            [column],
            unique=True,
            postgresql_where=sa.text("project_id IS NULL"),
        )

    for table in L2_TABLES:
        op.drop_constraint(
            f"ck_{table}_scope_exclusive", table, type_="check"
        )
        op.drop_index(f"ix_{table}_domain_id", table_name=table)
        op.drop_constraint(
            f"fk_{table}_domain_id_agent_domain", table, type_="foreignkey"
        )
        op.drop_column(table, "domain_id")
