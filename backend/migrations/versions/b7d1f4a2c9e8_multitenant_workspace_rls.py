"""multi-tenant workspace, project scope and PostgreSQL RLS

Revision ID: b7d1f4a2c9e8
Revises: c8f4a2d9e1b3
Create Date: 2026-12-02 12:00:00.000000

Phase 1：两级空间（agent_domain → project）+ 26 张存量表三层作用域改造。
- L1 平台层：sys_role.scope、sys_audit_log.project_id
- L2 混合共享层：project_id 可空 + 部分唯一索引
- L3 强隔离层：project_id NOT NULL + 复合唯一/热路径索引
- L2/L3 全部开启 ENABLE + FORCE ROW LEVEL SECURITY
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d1f4a2c9e8"
down_revision: str | None = "c8f4a2d9e1b3"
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

L3_TABLES = (
    "environment",
    "environment_variable",
    "test_case",
    "test_case_revision",
    "gold_query",
    "fact_result",
    "case_candidate",
    "batch_task",
    "case_retry_request",
    "execution_record",
    "turn_trace",
    "judge_result",
    "maintenance_run",
)

DEFAULT_DOMAIN = ("ask-bill", "问账")
DEFAULT_DOMAINS = (
    ("ask-bill", "问账"),
    ("ask-plan", "问计"),
    ("ask-cause", "问因"),
)

DEFAULT_PROJECTS = (
    ("ask-bill-dev", "ask-bill", "DEV", "问账开发"),
    ("ask-bill-qa", "ask-bill", "QA", "问账测试"),
    ("ask-plan-dev", "ask-plan", "DEV", "问计开发"),
    ("ask-plan-qa", "ask-plan", "QA", "问计测试"),
    ("ask-cause-dev", "ask-cause", "DEV", "问因开发"),
    ("ask-cause-qa", "ask-cause", "QA", "问因测试"),
)


def _dev_project_id(bind) -> int:
    return int(
        bind.execute(
            sa.text("SELECT id FROM project WHERE code = 'ask-bill-dev'")
        ).scalar_one()
    )


def _enable_strict_rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS p_tenant_isolation ON {table}")
    op.execute(
        f"""
        CREATE POLICY p_tenant_isolation ON {table}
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


def _enable_hybrid_rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS p_hybrid_select ON {table}")
    op.execute(f"DROP POLICY IF EXISTS p_hybrid_write ON {table}")
    op.execute(
        f"""
        CREATE POLICY p_hybrid_select ON {table}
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
        CREATE POLICY p_hybrid_write ON {table}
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


def upgrade() -> None:
    bind = op.get_bind()

    # ---------- 1. 两级空间、成员与 PAT ----------
    op.create_table(
        "agent_domain",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_domain")),
    )
    op.create_index("ix_agent_domain_code", "agent_domain", ["code"], unique=True)

    op.create_table(
        "project",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("domain_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("stage", sa.String(length=16), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("max_concurrency", sa.Integer(), server_default=sa.text("5"), nullable=False),
        sa.Column("trace_retention_days", sa.Integer(), server_default=sa.text("14"), nullable=False),
        sa.Column(
            "execution_retention_days", sa.Integer(), server_default=sa.text("30"), nullable=False
        ),
        sa.Column("task_retention_days", sa.Integer(), server_default=sa.text("30"), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["domain_id"],
            ["agent_domain.id"],
            name=op.f("fk_project_domain_id_agent_domain"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project")),
    )
    op.create_index("ix_project_code", "project", ["code"], unique=True)
    op.create_index("ix_project_domain_id", "project", ["domain_id"])
    op.create_index("ix_project_stage", "project", ["stage"])
    op.create_index("ix_project_domain_stage", "project", ["domain_id", "stage"])

    op.create_table(
        "project_member",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_project_member_project_id_project"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["sys_user.id"], name=op.f("fk_project_member_user_id_sys_user"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["role_id"], ["sys_role.id"], name=op.f("fk_project_member_role_id_sys_role"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project_member")),
        sa.UniqueConstraint("project_id", "user_id", name="uq_project_member_project_user"),
    )
    op.create_index("ix_project_member_project_id", "project_member", ["project_id"])
    op.create_index("ix_project_member_user_id", "project_member", ["user_id"])
    op.create_index("ix_project_member_role_id", "project_member", ["role_id"])
    op.create_index("ix_project_member_user", "project_member", ["user_id"])

    op.create_table(
        "sys_api_token",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("token_prefix", sa.String(length=16), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("scopes", sa.JSON(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["sys_user.id"], name=op.f("fk_sys_api_token_user_id_sys_user"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], name=op.f("fk_sys_api_token_project_id_project"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sys_api_token")),
    )
    op.create_index("ix_sys_api_token_user_id", "sys_api_token", ["user_id"])
    op.create_index("ix_sys_api_token_project_id", "sys_api_token", ["project_id"])
    op.create_index("ix_sys_api_token_token_hash", "sys_api_token", ["token_hash"], unique=True)

    # ---------- 2. 默认域 / 项目 ----------
    for code, name in DEFAULT_DOMAINS:
        bind.execute(
            sa.text(
                "INSERT INTO agent_domain (code, name, description, is_active, created_at, updated_at) "
                "VALUES (:code, :name, NULL, true, now(), now()) ON CONFLICT (code) DO NOTHING"
            ),
            {"code": code, "name": name},
        )
    for code, domain_code, stage, name in DEFAULT_PROJECTS:
        trace_days = 180 if stage == "QA" else 14
        execution_days = 180 if stage == "QA" else 30
        task_days = 180 if stage == "QA" else 30
        bind.execute(
            sa.text(
                """
                INSERT INTO project (
                    domain_id, code, name, stage, description, max_concurrency,
                    trace_retention_days, execution_retention_days, task_retention_days,
                    is_active, created_at, updated_at
                )
                SELECT d.id, :code, :name, :stage, NULL, :max_concurrency,
                       :trace_days, :execution_days, :task_days, true, now(), now()
                FROM agent_domain d WHERE d.code = :domain_code
                ON CONFLICT (code) DO NOTHING
                """
            ),
            {
                "code": code,
                "name": name,
                "stage": stage,
                "domain_code": domain_code,
                "max_concurrency": 5,
                "trace_days": trace_days,
                "execution_days": execution_days,
                "task_days": task_days,
            },
        )

    dev_pid = _dev_project_id(bind)

    # ---------- 3. 存量表加列 ----------
    op.add_column("sys_role", sa.Column("scope", sa.String(length=16), server_default="PLATFORM", nullable=False))
    op.add_column("sys_audit_log", sa.Column("project_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_sys_audit_log_project_id_project",
        "sys_audit_log",
        "project",
        ["project_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_sys_audit_project_created", "sys_audit_log", ["project_id", "created_at"])

    for table in L2_TABLES:
        op.add_column(table, sa.Column("project_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            f"fk_{table}_project_id_project", table, "project", ["project_id"], ["id"], ondelete="CASCADE"
        )
        op.create_index(f"ix_{table}_project_id", table, ["project_id"])

    for table in L3_TABLES:
        op.add_column(table, sa.Column("project_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            f"fk_{table}_project_id_project", table, "project", ["project_id"], ["id"], ondelete="CASCADE"
        )

    op.add_column(
        "environment",
        sa.Column("visibility", sa.String(length=16), server_default="SHARED", nullable=False),
    )
    op.add_column("environment", sa.Column("owner_user_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_environment_owner_user_id_sys_user",
        "environment",
        "sys_user",
        ["owner_user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column("environment", sa.Column("last_used_at", sa.DateTime(), nullable=True))
    op.add_column(
        "environment",
        sa.Column("is_archived", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )

    # ---------- 4. 回填并收紧 NOT NULL ----------
    for table in L3_TABLES:
        bind.execute(sa.text(f"UPDATE {table} SET project_id = :pid WHERE project_id IS NULL"), {"pid": dev_pid})
        op.alter_column(table, "project_id", existing_type=sa.Integer(), nullable=False)
        op.create_index(f"ix_{table}_project_id", table, ["project_id"])

    # ---------- 5. 唯一索引与热路径索引 ----------
    for table, column in (
        ("model_config", "code"),
        ("prompt_template", "code"),
        ("data_source", "code"),
        ("capability", "key"),
        ("caliber", "key"),
    ):
        op.drop_index(f"ix_{table}_{column}", table_name=table)
        op.create_index(
            f"uq_{table}_{column}_global",
            table,
            [column],
            unique=True,
            postgresql_where=sa.text("project_id IS NULL"),
        )
        op.create_index(
            f"uq_{table}_{column}_project",
            table,
            ["project_id", column],
            unique=True,
            postgresql_where=sa.text("project_id IS NOT NULL"),
        )

    op.create_index(
        "ix_prompt_template_version_project_tpl",
        "prompt_template_version",
        ["project_id", "template_id"],
    )

    op.drop_index("ix_environment_code", table_name="environment")
    op.create_index("uq_environment_project_code", "environment", ["project_id", "code"], unique=True)
    op.create_index("ix_environment_project_archived", "environment", ["project_id", "is_archived"])
    op.create_index("ix_environment_owner_user_id", "environment", ["owner_user_id"])
    op.create_index("ix_environment_last_used_at", "environment", ["last_used_at"])

    op.drop_index("ix_test_case_code", table_name="test_case")
    op.create_index("uq_test_case_project_code", "test_case", ["project_id", "code"], unique=True)
    op.create_index("ix_test_case_project_dedupe", "test_case", ["project_id", "dedupe_hash"])
    op.create_index(
        "ix_test_case_project_active_updated",
        "test_case",
        ["project_id", "deleted_at", "updated_at", "id"],
    )

    # 历史重名 code 先唯一化，再建复合唯一索引
    bind.execute(
        sa.text(
            """
            WITH ranked AS (
                SELECT id, code,
                       row_number() OVER (PARTITION BY project_id, code ORDER BY id) AS rn
                FROM batch_task
            )
            UPDATE batch_task t
            SET code = t.code || '-' || t.id
            FROM ranked r
            WHERE t.id = r.id AND r.rn > 1
            """
        )
    )
    op.create_index("uq_batch_task_project_code", "batch_task", ["project_id", "code"], unique=True)
    op.create_index("ix_batch_task_project_status_created", "batch_task", ["project_id", "status", "created_at"])

    op.create_index(
        "ix_execution_project_task_status", "execution_record", ["project_id", "task_id", "status"]
    )
    op.create_index(
        "ix_execution_project_case_started", "execution_record", ["project_id", "case_id", "started_at"]
    )
    op.create_index("ix_execution_project_finished", "execution_record", ["project_id", "finished_at"])

    op.create_index(
        "ix_environment_variable_project_env", "environment_variable", ["project_id", "environment_id"]
    )
    op.create_index(
        "ix_test_case_revision_project_case", "test_case_revision", ["project_id", "case_id", "created_at"]
    )
    op.create_index("ix_gold_query_project_case", "gold_query", ["project_id", "case_id", "is_active"])
    op.create_index("ix_fact_result_project_execution", "fact_result", ["project_id", "execution_id"])
    op.create_index(
        "ix_case_candidate_project_status", "case_candidate", ["project_id", "status", "created_at"]
    )
    op.create_index(
        "ix_case_retry_project_task_status",
        "case_retry_request",
        ["project_id", "task_id", "status", "id"],
    )
    op.create_index(
        "ix_turn_trace_project_execution", "turn_trace", ["project_id", "execution_id", "turn_index"]
    )
    op.create_index("ix_judge_result_project_execution", "judge_result", ["project_id", "execution_id"])
    op.create_index("ix_maintenance_run_project_started", "maintenance_run", ["project_id", "started_at"])

    # ---------- 6. RLS ----------
    for table in L2_TABLES:
        _enable_hybrid_rls(table)
    for table in L3_TABLES:
        _enable_strict_rls(table)


def downgrade() -> None:
    for table in L3_TABLES:
        op.execute(f"DROP POLICY IF EXISTS p_tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    for table in L2_TABLES:
        op.execute(f"DROP POLICY IF EXISTS p_hybrid_select ON {table}")
        op.execute(f"DROP POLICY IF EXISTS p_hybrid_write ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")

    op.drop_index("ix_maintenance_run_project_started", table_name="maintenance_run")
    op.drop_index("ix_judge_result_project_execution", table_name="judge_result")
    op.drop_index("ix_turn_trace_project_execution", table_name="turn_trace")
    op.drop_index("ix_case_retry_project_task_status", table_name="case_retry_request")
    op.drop_index("ix_case_candidate_project_status", table_name="case_candidate")
    op.drop_index("ix_fact_result_project_execution", table_name="fact_result")
    op.drop_index("ix_gold_query_project_case", table_name="gold_query")
    op.drop_index("ix_test_case_revision_project_case", table_name="test_case_revision")
    op.drop_index("ix_environment_variable_project_env", table_name="environment_variable")
    op.drop_index("ix_execution_project_finished", table_name="execution_record")
    op.drop_index("ix_execution_project_case_started", table_name="execution_record")
    op.drop_index("ix_execution_project_task_status", table_name="execution_record")
    op.drop_index("ix_batch_task_project_status_created", table_name="batch_task")
    op.drop_index("uq_batch_task_project_code", table_name="batch_task")
    op.drop_index("ix_test_case_project_active_updated", table_name="test_case")
    op.drop_index("ix_test_case_project_dedupe", table_name="test_case")
    op.drop_index("uq_test_case_project_code", table_name="test_case")
    op.create_index("ix_test_case_code", "test_case", ["code"], unique=True)
    op.drop_index("ix_environment_last_used_at", table_name="environment")
    op.drop_index("ix_environment_owner_user_id", table_name="environment")
    op.drop_index("ix_environment_project_archived", table_name="environment")
    op.drop_index("uq_environment_project_code", table_name="environment")
    op.create_index("ix_environment_code", "environment", ["code"], unique=True)
    op.drop_index("ix_prompt_template_version_project_tpl", table_name="prompt_template_version")

    for table, column in (
        ("model_config", "code"),
        ("prompt_template", "code"),
        ("data_source", "code"),
        ("capability", "key"),
        ("caliber", "key"),
    ):
        op.drop_index(f"uq_{table}_{column}_project", table_name=table)
        op.drop_index(f"uq_{table}_{column}_global", table_name=table)
        op.create_index(f"ix_{table}_{column}", table, [column], unique=True)

    for table in L3_TABLES:
        op.drop_index(f"ix_{table}_project_id", table_name=table)
        op.drop_constraint(f"fk_{table}_project_id_project", table, type_="foreignkey")
        op.drop_column(table, "project_id")

    op.drop_column("environment", "is_archived")
    op.drop_column("environment", "last_used_at")
    op.drop_constraint("fk_environment_owner_user_id_sys_user", "environment", type_="foreignkey")
    op.drop_column("environment", "owner_user_id")
    op.drop_column("environment", "visibility")

    for table in L2_TABLES:
        op.drop_index(f"ix_{table}_project_id", table_name=table)
        op.drop_constraint(f"fk_{table}_project_id_project", table, type_="foreignkey")
        op.drop_column(table, "project_id")

    op.drop_index("ix_sys_audit_project_created", table_name="sys_audit_log")
    op.drop_constraint("fk_sys_audit_log_project_id_project", "sys_audit_log", type_="foreignkey")
    op.drop_column("sys_audit_log", "project_id")
    op.drop_column("sys_role", "scope")

    op.drop_table("sys_api_token")
    op.drop_table("project_member")
    op.drop_table("project")
    op.drop_table("agent_domain")
