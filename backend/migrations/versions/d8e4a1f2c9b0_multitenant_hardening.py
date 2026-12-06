"""multi-tenant hardening: unique domain/stage, RLS deep defense, legacy role cleanup

Revision ID: d8e4a1f2c9b0
Revises: c1a2b3d4e5f6
Create Date: 2026-12-03 18:00:00.000000

本迁移落实多租户纠偏的数据库侧改动：

1. ``project`` 增加 ``UNIQUE(domain_id, stage)``，锁定「1 域 = 1 DEV + 1 QA」拓扑；
2. 复用 ``agent_eval.db.rls`` 重建 L2 混合写策略与 ``case_promotion`` 域一致性策略，
   消除迁移脚本内联 SQL 与运行时代码漂移；
3. 清理历史 4 个单租户平台业务角色，并把仍在使用它们的用户幂等迁移到
   ``PLATFORM_MEMBER``。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8e4a1f2c9b0"
down_revision: str | None = "c1a2b3d4e5f6"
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

LEGACY_ROLE_CODES = ("CASE_OPERATOR", "CASE_REVIEWER", "TEST_OPERATOR", "VIEWER")

# 仅用于 downgrade 时重建历史角色；恢复后的用户绑定无法完整还原（数据已删除），
# 但角色定义本身可逆。
_LEGACY_ROLE_PERMISSIONS = {
    "CASE_OPERATOR": (
        "dashboard:read", "case:read", "case:create", "case:update", "case:import",
        "case:export", "case:debug", "task:read", "task:create", "task:stop",
        "task:export", "execution:read", "execution:retry", "execution:export",
        "execution:annotate", "prompt:read", "environment:read", "model:read",
        "capability:read", "capability:execute", "caliber:read", "candidate:read",
        "candidate:triage", "grader:run", "stats:read",
    ),
    "CASE_REVIEWER": (
        "dashboard:read", "case:read", "case:create", "case:update", "case:import",
        "case:export", "case:review", "case:freeze", "case:rollback", "case:debug",
        "task:read", "task:create", "task:stop", "task:export", "execution:read",
        "execution:retry", "execution:export", "execution:annotate", "prompt:read",
        "environment:read", "model:read", "capability:read", "capability:write",
        "capability:execute", "caliber:read", "caliber:write", "candidate:read",
        "candidate:triage", "candidate:promote", "grader:run", "stats:read",
    ),
    "TEST_OPERATOR": (
        "dashboard:read", "case:read", "task:read", "task:create", "task:stop",
        "task:export", "execution:read", "execution:retry", "execution:export",
        "execution:annotate", "prompt:read", "environment:read", "model:read",
        "stats:read",
    ),
    "VIEWER": (
        "dashboard:read", "case:read", "task:read", "execution:read", "prompt:read",
        "environment:read", "model:read", "capability:read", "caliber:read",
        "stats:read",
    ),
}


def upgrade() -> None:
    bind = op.get_bind()

    # ---- 1. 同域同阶段重复预检 --------------------------------------
    conflicts = bind.execute(
        sa.text(
            "SELECT domain_id, stage, count(*) FROM project "
            "GROUP BY domain_id, stage HAVING count(*) > 1 ORDER BY domain_id, stage"
        )
    ).fetchall()
    if conflicts:
        detail = ", ".join(
            f"domain={row[0]} stage={row[1]} count={row[2]}" for row in conflicts
        )
        raise RuntimeError(
            "存在同一业务域下重复的 DEV/QA 项目，无法建立 UNIQUE(domain_id, stage) 约束："
            f"{detail}。请先人工合并或迁移后重试。"
        )
    op.execute("DROP INDEX IF EXISTS ix_project_domain_stage")
    op.create_unique_constraint(
        "uq_project_domain_stage", "project", ["domain_id", "stage"]
    )

    # ---- 2. 复用运行时 RLS 工具重建策略 ------------------------------
    from agent_eval.db.rls import enable_case_promotion_rls, enable_hybrid_rls

    for table in L2_TABLES:
        enable_hybrid_rls(op, table)
    enable_case_promotion_rls(op)

    # ---- 3. 清理历史 4 个单租户平台角色 ------------------------------
    platform_member_id = bind.execute(
        sa.text("SELECT id FROM sys_role WHERE code = 'PLATFORM_MEMBER'")
    ).scalar_one_or_none()
    if platform_member_id is None:
        bind.execute(
            sa.text(
                "INSERT INTO sys_role "
                "(code, name, description, data_scope, is_system, status, scope, "
                " created_at, updated_at) "
                "VALUES ('PLATFORM_MEMBER', '普通平台成员', "
                "'默认平台成员，业务权限完全来源于项目成员角色', "
                "'ALL', true, 'ACTIVE', 'PLATFORM', now(), now())"
            )
        )
        platform_member_id = bind.execute(
            sa.text("SELECT id FROM sys_role WHERE code = 'PLATFORM_MEMBER'")
        ).scalar_one()

    legacy_roles = bind.execute(
        sa.text("SELECT id, code FROM sys_role WHERE code = ANY(:codes)"),
        {"codes": list(LEGACY_ROLE_CODES)},
    ).fetchall()
    if legacy_roles:
        legacy_ids = [int(row[0]) for row in legacy_roles]
        # 仍绑定旧角色、且既非 SYSTEM_ADMIN 也尚无 PLATFORM_MEMBER 的用户 →
        # 幂等补绑 PLATFORM_MEMBER。
        bind.execute(
            sa.text(
                "INSERT INTO sys_user_role (user_id, role_id, created_at) "
                "SELECT DISTINCT lur.user_id, :member_id, now() "
                "FROM sys_user_role lur "
                "WHERE lur.role_id = ANY(:legacy_ids) "
                "  AND NOT EXISTS ("
                "      SELECT 1 FROM sys_user_role x "
                "      JOIN sys_role r ON r.id = x.role_id "
                "      WHERE x.user_id = lur.user_id AND r.code = 'SYSTEM_ADMIN'"
                "  ) "
                "  AND NOT EXISTS ("
                "      SELECT 1 FROM sys_user_role y "
                "      WHERE y.user_id = lur.user_id AND y.role_id = :member_id"
                "  )"
            ),
            {"member_id": int(platform_member_id), "legacy_ids": legacy_ids},
        )
        bind.execute(
            sa.text("DELETE FROM sys_user_role WHERE role_id = ANY(:ids)"),
            {"ids": legacy_ids},
        )
        bind.execute(
            sa.text("DELETE FROM sys_role_permission WHERE role_id = ANY(:ids)"),
            {"ids": legacy_ids},
        )
        bind.execute(
            sa.text("DELETE FROM sys_role WHERE id = ANY(:ids)"),
            {"ids": legacy_ids},
        )


def _restore_legacy_hybrid_rls(table: str) -> None:
    op.execute(f"DROP POLICY IF EXISTS p_hybrid_select ON {table}")
    op.execute(f"DROP POLICY IF EXISTS p_hybrid_write ON {table}")
    op.execute(
        f"""
        CREATE POLICY p_hybrid_select ON {table}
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
        CREATE POLICY p_hybrid_write ON {table}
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


def _restore_legacy_case_rls() -> None:
    table = "case_promotion"
    op.execute(f"DROP POLICY IF EXISTS p_case_flow_participant ON {table}")
    op.execute(
        f"""
        CREATE POLICY p_case_flow_participant ON {table}
        FOR ALL
        USING (
            current_setting('app.bypass_rls', true) = 'on'
            OR source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
        )
        WITH CHECK (
            current_setting('app.bypass_rls', true) = 'on'
            OR source_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
            OR target_project_id = NULLIF(current_setting('app.current_project_id', true), '')::integer
        )
        """
    )


def downgrade() -> None:
    bind = op.get_bind()

    # ---- 3. 重建历史角色（数据删除不可完全回滚，仅恢复角色定义） ----
    for code in LEGACY_ROLE_CODES:
        exists = bind.execute(
            sa.text("SELECT id FROM sys_role WHERE code = :code"), {"code": code}
        ).scalar_one_or_none()
        if exists is not None:
            continue
        row = bind.execute(
            sa.text(
                "INSERT INTO sys_role "
                "(code, name, description, data_scope, is_system, status, scope, "
                " created_at, updated_at) "
                "VALUES (:code, :name, '', 'ALL', true, 'ACTIVE', 'PLATFORM', now(), now()) "
                "RETURNING id"
            ),
            {"code": code, "name": code},
        ).scalar_one()
        for permission_code in _LEGACY_ROLE_PERMISSIONS.get(code, ()):
            bind.execute(
                sa.text(
                    "INSERT INTO sys_role_permission (role_id, permission_id, created_at) "
                    "SELECT :role_id, id, now() FROM sys_permission WHERE code = :perm"
                ),
                {"role_id": int(row), "perm": permission_code},
            )

    # ---- 2. 恢复旧 RLS 策略 -----------------------------------------
    for table in L2_TABLES:
        _restore_legacy_hybrid_rls(table)
    _restore_legacy_case_rls()

    # ---- 1. 恢复非唯一索引 -----------------------------------------
    op.drop_constraint("uq_project_domain_stage", "project", type_="unique")
    op.create_index("ix_project_domain_stage", "project", ["domain_id", "stage"])
