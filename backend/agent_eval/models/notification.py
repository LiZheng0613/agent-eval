"""ARCH-007 通知订阅矩阵、外部通道与收件箱 ORM 模型。

数据隔离约定：

* ``notification_preference`` / ``notification_channel`` /
  ``notification_subscription`` / ``notification_delivery`` 为用户私有表，
  启用 PostgreSQL ``ENABLE + FORCE ROW LEVEL SECURITY``，策略校验
  ``app.current_user_id``（见 :mod:`agent_eval.db.rls`）。
* ``notification_event`` 是平台 / 租户级事件快照，仅保存脱敏摘要与
  ``agent_hint``，不保存用例请求报文、环境密码或 Cookie 明文。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, TimestampMixin, now


class NotificationPreference(Base, TimestampMixin):
    """用户通知总开关（站内 / WebSocket / 外部推送 / 免打扰）。"""

    __tablename__ = "notification_preference"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"),
        primary_key=True,
        comment="用户 id",
    )
    inbox_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
        comment="站内通知总开关（默认开）",
    )
    websocket_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
        comment="WebSocket 实时推送总开关（默认开）",
    )
    external_push_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="外部通道推送总开关（默认关）",
    )
    quiet_hours: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="免打扰时段配置"
    )


class NotificationChannel(Base, TimestampMixin):
    """用户自建外部接收通道（内置 GENERIC_WEBHOOK 或 SPI 插件）。"""

    __tablename__ = "notification_channel"
    __table_args__ = (
        Index("ix_notification_channel_user", "user_id"),
        Index("ix_notification_channel_user_active", "user_id", "is_active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属用户",
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="通道名称")
    channel_type: Mapped[str] = mapped_column(
        String(48),
        nullable=False,
        default="GENERIC_WEBHOOK",
        server_default=text("'GENERIC_WEBHOOK'"),
        comment="GENERIC_WEBHOOK 或 SPI 插件注册名",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    config_json: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="通道配置（敏感字段 * _encrypted Fernet 密文）"
    )
    quiet_hours: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class NotificationSubscription(Base, TimestampMixin):
    """个人中心「消息类型 × 投递目标」订阅矩阵持久化事实表。"""

    __tablename__ = "notification_subscription"
    __table_args__ = (
        Index("ix_notification_subscription_user", "user_id"),
        Index("ix_notification_subscription_event", "user_id", "event_type"),
        # 与迁移 g1a2b3c4d5e6 的表达式唯一索引 100% 对齐（NULL 归一为 0）。
        Index(
            "uq_notif_sub_cell",
            "user_id",
            "target_kind",
            text("COALESCE(channel_id, 0)"),
            "event_type",
            "scope_type",
            text("COALESCE(domain_id, 0)"),
            text("COALESCE(project_id, 0)"),
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"),
        nullable=False,
        comment="订阅人",
    )
    target_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="INBOX / WEBSOCKET / CHANNEL"
    )
    channel_id: Mapped[int | None] = mapped_column(
        ForeignKey("notification_channel.id", ondelete="CASCADE"),
        nullable=True,
        comment="仅 CHANNEL 非空",
    )
    event_type: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="精确事件编码或前缀通配，如 task.*",
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    scope_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="ALL_ACCESSIBLE",
        server_default=text("'ALL_ACCESSIBLE'"),
        comment="ALL_ACCESSIBLE / DOMAIN / PROJECT / OWN_ONLY",
    )
    domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="CASCADE"), nullable=True
    )
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), nullable=True
    )
    condition_config: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="条件阈值，如 {pass_rate_below: 95}"
    )


class NotificationEvent(Base):
    """统一通知事件快照（脱敏摘要 + 结构化 agent_hint）。"""

    __tablename__ = "notification_event"
    __table_args__ = (
        Index("ix_notification_event_type_created", "event_type", "created_at"),
        Index("ix_notification_event_project", "project_id", "created_at"),
        Index("ix_notification_event_status", "dispatch_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True, comment="UUID 幂等键"
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    level: Mapped[str] = mapped_column(
        String(16), nullable=False, default="info", server_default=text("'info'")
    )
    domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="SET NULL"), nullable=True
    )
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("project.id", ondelete="SET NULL"), nullable=True
    )
    project_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stage: Mapped[str | None] = mapped_column(String(16), nullable=True)
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True
    )
    actor_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True
    )
    resource_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="脱敏指标汇总"
    )
    agent_hint_json: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="标准 agent_hint"
    )
    dispatch_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="PENDING",
        server_default=text("'PENDING'"),
        comment="PENDING / DISPATCHED",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now, nullable=False
    )


class NotificationDelivery(Base):
    """个人收件箱条目与外部投递 Outbox。"""

    __tablename__ = "notification_delivery"
    __table_args__ = (
        Index("ix_notification_delivery_user", "user_id", "id"),
        Index("ix_notification_delivery_event", "event_id"),
        # 与迁移 g1a2b3c4d5e6 的部分索引对齐：到期 Outbox 与用户收件箱增量查询。
        Index(
            "ix_notif_delivery_outbox_due",
            "next_retry_at",
            postgresql_where=text(
                "delivery_kind = 'EXTERNAL' AND status IN ('PENDING', 'FAILED') "
                "AND next_retry_at IS NOT NULL"
            ),
        ),
        Index(
            "ix_notif_delivery_user_inbox",
            "user_id",
            text("id DESC"),
            postgresql_where=text("delivery_kind = 'INBOX'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("notification_event.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"),
        nullable=False,
        comment="投递目标用户",
    )
    delivery_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="INBOX / WEBSOCKET / EXTERNAL"
    )
    channel_id: Mapped[int | None] = mapped_column(
        ForeignKey("notification_channel.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="PENDING",
        server_default=text("'PENDING'"),
        comment="PENDING / SENDING / SENT / FAILED / SKIPPED_QUIET / DEAD",
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now, nullable=False
    )


__all__ = [
    "NotificationChannel",
    "NotificationDelivery",
    "NotificationEvent",
    "NotificationPreference",
    "NotificationSubscription",
]
