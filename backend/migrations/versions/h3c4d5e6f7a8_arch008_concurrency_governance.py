"""ARCH-008 并发治理：环境 / 外部底座并发上限。

Revision ID: h3c4d5e6f7a8
Revises: g1a2b3c4d5e6
Create Date: 2026-12-07 10:00:00.000000

对应 ``docs/architecture/008-concurrency-governance-and-capacity.md``（ARCH-008）。

- ``environment.max_concurrency``：单环境并发上限，默认 10，范围 1–1000；
- ``telemetry_provider.max_concurrency``：单底座遥测调用并发上限，默认 20，范围 1–1000。

``downgrade()`` 先删除 CHECK 约束，再删除列，保证可完整回滚。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "h3c4d5e6f7a8"
down_revision: str | None = "g1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "environment",
        sa.Column(
            "max_concurrency",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("10"),
            comment="单环境并发上限，保护对端系统",
        ),
    )
    op.create_check_constraint(
        "ck_environment_max_concurrency",
        "environment",
        "max_concurrency >= 1 AND max_concurrency <= 1000",
    )

    op.add_column(
        "telemetry_provider",
        sa.Column(
            "max_concurrency",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("20"),
            comment="单底座遥测调用并发上限，跨环境共享",
        ),
    )
    op.create_check_constraint(
        "ck_telemetry_provider_max_concurrency",
        "telemetry_provider",
        "max_concurrency >= 1 AND max_concurrency <= 1000",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_telemetry_provider_max_concurrency",
        "telemetry_provider",
        type_="check",
    )
    op.drop_column("telemetry_provider", "max_concurrency")

    op.drop_constraint(
        "ck_environment_max_concurrency",
        "environment",
        type_="check",
    )
    op.drop_column("environment", "max_concurrency")
