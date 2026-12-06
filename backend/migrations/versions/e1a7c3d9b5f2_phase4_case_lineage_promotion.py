"""Phase 4：用例血缘字段与跨项目晋级单。

Revision ID: e1a7c3d9b5f2
Revises: d5b8f3a1c7e2
Create Date: 2026-12-02

Expand-only 迁移：
* `test_case` 新增 `lineage_key` / `upstream_case_id` /
  `upstream_revision_version` / `case_tier` / `origin_type` 五列；
* 存量行回填 UUIDv4 血缘锚点，并按项目阶段回填用例层级；
* 新建域级跨项目 `case_promotion` 表，RLS 允许 source/target 项目双方读写。

时间列统一使用 naive `DateTime`（R14），不引入 timezone-aware 列。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from agent_eval.db.rls import disable_rls, enable_case_promotion_rls

revision: str = "e1a7c3d9b5f2"
down_revision: str | None = "d5b8f3a1c7e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ---- test_case 血缘与层级 ----
    op.add_column(
        "test_case",
        sa.Column(
            "lineage_key",
            sa.String(length=36),
            nullable=True,
            comment="同 AgentDomain 内 Dev/QA 配对锚点（UUIDv4）",
        ),
    )
    op.add_column(
        "test_case",
        sa.Column(
            "upstream_case_id",
            sa.Integer(),
            nullable=True,
            comment="Dev 用例指向的 QA 对应用例 ID",
        ),
    )
    op.create_foreign_key(
        "fk_test_case_upstream_case_id_test_case",
        "test_case",
        "test_case",
        ["upstream_case_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "test_case",
        sa.Column(
            "upstream_revision_version",
            sa.Integer(),
            nullable=True,
            comment="已同步/晋级对齐的 QA TestCaseRevision.version",
        ),
    )
    op.add_column(
        "test_case",
        sa.Column(
            "case_tier",
            sa.String(length=16),
            nullable=False,
            server_default="DEV_WORKING",
            comment="DEV_WORKING / QA_BASELINE / QA_GOLDEN",
        ),
    )
    op.add_column(
        "test_case",
        sa.Column(
            "origin_type",
            sa.String(length=24),
            nullable=False,
            server_default="MANUAL",
            comment="MANUAL / PULLED_FROM_QA / PROMOTED_FROM_DEV / MINED_FROM_TRACE",
        ),
    )

    # 存量行回填：每个用例独立血缘 UUID；层级按所属项目阶段区分。
    op.execute(
        sa.text(
            """
            UPDATE test_case
               SET lineage_key = gen_random_uuid()::text
             WHERE lineage_key IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE test_case AS c
               SET case_tier = CASE WHEN p.stage = 'QA' THEN 'QA_BASELINE' ELSE 'DEV_WORKING' END
              FROM project AS p
             WHERE p.id = c.project_id
            """
        )
    )
    op.alter_column(
        "test_case",
        "lineage_key",
        existing_type=sa.String(length=36),
        nullable=False,
    )
    op.create_index(
        "ix_test_case_project_lineage",
        "test_case",
        ["project_id", "lineage_key"],
        unique=False,
    )

    # ---- 域级跨项目晋级单 ----
    op.create_table(
        "case_promotion",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("domain_id", sa.Integer(), nullable=False),
        sa.Column("source_project_id", sa.Integer(), nullable=False),
        sa.Column("target_project_id", sa.Integer(), nullable=False),
        sa.Column("source_case_id", sa.Integer(), nullable=False),
        sa.Column("source_revision_version", sa.Integer(), nullable=False),
        sa.Column("source_snapshot", sa.JSON(), nullable=False),
        sa.Column("target_case_id", sa.Integer(), nullable=True),
        sa.Column("action_type", sa.String(length=16), nullable=False, server_default="CREATE"),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="PENDING_REVIEW",
        ),
        sa.Column("gate_report", sa.JSON(), nullable=True),
        sa.Column("evidence_snapshot", sa.JSON(), nullable=True),
        sa.Column("submit_note", sa.Text(), nullable=True),
        sa.Column("submitted_by", sa.String(length=64), nullable=False),
        sa.Column("reviewer_id", sa.Integer(), nullable=True),
        sa.Column("reviewed_by", sa.String(length=64), nullable=True),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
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
    )
    op.create_index(
        "ix_case_promotion_domain_id", "case_promotion", ["domain_id"], unique=False
    )
    op.create_index(
        "ix_case_promotion_source_project_id",
        "case_promotion",
        ["source_project_id"],
        unique=False,
    )
    op.create_index(
        "ix_case_promotion_target_project_id",
        "case_promotion",
        ["target_project_id"],
        unique=False,
    )
    op.create_index(
        "ix_case_promotion_source_case",
        "case_promotion",
        ["source_case_id"],
        unique=False,
    )
    op.create_index(
        "ix_case_promotion_source_status",
        "case_promotion",
        ["source_project_id", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_case_promotion_target_status",
        "case_promotion",
        ["target_project_id", "status", "created_at"],
        unique=False,
    )
    enable_case_promotion_rls(op, "case_promotion")


def downgrade() -> None:
    disable_rls(op, "case_promotion")
    op.drop_index("ix_case_promotion_target_status", table_name="case_promotion")
    op.drop_index("ix_case_promotion_source_status", table_name="case_promotion")
    op.drop_index("ix_case_promotion_source_case", table_name="case_promotion")
    op.drop_index("ix_case_promotion_target_project_id", table_name="case_promotion")
    op.drop_index("ix_case_promotion_source_project_id", table_name="case_promotion")
    op.drop_index("ix_case_promotion_domain_id", table_name="case_promotion")
    op.drop_table("case_promotion")

    op.drop_index("ix_test_case_project_lineage", table_name="test_case")
    op.drop_constraint(
        "fk_test_case_upstream_case_id_test_case", "test_case", type_="foreignkey"
    )
    op.drop_column("test_case", "origin_type")
    op.drop_column("test_case", "case_tier")
    op.drop_column("test_case", "upstream_revision_version")
    op.drop_column("test_case", "upstream_case_id")
    op.drop_column("test_case", "lineage_key")
