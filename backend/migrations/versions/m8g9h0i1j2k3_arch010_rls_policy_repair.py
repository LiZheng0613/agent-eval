"""ARCH-010 v2.0 RLS 策略修复：补齐个人视图 / 默认指针策略。

Revision ID: m8g9h0i1j2k3
Revises: l7f8a9b0c1d2
Create Date: 2026-12-09 12:00:00.000000

R3-P3-05：``l7f8a9b0c1d2`` 曾在原地追加 ``p_case_saved_view_scope`` /
``p_case_view_default_owner``。已经 stamp 过该 revision 的环境不会因脚本
内容变化而重新执行 upgrade，因此这里用一条新 revision 幂等地重建两条策略；
新库（先执行 ``l7f8a9b0c1d2`` 已含策略）重复执行同样安全。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

from agent_eval.db.rls import (
    SAVED_VIEW_POLICY,
    VIEW_DEFAULT_POLICY,
    enable_saved_view_rls,
    enable_strict_rls,
    enable_strict_user_project_rls,
)

revision: str = "m8g9h0i1j2k3"
down_revision: str | None = "l7f8a9b0c1d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # enable_* 内部均为 DROP POLICY IF EXISTS + CREATE POLICY，可重复执行。
    enable_saved_view_rls(op, "case_saved_view")
    enable_strict_user_project_rls(op, "case_view_default")


def downgrade() -> None:
    # 还原到 l7f8a9b0c1d2 之前（仅项目维度）的强隔离策略。
    op.execute(text(f"DROP POLICY IF EXISTS {SAVED_VIEW_POLICY} ON case_saved_view"))
    op.execute(
        text(f"DROP POLICY IF EXISTS {VIEW_DEFAULT_POLICY} ON case_view_default")
    )
    enable_strict_rls(op, "case_saved_view")
    enable_strict_rls(op, "case_view_default")
