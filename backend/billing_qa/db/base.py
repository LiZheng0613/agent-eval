"""SQLAlchemy 声明式基类与公共列。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, MetaData
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


def now() -> datetime:
    """统一时间源（本地时区，PostgreSQL TIMESTAMP 存储）。"""
    return datetime.now()


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=now, nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=now, onupdate=now, nullable=False, comment="更新时间"
    )


class StrictProjectScopedMixin:
    """L3 强隔离业务模型：project_id NOT NULL，受 PG FORCE RLS 约束。"""

    project_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("project.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属项目",
    )


class HybridProjectScopedMixin:
    """L2 三级共享模型：平台 / 业务域 / 阶段空间。

    作用域判定（三者互斥）：
    - ``project_id`` 非空 → ``STAGE``，仅所属阶段空间（如 ask-bill-dev）可见；
    - ``project_id`` 为空且 ``domain_id`` 非空 → ``DOMAIN``，同一业务域
      （如 ask-bill）下的 DEV/QA 阶段共享；
    - 两者皆空 → ``PLATFORM``，全平台共享。
    """

    project_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("project.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        comment="为空=平台/业务域共享；非空=阶段私有",
    )
    domain_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("agent_domain.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
        comment="非空且 project_id 为空=业务域共享",
    )

    @property
    def scope_type(self) -> str:
        """派生作用域类型，供 API 序列化与前端展示。"""
        if self.project_id is not None:
            return "STAGE"
        if self.domain_id is not None:
            return "DOMAIN"
        return "PLATFORM"


def forked_from_column(table_name: str, comment: str = "派生来源资产（向下 Fork 谱系）"):
    """L2 资产统一的 ``forked_from_id`` 自关联外键列（ARCH-001 §4.2）。"""
    return mapped_column(
        ForeignKey(f"{table_name}.id", ondelete="SET NULL"),
        nullable=True,
        comment=comment,
    )


def forked_from_version_column():
    """L2 资产统一的派生基线版本列：记录 Fork 时上游版本，用于「上游已更新」遮蔽告警。"""
    return mapped_column(
        Integer,
        nullable=True,
        comment="Fork 时锁定的上游版本号（用于上游更新遮蔽告警与 Diff 吸收）",
    )


def deprecated_at_column():
    """L2 资产统一的软废弃时间列：存在活跃引用时禁止物理删除，仅允许软废弃。"""
    return mapped_column(
        DateTime,
        nullable=True,
        comment="软废弃时间；非空表示已废弃但保留供历史引用",
    )
