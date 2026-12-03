"""Phase 5 pending promotion uniqueness guard

Revision ID: c1a2b3d4e5f6
Revises: b5e2f8c1d7a3
Create Date: 2026-12-03 20:30:00.000000

为 ``case_promotion`` 增加两个部分唯一索引，兜底并发重复提单：
- 同一源用例在目标项目只允许一张待审批单；
- 同一候选坏例在目标项目只允许一张待审批转交单。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "c1a2b3d4e5f6"
down_revision: str | None = "b5e2f8c1d7a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PENDING_CASE_INDEX = "uq_case_promotion_pending_case"
PENDING_CANDIDATE_INDEX = "uq_case_promotion_pending_candidate"


def upgrade() -> None:
    op.create_index(
        PENDING_CASE_INDEX,
        "case_promotion",
        ["source_project_id", "target_project_id", "source_case_id"],
        unique=True,
        postgresql_where=(
            "status = 'PENDING_REVIEW' AND source_case_id IS NOT NULL"
        ),
    )
    op.create_index(
        PENDING_CANDIDATE_INDEX,
        "case_promotion",
        ["source_project_id", "target_project_id", "source_candidate_id"],
        unique=True,
        postgresql_where=(
            "status = 'PENDING_REVIEW' AND source_candidate_id IS NOT NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index(PENDING_CANDIDATE_INDEX, table_name="case_promotion")
    op.drop_index(PENDING_CASE_INDEX, table_name="case_promotion")
