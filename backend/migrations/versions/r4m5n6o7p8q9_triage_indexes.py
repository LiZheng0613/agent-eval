"""批量任务处理视图：补齐最新执行与 SLA 查询索引。

Revision ID: r4m5n6o7p8q9
Revises: q3l4m5n6o7p8
Create Date: 2026-12-12 15:00:00.000000

处理视图需要按 ``task_id + status + case_id`` 取每个用例最近一次失败执行，
并在打开 SLA 超期筛选时按 ``task_id + stage + due_at`` 扫描未关闭记录。
两张表都可能较大，因此索引统一使用 ``CONCURRENTLY`` + ``autocommit_block()``，
并在创建前检查 ``pg_indexes``，保证已手工预建或部分失败后重跑时幂等。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "r4m5n6o7p8q9"
down_revision: str | None = "q3l4m5n6o7p8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DUE_INDEX = "ix_case_triage_due"
LATEST_INDEX = "ix_execution_triage_latest"


def _index_exists(name: str) -> bool:
    return bool(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT 1 FROM pg_indexes WHERE schemaname = 'public' AND indexname = :name"
            ),
            {"name": name},
        )
        .scalar()
    )


def _create_due_index() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {DUE_INDEX}")
        op.create_index(
            DUE_INDEX,
            "case_triage",
            ["project_id", "task_id", "stage", "due_at"],
            unique=False,
            postgresql_where=sa.text("closed_at IS NULL"),
            postgresql_concurrently=True,
        )


def _restore_legacy_due_index() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {DUE_INDEX}")
        op.create_index(
            DUE_INDEX,
            "case_triage",
            ["project_id", "task_id", "due_at"],
            unique=False,
            postgresql_where=sa.text("closed_at IS NULL"),
            postgresql_concurrently=True,
        )


def upgrade() -> None:
    _create_due_index()
    if _index_exists(LATEST_INDEX):
        return
    with op.get_context().autocommit_block():
        op.create_index(
            LATEST_INDEX,
            "execution_record",
            ["task_id", "status", "case_id", "id"],
            unique=False,
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    if _index_exists(LATEST_INDEX):
        with op.get_context().autocommit_block():
            op.drop_index(
                LATEST_INDEX,
                table_name="execution_record",
                postgresql_concurrently=True,
            )
    _restore_legacy_due_index()
