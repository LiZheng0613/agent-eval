"""Phase 5 governance: bidirectional transfer, domain audit, prompt lineage

Revision ID: b5e2f8c1d7a3
Revises: f4c9d2a7b6e1
Create Date: 2026-12-03 18:00:00.000000

- ``case_promotion`` 扩展为双向流转单：direction / source_candidate_id /
  attached_trace_uid，source_case_id 允许为空（候选坏例直接转交）。
- ``sys_audit_log`` 增加 domain_id，支持同域跨阶段审计可见。
- ``prompt_template`` 增加 forked_from_id，记录向下派生谱系。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5e2f8c1d7a3"
down_revision: str | None = "f4c9d2a7b6e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ---------- 双向流转单 ----------
    op.add_column(
        "case_promotion",
        sa.Column(
            "direction",
            sa.String(length=16),
            nullable=False,
            server_default="DEV_TO_QA",
            comment="DEV_TO_QA / QA_TO_DEV",
        ),
    )
    op.add_column(
        "case_promotion",
        sa.Column("source_candidate_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_case_promotion_source_candidate_id_case_candidate",
        "case_promotion",
        "case_candidate",
        ["source_candidate_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "case_promotion",
        sa.Column("attached_trace_uid", sa.String(length=64), nullable=True),
    )
    op.alter_column(
        "case_promotion",
        "source_case_id",
        existing_type=sa.Integer(),
        nullable=True,
    )
    op.create_index(
        "ix_case_promotion_domain_dir_status",
        "case_promotion",
        ["domain_id", "direction", "status"],
    )

    # ---------- 域级审计 ----------
    op.add_column("sys_audit_log", sa.Column("domain_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_sys_audit_log_domain_id_agent_domain",
        "sys_audit_log",
        "agent_domain",
        ["domain_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_sys_audit_domain_created", "sys_audit_log", ["domain_id", "created_at"]
    )

    # ---------- Prompt 派生谱系 ----------
    op.add_column(
        "prompt_template", sa.Column("forked_from_id", sa.Integer(), nullable=True)
    )
    op.create_foreign_key(
        "fk_prompt_template_forked_from_id_prompt_template",
        "prompt_template",
        "prompt_template",
        ["forked_from_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_prompt_template_forked_from_id_prompt_template",
        "prompt_template",
        type_="foreignkey",
    )
    op.drop_column("prompt_template", "forked_from_id")

    op.drop_index("ix_sys_audit_domain_created", table_name="sys_audit_log")
    op.drop_constraint(
        "fk_sys_audit_log_domain_id_agent_domain",
        "sys_audit_log",
        type_="foreignkey",
    )
    op.drop_column("sys_audit_log", "domain_id")

    op.drop_index("ix_case_promotion_domain_dir_status", table_name="case_promotion")
    op.alter_column(
        "case_promotion",
        "source_case_id",
        existing_type=sa.Integer(),
        nullable=False,
    )
    op.drop_column("case_promotion", "attached_trace_uid")
    op.drop_constraint(
        "fk_case_promotion_source_candidate_id_case_candidate",
        "case_promotion",
        type_="foreignkey",
    )
    op.drop_column("case_promotion", "source_candidate_id")
    op.drop_column("case_promotion", "direction")
