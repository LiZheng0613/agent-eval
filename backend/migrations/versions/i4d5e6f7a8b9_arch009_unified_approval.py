"""ARCH-009 统一审批中心：单表归一 ``approval_request`` + Clean-Slate 旧表裁撤。

Revision ID: i4d5e6f7a8b9
Revises: h3c4d5e6f7a8
Create Date: 2026-12-07 12:00:00.000000

对应 ``docs/architecture/009-unified-approval-and-asset-governance.md``。

- 创建唯一审批事实表 ``approval_request``、7 个核心索引与参与人 RLS 策略；
- 授予低权限业务账号 ``billingqa_app`` SELECT/INSERT/UPDATE/DELETE；
- Clean-Slate 删除 ``case_promotion`` / ``project_join_request`` /
  ``domain_registration_request`` 三张旧分散审批表。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from agent_eval.db.rls import disable_rls, enable_approval_rls

revision: str = "i4d5e6f7a8b9"
down_revision: str | None = "h3c4d5e6f7a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _grant_runtime_role(table: str) -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for role in ("billingqa_app", "agenteval_app"):
        exists = bind.execute(
            sa.text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": role}
        ).first()
        if exists is None:
            continue
        op.execute(
            sa.text(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {role}"
            )
        )
        # P1-09 / P2-16：显式授予序列权限，避免新环境依赖 default privileges。
        op.execute(
            sa.text(
                f"GRANT USAGE, SELECT ON SEQUENCE {table}_id_seq TO {role}"
            )
        )


def upgrade() -> None:
    op.create_table(
        "approval_request",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False, comment="11 种审批类型（ApprovalKind）"),
        sa.Column("category", sa.String(length=16), nullable=False, comment="ASSET / CASE / ACCESS"),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="PENDING",
            comment="8 状态机（ApprovalStatus）",
        ),
        sa.Column("target_scope", sa.String(length=16), nullable=False, comment="PROJECT / DOMAIN / PLATFORM"),
        sa.Column(
            "source_domain_id",
            sa.Integer(),
            sa.ForeignKey("agent_domain.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "source_project_id",
            sa.Integer(),
            sa.ForeignKey("project.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "target_domain_id",
            sa.Integer(),
            sa.ForeignKey("agent_domain.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "target_project_id",
            sa.Integer(),
            sa.ForeignKey("project.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("resource_type", sa.String(length=32), nullable=False),
        sa.Column("resource_id", sa.Integer(), nullable=True),
        sa.Column("resource_code", sa.String(length=128), nullable=True),
        sa.Column("result_resource_id", sa.Integer(), nullable=True),
        sa.Column("source_version", sa.Integer(), nullable=True),
        sa.Column("source_updated_at", sa.DateTime(), nullable=True),
        sa.Column("source_hash", sa.String(length=64), nullable=True, comment="源非敏感字段规范化 JSON 的 SHA-256（严禁含密钥）"),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("submit_note", sa.Text(), nullable=True),
        sa.Column("detail_json", sa.JSON(), nullable=True, comment="按 kind 存放脱敏结构化明细（列表查询 defer）"),
        sa.Column(
            "requested_by_id",
            sa.Integer(),
            sa.ForeignKey("sys_user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("requested_by_name", sa.String(length=64), nullable=False),
        sa.Column(
            "reviewer_id",
            sa.Integer(),
            sa.ForeignKey("sys_user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reviewer_name", sa.String(length=64), nullable=True),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("dedupe_key", sa.String(length=160), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, comment="更新时间"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approval_request")),
    )
    op.create_index(
        "ux_approval_pending_dedupe",
        "approval_request",
        ["dedupe_key"],
        unique=True,
        postgresql_where=sa.text(
            "status = 'PENDING' AND dedupe_key IS NOT NULL"
        ),
    )
    op.create_index(
        "ix_approval_target_project",
        "approval_request",
        ["target_project_id", "status", "created_at"],
    )
    op.create_index(
        "ix_approval_target_domain",
        "approval_request",
        ["target_domain_id", "status", "created_at"],
    )
    op.create_index(
        "ix_approval_target_scope",
        "approval_request",
        ["target_scope", "kind", "status", "created_at"],
    )
    op.create_index(
        "ix_approval_requester",
        "approval_request",
        ["requested_by_id", "status", "created_at"],
    )
    op.create_index(
        "ix_approval_resource",
        "approval_request",
        ["resource_type", "resource_id", "status"],
    )
    op.create_index(
        "ix_approval_expires",
        "approval_request",
        ["expires_at"],
        postgresql_where=sa.text(
            "status = 'PENDING' AND expires_at IS NOT NULL"
        ),
    )

    enable_approval_rls(op, "approval_request")
    _grant_runtime_role("approval_request")

    # ---- Clean-Slate：删除旧分散审批表 ----
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text("DROP TABLE IF EXISTS case_promotion CASCADE"))
        op.execute(sa.text("DROP TABLE IF EXISTS project_join_request CASCADE"))
        op.execute(sa.text("DROP TABLE IF EXISTS domain_registration_request CASCADE"))
    else:
        op.drop_table("case_promotion")
        op.drop_table("project_join_request")
        op.drop_table("domain_registration_request")


def _restore_legacy_tables() -> None:
    """downgrade：完整还原三张旧分散审批表（含索引与 RLS）。"""
    from agent_eval.db.rls import enable_case_promotion_rls

    op.create_table(
        "project_join_request",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("target_type", sa.String(length=16), nullable=False),
        sa.Column("request_kind", sa.String(length=16), nullable=False),
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey("project.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "domain_id",
            sa.Integer(),
            sa.ForeignKey("agent_domain.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("sys_user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "requested_role_id",
            sa.Integer(),
            sa.ForeignKey("sys_role.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "approved_role_id",
            sa.Integer(),
            sa.ForeignKey("sys_role.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "reviewer_id",
            sa.Integer(),
            sa.ForeignKey("sys_user.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
        postgresql_where=sa.text(
            "status = 'PENDING' AND target_type = 'PROJECT' AND project_id IS NOT NULL"
        ),
    )
    op.create_index(
        "uq_join_request_pending_domain",
        "project_join_request",
        ["user_id", "domain_id"],
        unique=True,
        postgresql_where=sa.text(
            "status = 'PENDING' AND target_type = 'DOMAIN' AND domain_id IS NOT NULL"
        ),
    )
    op.create_index(
        "ix_join_request_target_status",
        "project_join_request",
        ["target_type", "status"],
    )
    op.create_index(
        "ix_join_request_project_status",
        "project_join_request",
        ["project_id", "status"],
    )
    op.create_index(
        "ix_join_request_domain_status",
        "project_join_request",
        ["domain_id", "status"],
    )
    op.create_index(
        op.f("ix_project_join_request_project_id"),
        "project_join_request",
        ["project_id"],
    )
    op.create_index(
        op.f("ix_project_join_request_domain_id"),
        "project_join_request",
        ["domain_id"],
    )
    op.create_index(
        op.f("ix_project_join_request_user_id"),
        "project_join_request",
        ["user_id"],
    )
    op.create_index(
        op.f("ix_project_join_request_requested_role_id"),
        "project_join_request",
        ["requested_role_id"],
    )
    op.create_index(
        op.f("ix_project_join_request_approved_role_id"),
        "project_join_request",
        ["approved_role_id"],
    )
    op.create_index(
        op.f("ix_project_join_request_reviewer_id"),
        "project_join_request",
        ["reviewer_id"],
    )

    op.create_table(
        "domain_registration_request",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("domain_code", sa.String(length=64), nullable=False),
        sa.Column("domain_name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("stages", sa.JSON(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "applicant_id",
            sa.Integer(),
            sa.ForeignKey("sys_user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "reviewer_id",
            sa.Integer(),
            sa.ForeignKey("sys_user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column(
            "created_domain_id",
            sa.Integer(),
            sa.ForeignKey("agent_domain.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
    op.create_index(
        op.f("ix_domain_registration_request_applicant_id"),
        "domain_registration_request",
        ["applicant_id"],
    )
    op.create_index(
        "ix_domain_registration_applicant",
        "domain_registration_request",
        ["applicant_id", "status"],
    )

    op.create_table(
        "case_promotion",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("domain_id", sa.Integer(), nullable=False),
        sa.Column("source_project_id", sa.Integer(), nullable=False),
        sa.Column("target_project_id", sa.Integer(), nullable=False),
        sa.Column("source_case_id", sa.Integer(), nullable=True),
        sa.Column("source_candidate_id", sa.Integer(), nullable=True),
        sa.Column("direction", sa.String(length=16), nullable=False),
        sa.Column("attached_trace_uid", sa.String(length=64), nullable=True),
        sa.Column("source_revision_version", sa.Integer(), nullable=False),
        sa.Column("source_snapshot", sa.JSON(), nullable=False),
        sa.Column("target_case_id", sa.Integer(), nullable=True),
        sa.Column("action_type", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("gate_report", sa.JSON(), nullable=True),
        sa.Column("evidence_snapshot", sa.JSON(), nullable=True),
        sa.Column("submit_note", sa.Text(), nullable=True),
        sa.Column("submitted_by", sa.String(length=64), nullable=False),
        sa.Column("reviewer_id", sa.Integer(), nullable=True),
        sa.Column("reviewed_by", sa.String(length=64), nullable=True),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("lineage_key", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["domain_id"],
            ["agent_domain.id"],
            name="fk_case_promotion_domain_id_agent_domain",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_project_id"],
            ["project.id"],
            name="fk_case_promotion_source_project_id_project",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["target_project_id"],
            ["project.id"],
            name="fk_case_promotion_target_project_id_project",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_case_id"],
            ["test_case.id"],
            name="fk_case_promotion_source_case_id_test_case",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["target_case_id"],
            ["test_case.id"],
            name="fk_case_promotion_target_case_id_test_case",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"],
            ["sys_user.id"],
            name="fk_case_promotion_reviewer_id_sys_user",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_promotion")),
    )
    for name, columns in (
        ("ix_case_promotion_domain_id", ["domain_id"]),
        ("ix_case_promotion_source_project_id", ["source_project_id"]),
        ("ix_case_promotion_target_project_id", ["target_project_id"]),
        ("ix_case_promotion_source_case", ["source_case_id"]),
        ("ix_case_promotion_source_status", ["source_project_id", "status", "created_at"]),
        ("ix_case_promotion_target_status", ["target_project_id", "status", "created_at"]),
        ("ix_case_promotion_domain_dir_status", ["domain_id", "direction", "status"]),
    ):
        op.create_index(name, "case_promotion", columns)
    op.create_index(
        "uq_case_promotion_pending_case",
        "case_promotion",
        ["source_project_id", "target_project_id", "source_case_id"],
        unique=True,
        postgresql_where=sa.text(
            "status = 'PENDING_REVIEW' AND source_case_id IS NOT NULL"
        ),
    )
    op.create_index(
        "uq_case_promotion_pending_candidate",
        "case_promotion",
        ["source_project_id", "target_project_id", "source_candidate_id"],
        unique=True,
        postgresql_where=sa.text(
            "status = 'PENDING_REVIEW' AND source_candidate_id IS NOT NULL"
        ),
    )
    op.create_index(
        "uq_case_promotion_domain_lineage_pending",
        "case_promotion",
        ["domain_id", "lineage_key"],
        unique=True,
        postgresql_where=sa.text(
            "status = 'PENDING_REVIEW' AND lineage_key IS NOT NULL"
        ),
    )
    enable_case_promotion_rls(op, "case_promotion")


def downgrade() -> None:
    disable_rls(op, "approval_request")
    op.drop_index("ix_approval_expires", table_name="approval_request")
    op.drop_index("ix_approval_resource", table_name="approval_request")
    op.drop_index("ix_approval_requester", table_name="approval_request")
    op.drop_index("ix_approval_target_scope", table_name="approval_request")
    op.drop_index("ix_approval_target_domain", table_name="approval_request")
    op.drop_index("ix_approval_target_project", table_name="approval_request")
    op.drop_index("ux_approval_pending_dedupe", table_name="approval_request")
    op.drop_table("approval_request")
    _restore_legacy_tables()
