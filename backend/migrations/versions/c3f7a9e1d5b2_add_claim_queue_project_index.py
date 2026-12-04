"""R2 FINAL-19：抢占扫描按项目限流的复合部分索引。

Revision ID: c3f7a9e1d5b2
Revises: b7d2e9f4a1c8
Create Date: 2026-12-04 03:00:00.000000

``claim_batch`` 由「全量 QUEUED 行窗口分区」改为「每个有 QUEUED 用例的项目
LATERAL 取前 N 条」，本索引让每个项目的子查询只读 N 行（index-only），
避免 10,000+ QUEUED 行时每 2s 轮询都全量排序分区。

大表建索引硬约束：``postgresql_concurrently=True`` + ``autocommit_block()``，
不锁表、不阻塞写入；若索引已存在（手工预建）则幂等跳过。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3f7a9e1d5b2"
down_revision: str | None = "b7d2e9f4a1c8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "ix_exec_claim_queue_project"
TABLE_NAME = "execution_record"


def upgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(
        sa.text(
            "SELECT 1 FROM pg_indexes WHERE schemaname = 'public' AND indexname = :name"
        ),
        {"name": INDEX_NAME},
    ).scalar()
    if exists:
        return
    with op.get_context().autocommit_block():
        op.create_index(
            INDEX_NAME,
            TABLE_NAME,
            ["project_id", "id"],
            unique=False,
            postgresql_where=sa.text("status = 'QUEUED'"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(INDEX_NAME, table_name=TABLE_NAME, postgresql_concurrently=True)
