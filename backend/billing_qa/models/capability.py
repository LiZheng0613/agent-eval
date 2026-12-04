"""数据源与数据能力（取数资产，供后台事实认证使用）。"""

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
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from billing_qa.db.base import (
    Base,
    HybridProjectScopedMixin,
    TimestampMixin,
    deprecated_at_column,
    forked_from_column,
    forked_from_version_column,
)


class DataSource(Base, TimestampMixin, HybridProjectScopedMixin):
    """取数通道：Cypher 执行器工具 / 只读 SQL / 业务系统查询接口。"""

    __tablename__ = "data_source"
    __table_args__ = (
        Index(
            "uq_data_source_code_platform",
            "code",
            unique=True,
            postgresql_where=text("project_id IS NULL AND domain_id IS NULL"),
        ),
        Index(
            "uq_data_source_code_domain",
            "domain_id",
            "code",
            unique=True,
            postgresql_where=text("project_id IS NULL AND domain_id IS NOT NULL"),
        ),
        Index(
            "uq_data_source_code_project",
            "project_id",
            "code",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        Index("ix_data_source_scope", "project_id", "domain_id"),
        Index("ix_data_source_kind", "kind", "is_active"),
        CheckConstraint(
            "project_id IS NULL OR domain_id IS NULL",
            name="scope_exclusive",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False, comment="数据源编码")
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(
        String(24), nullable=False, default="CYPHER_TOOL", comment="CYPHER_TOOL/SQL_DB/HTTP_API"
    )
    endpoint_url: Mapped[str | None] = mapped_column(String(512), comment="执行器或接口地址")
    description: Mapped[str | None] = mapped_column(Text)
    auth_config: Mapped[dict | None] = mapped_column(JSON, comment="鉴权配置（加密值由应用层解密）")
    timeout_seconds: Mapped[float] = mapped_column(Float, default=10.0, comment="单次取数超时")
    max_rows: Mapped[int] = mapped_column(Integer, default=200, comment="单次返回行数上限")
    tool_version: Mapped[str | None] = mapped_column(String(32), comment="执行器版本")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    last_probe_status: Mapped[str | None] = mapped_column(String(16))
    last_probe_latency_ms: Mapped[float | None] = mapped_column(Float)
    last_probe_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_probe_message: Mapped[str | None] = mapped_column(Text)
    # ---- ARCH-001 §4.2 统一协作字段 ----
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1"), comment="数据源配置版本号"
    )
    forked_from_id: Mapped[int | None] = forked_from_column("data_source", "派生来源数据源")
    forked_from_version: Mapped[int | None] = forked_from_version_column()
    deprecated_at: Mapped[datetime | None] = deprecated_at_column()


class Capability(Base, TimestampMixin, HybridProjectScopedMixin):
    """参数化的取数能力模板，对录用例的人员完全不可见。"""

    __tablename__ = "capability"
    __table_args__ = (
        Index(
            "uq_capability_key_platform",
            "key",
            unique=True,
            postgresql_where=text("project_id IS NULL AND domain_id IS NULL"),
        ),
        Index(
            "uq_capability_key_domain",
            "domain_id",
            "key",
            unique=True,
            postgresql_where=text("project_id IS NULL AND domain_id IS NOT NULL"),
        ),
        Index(
            "uq_capability_key_project",
            "project_id",
            "key",
            unique=True,
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        Index("ix_capability_scope", "project_id", "domain_id"),
        Index("ix_capability_status", "status", "is_active"),
        CheckConstraint(
            "project_id IS NULL OR domain_id IS NULL",
            name="scope_exclusive",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False, comment="能力键，如 bill_current")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="业务名称")
    kind: Mapped[str] = mapped_column(String(16), default="CYPHER", comment="CYPHER/SQL/API")
    description: Mapped[str | None] = mapped_column(Text, comment="业务语义描述，供路由分类")
    source_id: Mapped[int | None] = mapped_column(
        ForeignKey("data_source.id", ondelete="SET NULL"), nullable=True
    )
    query_text: Mapped[str | None] = mapped_column(Text, comment="参数化查询模板，$param 占位")
    params_schema: Mapped[list | None] = mapped_column(
        JSON, comment='[{"name":"group_id","label":"集团客户","type":"entity","required":true}]'
    )
    param_binding: Mapped[dict | None] = mapped_column(
        JSON, comment="context 槽位 → 查询参数 的机械映射"
    )
    intent_patterns: Mapped[list | None] = mapped_column(
        JSON, comment='["套餐","订购"]，用于 L1 意图路由'
    )
    lookup_queries: Mapped[dict | None] = mapped_column(
        JSON, comment="实体下拉数据来源，如 {'entity:group_id': 'MATCH ...'}"
    )
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(
        String(16), default="DRAFT", comment="DRAFT/CERTIFIED/DEPRECATED"
    )
    cert_result: Mapped[dict | None] = mapped_column(JSON, comment="认证报告")
    certified_at: Mapped[datetime | None] = mapped_column(DateTime)
    certified_by: Mapped[str | None] = mapped_column(String(64))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # ---- ARCH-001 §4.1 / §4.2：逻辑编码路由 + 统一协作字段 ----
    # 逻辑数据源编码（如 BILLING_DB）：执行时按 STAGE > DOMAIN > PLATFORM 就近路由到当前阶段同名 DataSource
    source_code: Mapped[str | None] = mapped_column(
        String(64), comment="逻辑数据源编码；配置后按阶段就近路由，与物理连接解耦"
    )
    forked_from_id: Mapped[int | None] = forked_from_column("capability", "派生来源取数能力")
    forked_from_version: Mapped[int | None] = forked_from_version_column()
    deprecated_at: Mapped[datetime | None] = deprecated_at_column()
