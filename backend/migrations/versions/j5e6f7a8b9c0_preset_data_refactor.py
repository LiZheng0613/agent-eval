"""预制角色权限基线一次性补齐（PLATFORM_AUDITOR 补齐 notification:subscribe_self）。

Revision ID: j5e6f7a8b9c0
Revises: i4d5e6f7a8b9
Create Date: 2026-12-08 01:10:00.000000

由于 ``sync_auth_seed`` 现已保留管理员对可编辑内置角色的自定义增删，
存量库通过本迁移一次性把 ``notification:subscribe_self`` 授予已存在的
``PLATFORM_AUDITOR``，避免后续重启强制覆盖管理员手工配置。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "j5e6f7a8b9c0"
down_revision: str | None = "i4d5e6f7a8b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    role_row = bind.execute(
        sa.text("SELECT id FROM sys_role WHERE code = 'PLATFORM_AUDITOR'")
    ).first()
    perm_row = bind.execute(
        sa.text("SELECT id FROM sys_permission WHERE code = 'notification:subscribe_self'")
    ).first()
    if role_row is None or perm_row is None:
        return
    exists = bind.execute(
        sa.text(
            "SELECT 1 FROM sys_role_permission "
            "WHERE role_id = :role_id AND permission_id = :perm_id"
        ),
        {"role_id": role_row[0], "perm_id": perm_row[0]},
    ).first()
    if exists is None:
        bind.execute(
            sa.text(
                "INSERT INTO sys_role_permission (role_id, permission_id, created_at) "
                "VALUES (:role_id, :perm_id, CURRENT_TIMESTAMP)"
            ),
            {"role_id": role_row[0], "perm_id": perm_row[0]},
        )


def downgrade() -> None:
    bind = op.get_bind()
    role_row = bind.execute(
        sa.text("SELECT id FROM sys_role WHERE code = 'PLATFORM_AUDITOR'")
    ).first()
    perm_row = bind.execute(
        sa.text("SELECT id FROM sys_permission WHERE code = 'notification:subscribe_self'")
    ).first()
    if role_row is None or perm_row is None:
        return
    bind.execute(
        sa.text(
            "DELETE FROM sys_role_permission "
            "WHERE role_id = :role_id AND permission_id = :perm_id"
        ),
        {"role_id": role_row[0], "perm_id": perm_row[0]},
    )
