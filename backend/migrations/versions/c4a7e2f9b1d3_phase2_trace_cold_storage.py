"""Phase 2: Trace 冷热分离（Zstd 落盘引用）

- turn_trace: 新增 trace_blob_ref / payload_size_bytes；
- execution_record: case_snapshot 改为可空，新增 trace_blob_ref。

Expand-and-Contract：不删除任何旧列，旧数据保持可读；新执行由执行器把
10 个重型轮次字段写入 .json.zst，PG 只存轻量检索列。

Revision ID: c4a7e2f9b1d3
Revises: b7d1f4a2c9e8
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4a7e2f9b1d3"
down_revision: str | None = "b7d1f4a2c9e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "turn_trace",
        sa.Column(
            "trace_blob_ref",
            sa.String(length=512),
            nullable=True,
            comment="轮次重型字段所在执行轨迹相对路径",
        ),
    )
    op.add_column(
        "turn_trace",
        sa.Column(
            "payload_size_bytes",
            sa.Integer(),
            nullable=True,
            comment="执行轨迹压缩文件字节数",
        ),
    )
    op.add_column(
        "execution_record",
        sa.Column(
            "trace_blob_ref",
            sa.String(length=512),
            nullable=True,
            comment="执行轨迹 .json.zst 相对路径（冷数据）",
        ),
    )
    op.alter_column(
        "execution_record",
        "case_snapshot",
        existing_type=sa.JSON(),
        nullable=True,
        existing_comment="执行时用例全量快照",
        comment="执行时用例全量快照（新数据落 .json.zst，PG 保留 NULL 供版本表回查）",
    )


def downgrade() -> None:
    # 可空快照回填为空对象，避免降级时 NOT NULL 约束失败。
    op.execute("UPDATE execution_record SET case_snapshot = '{}'::json WHERE case_snapshot IS NULL")
    op.alter_column(
        "execution_record",
        "case_snapshot",
        existing_type=sa.JSON(),
        nullable=False,
        existing_comment="执行时用例全量快照（新数据落 .json.zst，PG 保留 NULL 供版本表回查）",
        comment="执行时用例全量快照",
    )
    op.drop_column("execution_record", "trace_blob_ref")
    op.drop_column("turn_trace", "payload_size_bytes")
    op.drop_column("turn_trace", "trace_blob_ref")
