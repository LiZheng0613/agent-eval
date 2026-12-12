"""环境与被测接口配置。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from agent_eval.db.base import Base, StrictProjectScopedMixin, TimestampMixin


class Environment(Base, TimestampMixin, StrictProjectScopedMixin):
    """被测 Agent 系统环境实例。"""

    __tablename__ = "environment"
    # P3-04：与迁移 b7d1f4a2c9e8 的 DDL 严格一致——全局唯一 ix_environment_code 已被移除，
    # 编码唯一性按项目维度由 uq_environment_project_code 保证（test_wp09_polish 守护，alembic check 不漂移）。
    __table_args__ = (
        Index("uq_environment_project_code", "project_id", "code", unique=True),
        Index("ix_environment_project_archived", "project_id", "is_archived"),
        CheckConstraint(
            "max_concurrency >= 1 AND max_concurrency <= 1000",
            name="max_concurrency",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False, comment="环境编码")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="环境名称")
    description: Mapped[str | None] = mapped_column(Text, comment="环境说明")
    base_url: Mapped[str] = mapped_column(String(512), nullable=False, comment="被测系统基础地址")
    health_path: Mapped[str] = mapped_column(String(256), default="/health", comment="探活路径")
    api_method: Mapped[str] = mapped_column(String(16), default="POST", comment="对话接口方法")
    api_path: Mapped[str] = mapped_column(String(256), default="/api/chat", comment="对话接口路径")
    headers_template: Mapped[dict | None] = mapped_column(JSON, comment="自定义请求头模板")
    body_template: Mapped[dict | None] = mapped_column(JSON, comment="请求体模板，支持变量占位符")
    is_stream: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否 SSE 流式")
    extractors: Mapped[dict | None] = mapped_column(JSON, comment="JSONPath 白盒提取映射")
    pre_hook: Mapped[dict | None] = mapped_column(JSON, comment="前置接口钩子配置")
    # ---- ARCH-006：多步前置鉴权链 + 双向 Cookie + 外部底座绑定 ----
    pre_hooks: Mapped[list | None] = mapped_column(
        JSON, comment="有序多步前置配置数组；为空时兼容回退单步 pre_hook"
    )
    cookies_template: Mapped[dict | None] = mapped_column(
        JSON, comment="主对话请求显式 Cookie 键值映射"
    )
    telemetry_provider_id: Mapped[int | None] = mapped_column(
        ForeignKey("telemetry_provider.id", ondelete="SET NULL"),
        nullable=True,
        comment="绑定的外部运行底座；为空则跳过外部回填",
    )
    telemetry_binding: Mapped[dict | None] = mapped_column(
        JSON, comment="当前环境传给绑定底座的参数"
    )
    basic_auth: Mapped[dict | None] = mapped_column(
        JSON, comment="Basic 鉴权配置（username + password_encrypted）"
    )
    mtls: Mapped[dict | None] = mapped_column(
        JSON,
        comment="mTLS 双向证书配置（client_cert/client_key 加密 PEM + 可选口令与 CA）",
    )
    session_mode: Mapped[str] = mapped_column(
        String(24),
        default="SERVER_RETURNED",
        comment="会话绑定方式：SERVER_RETURNED / CLIENT_GENERATED",
    )
    timeout_seconds: Mapped[float] = mapped_column(Float, default=60.0, comment="接口超时")
    max_concurrency: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=10,
        server_default=text("10"),
        comment="单环境并发上限，保护对端系统",
    )
    verify_ssl: Mapped[bool] = mapped_column(Boolean, default=True, comment="校验 TLS")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, comment="是否启用")
    # ---- 开发环境防膨胀（Phase 1）----
    visibility: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="SHARED",
        server_default="SHARED",
        comment="SHARED / PERSONAL",
    )
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True, index=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    is_archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    last_health_status: Mapped[str | None] = mapped_column(String(16), comment="最近探活状态")
    last_health_latency_ms: Mapped[float | None] = mapped_column(Float, comment="最近探活耗时")
    last_health_at: Mapped[datetime | None] = mapped_column(DateTime, comment="最近探活时间")
    last_health_message: Mapped[str | None] = mapped_column(Text, comment="最近探活详情")
    # ---- ARCH-001 §4.4 环境跨阶段协作双通道 ----
    allow_dev_debug: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="QA 共享环境是否允许同域 DEV 成员单条调试代理（严禁批量任务借用）",
    )
    share_template_in_domain: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="个人环境是否可作为同域脱敏协议模板被对端只读克隆",
    )

    variables: Mapped[list[EnvironmentVariable]] = relationship(
        back_populates="environment",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="EnvironmentVariable.id",
    )


class EnvironmentVariable(Base, TimestampMixin, StrictProjectScopedMixin):
    """环境级全局变量池（敏感值加密存储）。"""

    __tablename__ = "environment_variable"
    __table_args__ = (
        UniqueConstraint("environment_id", "key", name="uq_env_variable_key"),
        # 多租户阶段空间：环境变量按「项目 + 环境」批量加载（迁移 b7d1f4a2c9e8）
        Index("ix_environment_variable_project_env", "project_id", "environment_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    environment_id: Mapped[int] = mapped_column(
        ForeignKey("environment.id", ondelete="CASCADE"), nullable=False, index=True
    )
    key: Mapped[str] = mapped_column(String(128), nullable=False, comment="变量名")
    value_encrypted: Mapped[str | None] = mapped_column(Text, comment="变量值（加密）")
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否敏感")
    description: Mapped[str | None] = mapped_column(String(256), comment="说明")

    environment: Mapped[Environment] = relationship(back_populates="variables")
