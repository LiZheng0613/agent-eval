"""外部运行底座（TelemetryProvider）L2 三级共享配置。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Float,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import (
    Base,
    HybridProjectScopedMixin,
    TimestampMixin,
    deprecated_at_column,
    forked_from_column,
    forked_from_version_column,
)


class TelemetryProvider(Base, TimestampMixin, HybridProjectScopedMixin):
    """外部运行底座观测平台（如 GDE）的抽象接入配置（ARCH-006 §4.1）。

    作用域与其它 L2 资产一致：``STAGE``（项目私有）> ``DOMAIN``（同业务域
    DEV/QA 共享）> ``PLATFORM``（全平台共享）。``auth_config`` 中的敏感字段
    由服务层 Fernet 加密后存储，严禁明文写入 Valkey 缓存。
    """

    __tablename__ = "telemetry_provider"
    __table_args__ = (
        Index(
            "uq_telemetry_provider_code_platform",
            "code",
            unique=True,
            postgresql_where=text("project_id IS NULL AND domain_id IS NULL"),
        ),
        Index(
            "uq_telemetry_provider_code_domain",
            "domain_id",
            "code",
            unique=True,
            postgresql_where=text("project_id IS NULL AND domain_id IS NOT NULL"),
        ),
        Index(
            "uq_telemetry_provider_code_project",
            "project_id",
            "code",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        Index("ix_telemetry_provider_scope", "project_id", "domain_id"),
        CheckConstraint("project_id IS NULL OR domain_id IS NULL", name="scope_exclusive"),
        CheckConstraint(
            "max_concurrency >= 1 AND max_concurrency <= 1000",
            name="ck_telemetry_provider_max_concurrency",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False, comment="底座编码")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="显示名称")
    provider_type: Mapped[str] = mapped_column(
        String(48),
        nullable=False,
        default="GENERIC_HTTP",
        server_default="GENERIC_HTTP",
        comment="GENERIC_HTTP（声明式内置）或自定义 SPI 注册名",
    )
    base_url: Mapped[str] = mapped_column(
        String(512), nullable=False, comment="观测平台根地址"
    )
    auth_config: Mapped[dict | None] = mapped_column(
        JSON, comment="底座独立鉴权（敏感字段 Fernet 加密）"
    )
    sync_timeout_seconds: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=3.0,
        server_default="3.0",
        comment="阶段 A 同步尝试最大等待秒数",
    )
    max_concurrency: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=20,
        server_default=text("20"),
        comment="单底座遥测调用并发上限，跨环境共享",
    )
    async_retry_delays: Mapped[list | None] = mapped_column(
        JSON, comment="阶段 B 退避延迟秒数序列（决定最大重试次数）"
    )
    collector_config: Mapped[dict | None] = mapped_column(
        JSON, comment="GENERIC_HTTP 管线声明或定制插件参数"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    # ---- ARCH-001 统一协作字段 ----
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
        comment="资产版本号，发布入域时递增",
    )
    forked_from_id: Mapped[int | None] = forked_from_column(
        "telemetry_provider", "派生来源底座"
    )
    forked_from_version: Mapped[int | None] = forked_from_version_column()
    deprecated_at: Mapped[datetime | None] = deprecated_at_column()
