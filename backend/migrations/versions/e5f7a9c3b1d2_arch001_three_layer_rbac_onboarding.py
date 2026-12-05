"""ARCH-001：三层 RBAC、自助入驻、MCP 令牌体系与全资产协作字段（单次线性迁移）

Revision ID: e5f7a9c3b1d2
Revises: c3f7a9e1d5b2
Create Date: 2026-12-05 10:00:00.000000

依据 ``docs/architecture/001-rbac-asset-governance-and-onboarding.md`` 第 8 节：

- ``sys_permission.scope``：权限作用域（PLATFORM / DOMAIN / PROJECT，互斥），并回填存量目录；
- ``sys_role.dev_role_id`` / ``qa_role_id``：业务域角色派生的 DEV / QA 项目角色；
- ``sys_api_token``：``project_id`` 改可空，新增 ``scope_type`` 与 ``allowed_project_ids``；
- ``case_promotion.lineage_key``：同血缘双向单在途锁（部分唯一索引）；
- ``environment.allow_dev_debug`` / ``share_template_in_domain``：环境跨阶段协作双通道；
- L2 资产（prompt_template / caliber / model_config / data_source / capability）统一补齐
  ``forked_from_version`` / ``deprecated_at``（及缺失的 ``version``），``capability.source_code``；
- 新增 4 张控制面表：``domain_member`` / ``project_join_request`` / ``project_invite`` /
  ``domain_registration_request``。

所有 DDL 仅针对 PostgreSQL 生效（本项目仅支持 PostgreSQL），``downgrade()`` 完整可逆。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5f7a9c3b1d2"
down_revision: str | None = "c3f7a9e1d5b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# 与 core/permissions.py 的 PLATFORM_ONLY_PERMISSIONS / DOMAIN_PERMISSION_CODES 保持一致（静态副本，用于回填）
_PLATFORM_PERMISSION_CODES: tuple[str, ...] = (
    "user:read",
    "user:write",
    "user:reset_password",
    "role:read",
    "role:write",
    "role:assign",
    "domain:manage",
    "audit:read",
    "grader:run",
    "ops:workers:read",
    "ops:workers:drain",
    "ops:platform:read",
    "ops:cleanup",
)
_DOMAIN_PERMISSION_CODES: tuple[str, ...] = (
    "domain:read",
    "domain:members:manage",
    "domain:projects:manage",
    "domain:asset_write",
)

LINEAGE_PENDING_INDEX = "uq_case_promotion_domain_lineage_pending"

#: (表名, 资产编码字段) —— 需要统一补齐协作字段的 L2 资产表
_L2_COLLABORATION_TABLES: tuple[tuple[str, bool], ...] = (
    # (table, needs_version_column)
    ("caliber", True),
    ("model_config", True),
    ("data_source", True),
    ("prompt_template", False),  # 已有 current_version 语义，复用之
    ("capability", False),  # 已有 version 列
)


def _has_column(bind, table: str, column: str) -> bool:
    return (
        bind.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).scalar()
        is not None
    )


def _has_index(bind, index: str) -> bool:
    return (
        bind.execute(
            sa.text(
                "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = :i"
            ),
            {"i": index},
        ).scalar()
        is not None
    )


def upgrade() -> None:
    bind = op.get_bind()

    # ---------------- sys_permission.scope ----------------
    op.add_column(
        "sys_permission",
        sa.Column(
            "scope",
            sa.String(length=16),
            nullable=False,
            server_default="PROJECT",
            comment="PLATFORM / DOMAIN / PROJECT",
        ),
    )
    # 存量回填：平台专有权限与业务域权限（项目级权限保持默认 PROJECT）
    bind.execute(
        sa.text("UPDATE sys_permission SET scope = 'PLATFORM' WHERE code = ANY(:codes)"),
        {"codes": list(_PLATFORM_PERMISSION_CODES)},
    )
    bind.execute(
        sa.text("UPDATE sys_permission SET scope = 'DOMAIN' WHERE code = ANY(:codes)"),
        {"codes": list(_DOMAIN_PERMISSION_CODES)},
    )

    # ---------------- sys_role.dev_role_id / qa_role_id ----------------
    op.add_column(
        "sys_role",
        sa.Column(
            "dev_role_id",
            sa.Integer(),
            nullable=True,
            comment="业务域角色派生的 DEV 阶段项目角色",
        ),
    )
    op.add_column(
        "sys_role",
        sa.Column(
            "qa_role_id",
            sa.Integer(),
            nullable=True,
            comment="业务域角色派生的 QA 阶段项目角色",
        ),
    )
    op.create_foreign_key(
        "fk_sys_role_dev_role_id_sys_role", "sys_role", "sys_role", ["dev_role_id"], ["id"], ondelete="SET NULL"
    )
    op.create_foreign_key(
        "fk_sys_role_qa_role_id_sys_role", "sys_role", "sys_role", ["qa_role_id"], ["id"], ondelete="SET NULL"
    )

    # ---------------- sys_api_token 扩展 ----------------
    op.alter_column("sys_api_token", "project_id", existing_type=sa.Integer(), nullable=True)
    op.add_column(
        "sys_api_token",
        sa.Column(
            "scope_type",
            sa.String(length=16),
            nullable=False,
            server_default="PROJECT",
            comment="PROJECT / USER / GLOBAL",
        ),
    )
    op.add_column(
        "sys_api_token",
        sa.Column(
            "allowed_project_ids",
            sa.JSON(),
            nullable=True,
            comment="USER 令牌可选的项目白名单；留空跟随本人全部有权项目",
        ),
    )
    bind.execute(sa.text("UPDATE sys_api_token SET scope_type = 'PROJECT' WHERE scope_type IS NULL"))

    # ---------------- case_promotion.lineage_key ----------------
    op.add_column(
        "case_promotion",
        sa.Column(
            "lineage_key",
            sa.String(length=64),
            nullable=True,
            comment="与 test_case.lineage_key 对齐的流转血缘键",
        ),
    )
    # 存量回填：优先目标用例血缘，其次源用例血缘（与 WP-07 单在途锁语义一致）
    bind.execute(
        sa.text(
            """
            UPDATE case_promotion p
               SET lineage_key = COALESCE(tc.lineage_key, sc.lineage_key)
              FROM test_case tc, test_case sc
             WHERE tc.id = p.target_case_id
               AND sc.id = p.source_case_id
               AND p.lineage_key IS NULL
            """
        )
    )
    bind.execute(
        sa.text(
            """
            UPDATE case_promotion p
               SET lineage_key = sc.lineage_key
              FROM test_case sc
             WHERE sc.id = p.source_case_id
               AND p.lineage_key IS NULL
            """
        )
    )
    if not _has_index(bind, LINEAGE_PENDING_INDEX):
        op.create_index(
            LINEAGE_PENDING_INDEX,
            "case_promotion",
            ["domain_id", "lineage_key"],
            unique=True,
            postgresql_where=sa.text("status = 'PENDING_REVIEW' AND lineage_key IS NOT NULL"),
        )

    # ---------------- environment 跨阶段协作开关 ----------------
    op.add_column(
        "environment",
        sa.Column(
            "allow_dev_debug",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="QA 共享环境是否允许同域 DEV 成员单条调试代理（严禁批量任务借用）",
        ),
    )
    op.add_column(
        "environment",
        sa.Column(
            "share_template_in_domain",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="个人环境是否可作为同域脱敏协议模板被对端只读克隆",
        ),
    )

    # ---------------- L2 资产统一协作字段 ----------------
    for table, needs_version in _L2_COLLABORATION_TABLES:
        if needs_version and not _has_column(bind, table, "version"):
            op.add_column(
                table,
                sa.Column(
                    "version",
                    sa.Integer(),
                    nullable=False,
                    server_default=sa.text("1"),
                    comment="资产版本号，发布入域时递增",
                ),
            )
        if not _has_column(bind, table, "forked_from_id"):
            op.add_column(
                table,
                sa.Column(
                    "forked_from_id",
                    sa.Integer(),
                    nullable=True,
                    comment="派生来源资产（向下 Fork 谱系）",
                ),
            )
            op.create_foreign_key(
                f"fk_{table}_forked_from_id_{table}",
                table,
                table,
                ["forked_from_id"],
                ["id"],
                ondelete="SET NULL",
            )
        if not _has_column(bind, table, "forked_from_version"):
            op.add_column(
                table,
                sa.Column(
                    "forked_from_version",
                    sa.Integer(),
                    nullable=True,
                    comment="Fork 时锁定的上游版本号（用于上游更新遮蔽告警与 Diff 吸收）",
                ),
            )
        if not _has_column(bind, table, "deprecated_at"):
            op.add_column(
                table,
                sa.Column(
                    "deprecated_at",
                    sa.DateTime(),
                    nullable=True,
                    comment="软废弃时间；非空表示已废弃但保留供历史引用",
                ),
            )
    op.add_column(
        "capability",
        sa.Column(
            "source_code",
            sa.String(length=64),
            nullable=True,
            comment="逻辑数据源编码；配置后按阶段就近路由，与物理连接解耦",
        ),
    )

    # ---------------- 4 张控制面新表 ----------------
    op.create_table(
        "domain_member",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column(
            "domain_id", sa.Integer(), sa.ForeignKey("agent_domain.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role_id", sa.Integer(), sa.ForeignKey("sys_role.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_domain_member")),
        sa.UniqueConstraint("domain_id", "user_id", name="uq_domain_member_domain_user"),
    )
    op.create_index("ix_domain_member_domain_id", "domain_member", ["domain_id"])
    op.create_index(op.f("ix_domain_member_user"), "domain_member", ["user_id"])
    op.create_index(op.f("ix_domain_member_role_id"), "domain_member", ["role_id"])

    op.create_table(
        "project_join_request",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("target_type", sa.String(length=16), nullable=False),
        sa.Column("request_kind", sa.String(length=16), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id", ondelete="CASCADE"), nullable=True),
        sa.Column("domain_id", sa.Integer(), sa.ForeignKey("agent_domain.id", ondelete="CASCADE"), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("requested_role_id", sa.Integer(), sa.ForeignKey("sys_role.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("approved_role_id", sa.Integer(), sa.ForeignKey("sys_role.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reviewer_id", sa.Integer(), sa.ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project_join_request")),
    )
    op.create_index(
        "uq_join_request_pending_project",
        "project_join_request",
        ["user_id", "project_id"],
        unique=True,
        # ARCH-001 审计修复 P0-08b：同一用户对同一项目仅允许 1 条 PENDING 申请；
        # 必须限定 target_type，避免 PROJECT 申请被 DOMAIN 维度的唯一键误伤。
        postgresql_where=sa.text(
            "status = 'PENDING' AND target_type = 'PROJECT' AND project_id IS NOT NULL"
        ),
    )
    op.create_index(
        "uq_join_request_pending_domain",
        "project_join_request",
        ["user_id", "domain_id"],
        unique=True,
        # P0-08b：PROJECT 申请会同时携带 domain_id（便于按域聚合），
        # 旧谓词 ``domain_id IS NOT NULL`` 会让同一用户对同域第 2 个项目的申请
        # 撞上唯一键直接 500；限定 ``target_type = 'DOMAIN'`` 后同域多项目可并行申请。
        postgresql_where=sa.text(
            "status = 'PENDING' AND target_type = 'DOMAIN' AND domain_id IS NOT NULL"
        ),
    )
    op.create_index("ix_join_request_target_status", "project_join_request", ["target_type", "status"])
    op.create_index("ix_join_request_project_status", "project_join_request", ["project_id", "status"])
    op.create_index("ix_join_request_domain_status", "project_join_request", ["domain_id", "status"])
    op.create_index(op.f("ix_project_join_request_project_id"), "project_join_request", ["project_id"])
    op.create_index(op.f("ix_project_join_request_domain_id"), "project_join_request", ["domain_id"])
    op.create_index(op.f("ix_project_join_request_user_id"), "project_join_request", ["user_id"])
    op.create_index(op.f("ix_project_join_request_requested_role_id"), "project_join_request", ["requested_role_id"])
    op.create_index(op.f("ix_project_join_request_approved_role_id"), "project_join_request", ["approved_role_id"])
    op.create_index(op.f("ix_project_join_request_reviewer_id"), "project_join_request", ["reviewer_id"])

    op.create_table(
        "project_invite",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("target_type", sa.String(length=16), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id", ondelete="CASCADE"), nullable=True),
        sa.Column("domain_id", sa.Integer(), sa.ForeignKey("agent_domain.id", ondelete="CASCADE"), nullable=True),
        sa.Column("role_id", sa.Integer(), sa.ForeignKey("sys_role.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("label", sa.String(length=128), nullable=True),
        sa.Column("code_prefix", sa.String(length=16), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("max_uses", sa.Integer(), nullable=False),
        sa.Column("used_count", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_project_invite")),
    )
    op.create_index("ix_project_invite_target", "project_invite", ["target_type", "project_id", "domain_id"])
    op.create_index("ix_project_invite_domain", "project_invite", ["domain_id"])
    op.create_index(op.f("ix_project_invite_code_hash"), "project_invite", ["code_hash"], unique=True)

    op.create_table(
        "domain_registration_request",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("domain_code", sa.String(length=64), nullable=False),
        sa.Column("domain_name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("stages", sa.JSON(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("applicant_id", sa.Integer(), sa.ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reviewer_id", sa.Integer(), sa.ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("created_domain_id", sa.Integer(), sa.ForeignKey("agent_domain.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_domain_registration_request")),
    )
    op.create_index(
        "uq_domain_registration_pending_code",
        "domain_registration_request",
        ["domain_code"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(op.f("ix_domain_registration_request_applicant_id"), "domain_registration_request", ["applicant_id"])
    # 与 ORM ``DomainRegistrationRequest.__table_args__`` 对齐（申请人 + 状态检索索引）
    op.create_index("ix_domain_registration_applicant", "domain_registration_request", ["applicant_id", "status"])


#: ``prompt_template.forked_from_id`` 及其外键由旧迁移 ``b5e2f8c1d7a3`` 创建；
#: 本迁移的 ``upgrade()`` 对该列仅做存在性探测、从未新增，因此 ``downgrade()``
#: 必须跳过删除，否则会误删历史谱系列并删掉非本迁移创建的外键（P0-08a）。
_FORKED_FROM_FOREIGN_TABLES: frozenset[str] = frozenset({"prompt_template"})


def downgrade() -> None:
    bind = op.get_bind()

    if _has_index(bind, "ix_domain_registration_applicant"):
        op.drop_index("ix_domain_registration_applicant", table_name="domain_registration_request")
    op.drop_table("domain_registration_request")

    op.drop_table("project_invite")

    op.drop_table("project_join_request")

    op.drop_table("domain_member")

    op.drop_column("capability", "source_code")
    for table, needs_version in reversed(_L2_COLLABORATION_TABLES):
        op.drop_column(table, "deprecated_at")
        op.drop_column(table, "forked_from_version")
        if table not in _FORKED_FROM_FOREIGN_TABLES:
            op.drop_constraint(f"fk_{table}_forked_from_id_{table}", table_name=table, type_="foreignkey")
            op.drop_column(table, "forked_from_id")
        if needs_version:
            op.drop_column(table, "version")

    op.drop_column("environment", "share_template_in_domain")
    op.drop_column("environment", "allow_dev_debug")

    if _has_index(bind, LINEAGE_PENDING_INDEX):
        op.drop_index(LINEAGE_PENDING_INDEX, table_name="case_promotion")
    op.drop_column("case_promotion", "lineage_key")

    op.drop_column("sys_api_token", "allowed_project_ids")
    op.drop_column("sys_api_token", "scope_type")
    # 存量可能已存在 project_id 为空的 USER/GLOBAL 令牌：必须在恢复 NOT NULL 之前清理，
    # 否则 alter_column 会因违反约束直接失败（P0-08a）。
    bind.execute(sa.text("DELETE FROM sys_api_token WHERE project_id IS NULL"))
    op.alter_column(
        "sys_api_token",
        "project_id",
        existing_type=sa.Integer(),
        nullable=False,
    )

    op.drop_constraint("fk_sys_role_qa_role_id_sys_role", table_name="sys_role", type_="foreignkey")
    op.drop_constraint("fk_sys_role_dev_role_id_sys_role", table_name="sys_role", type_="foreignkey")
    op.drop_column("sys_role", "qa_role_id")
    op.drop_column("sys_role", "dev_role_id")

    op.drop_column("sys_permission", "scope")
