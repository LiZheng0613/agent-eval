"""ARCH-007：通知订阅矩阵、可插拔通道、收件箱与 Outbox（单次线性迁移）

Revision ID: g1a2b3c4d5e6
Revises: f6c2a8d4e1b9
Create Date: 2026-12-06 12:00:00.000000

依据 ``docs/architecture/007-notification-subscriptions-and-agent-loop.md`` §3：

- 新建 ``notification_preference`` / ``notification_channel`` /
  ``notification_subscription`` / ``notification_event`` /
  ``notification_delivery`` 五张表；
- 前四张用户私有表启用 PostgreSQL ``ENABLE + FORCE ROW LEVEL SECURITY``
  （``app.current_user_id``）；``notification_event`` 为平台事件快照，不做用户级 RLS；
- 建立订阅矩阵唯一索引、Outbox 到期部分索引与收件箱增量索引。

``downgrade()`` 完整可逆（先关闭 RLS，再按依赖顺序删表）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from billing_qa.db.rls import disable_rls, enable_user_owned_rls

revision: str = "g1a2b3c4d5e6"
down_revision: str | None = "f6c2a8d4e1b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ---------------- notification_preference（用户总开关，User RLS） ----------------
    op.create_table(
        "notification_preference",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column(
            "inbox_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
            comment="站内通知总开关（默认开）",
        ),
        sa.Column(
            "websocket_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
            comment="WebSocket 实时推送总开关（默认开）",
        ),
        sa.Column(
            "external_push_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="外部通道推送总开关（默认关）",
        ),
        sa.Column("quiet_hours", sa.JSON(), nullable=True, comment="免打扰时段配置"),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(["user_id"], ["sys_user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )

    # ---------------- notification_channel（外部通道配置，User RLS） ----------------
    op.create_table(
        "notification_channel",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column(
            "channel_type",
            sa.String(length=48),
            nullable=False,
            server_default=sa.text("'GENERIC_WEBHOOK'"),
        ),
        sa.Column(
            "is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "config_json", sa.JSON(), nullable=True, comment="敏感字段 *_encrypted 密文"
        ),
        sa.Column("quiet_hours", sa.JSON(), nullable=True),
        sa.Column("last_test_at", sa.DateTime(), nullable=True),
        sa.Column("last_test_status", sa.String(length=32), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(["user_id"], ["sys_user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_notification_channel_user", "notification_channel", ["user_id"])
    op.create_index(
        "ix_notification_channel_user_active",
        "notification_channel",
        ["user_id", "is_active"],
    )

    # ---------------- notification_subscription（订阅矩阵，User RLS） ----------------
    op.create_table(
        "notification_subscription",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("target_kind", sa.String(length=16), nullable=False),
        sa.Column("channel_id", sa.Integer(), nullable=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
        sa.Column(
            "scope_type",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'ALL_ACCESSIBLE'"),
        ),
        sa.Column("domain_id", sa.Integer(), nullable=True),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("condition_config", sa.JSON(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(["user_id"], ["sys_user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["notification_channel.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["domain_id"], ["agent_domain.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_notification_subscription_user", "notification_subscription", ["user_id"]
    )
    op.create_index(
        "ix_notification_subscription_event",
        "notification_subscription",
        ["user_id", "event_type"],
    )
    # 订阅矩阵唯一单元：NULL 归一为 0，避免 PostgreSQL NULL 不参与唯一比较。
    op.execute(
        sa.text(
            """
            CREATE UNIQUE INDEX uq_notif_sub_cell ON notification_subscription (
                user_id,
                target_kind,
                COALESCE(channel_id, 0),
                event_type,
                scope_type,
                COALESCE(domain_id, 0),
                COALESCE(project_id, 0)
            )
            """
        )
    )

    # ---------------- notification_event（平台事件快照） ----------------
    op.create_table(
        "notification_event",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_uid", sa.String(length=64), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column(
            "level", sa.String(length=16), nullable=False, server_default=sa.text("'info'")
        ),
        sa.Column("domain_id", sa.Integer(), nullable=True),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("project_code", sa.String(length=64), nullable=True),
        sa.Column("stage", sa.String(length=16), nullable=True),
        sa.Column("actor_user_id", sa.Integer(), nullable=True),
        sa.Column("actor_username", sa.String(length=64), nullable=True),
        sa.Column("owner_user_id", sa.Integer(), nullable=True),
        sa.Column("resource_type", sa.String(length=64), nullable=True),
        sa.Column("resource_id", sa.String(length=64), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=True, comment="脱敏指标汇总"),
        sa.Column("agent_hint_json", sa.JSON(), nullable=True, comment="标准 agent_hint"),
        sa.Column(
            "dispatch_status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'PENDING'"),
        ),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(["domain_id"], ["agent_domain.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["actor_user_id"], ["sys_user.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["owner_user_id"], ["sys_user.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_notification_event_event_uid", "notification_event", ["event_uid"], unique=True
    )
    op.create_index(
        "ix_notification_event_type_created",
        "notification_event",
        ["event_type", "created_at"],
    )
    op.create_index(
        "ix_notification_event_project", "notification_event", ["project_id", "created_at"]
    )
    op.create_index(
        "ix_notification_event_status", "notification_event", ["dispatch_status"]
    )

    # ---------------- notification_delivery（收件箱 + Outbox，User RLS） ----------------
    op.create_table(
        "notification_delivery",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("delivery_kind", sa.String(length=16), nullable=False),
        sa.Column("channel_id", sa.Integer(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'PENDING'"),
        ),
        sa.Column("read_at", sa.DateTime(), nullable=True),
        sa.Column(
            "attempts", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("next_retry_at", sa.DateTime(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["notification_event.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["sys_user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["notification_channel.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_notification_delivery_user", "notification_delivery", ["user_id", "id"]
    )
    op.create_index(
        "ix_notification_delivery_event", "notification_delivery", ["event_id"]
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_notif_delivery_outbox_due ON notification_delivery (next_retry_at)
            WHERE delivery_kind = 'EXTERNAL'
              AND status IN ('PENDING', 'FAILED')
              AND next_retry_at IS NOT NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_notif_delivery_user_inbox ON notification_delivery (user_id, id DESC)
            WHERE delivery_kind = 'INBOX'
            """
        )
    )

    # ---------------- 用户私有表 FORCE RLS ----------------
    for table in (
        "notification_preference",
        "notification_channel",
        "notification_subscription",
        "notification_delivery",
    ):
        enable_user_owned_rls(op, table)


def downgrade() -> None:
    for table in (
        "notification_delivery",
        "notification_subscription",
        "notification_channel",
        "notification_preference",
    ):
        disable_rls(op, table)

    op.execute(sa.text("DROP INDEX IF EXISTS ix_notif_delivery_user_inbox"))
    op.execute(sa.text("DROP INDEX IF EXISTS ix_notif_delivery_outbox_due"))
    op.drop_index("ix_notification_delivery_event", table_name="notification_delivery")
    op.drop_index("ix_notification_delivery_user", table_name="notification_delivery")
    op.drop_table("notification_delivery")

    op.drop_index("ix_notification_event_status", table_name="notification_event")
    op.drop_index("ix_notification_event_project", table_name="notification_event")
    op.drop_index(
        "ix_notification_event_type_created", table_name="notification_event"
    )
    op.drop_index("ix_notification_event_event_uid", table_name="notification_event")
    op.drop_table("notification_event")

    op.execute(sa.text("DROP INDEX IF EXISTS uq_notif_sub_cell"))
    op.drop_index(
        "ix_notification_subscription_event", table_name="notification_subscription"
    )
    op.drop_index(
        "ix_notification_subscription_user", table_name="notification_subscription"
    )
    op.drop_table("notification_subscription")

    op.drop_index(
        "ix_notification_channel_user_active", table_name="notification_channel"
    )
    op.drop_index("ix_notification_channel_user", table_name="notification_channel")
    op.drop_table("notification_channel")

    op.drop_table("notification_preference")
