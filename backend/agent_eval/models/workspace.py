"""工作空间（AgentDomain → Project）、项目/领域成员、入驻申请、邀请码与用户令牌。"""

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
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from agent_eval.db.base import Base, TimestampMixin, now


class ProjectStage:
    DEV = "DEV"
    QA = "QA"


class AgentDomain(Base, TimestampMixin):
    """Agent 业务域（问账 / 问计 / 问因 …）。"""

    __tablename__ = "agent_domain"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True, comment="业务域编码，如 ask-bill"
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )


class Project(Base, TimestampMixin):
    """域下的开发/测试空间。"""

    __tablename__ = "project"
    __table_args__ = (
        UniqueConstraint("domain_id", "stage", name="uq_project_domain_stage"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    domain_id: Mapped[int] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    code: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True, comment="如 ask-bill-dev"
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    stage: Mapped[str] = mapped_column(
        String(16), nullable=False, index=True, comment="DEV / QA"
    )
    description: Mapped[str | None] = mapped_column(Text)
    max_concurrency: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    trace_retention_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=14, server_default=text("14")
    )
    execution_retention_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    task_retention_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )


class ProjectMember(Base):
    """项目成员与项目级角色绑定。"""

    __tablename__ = "project_member"
    __table_args__ = (
        UniqueConstraint("project_id", "user_id", name="uq_project_member_project_user"),
        Index("ix_project_member_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role_id: Mapped[int] = mapped_column(
        ForeignKey("sys_role.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)


class SysApiToken(Base):
    """用户绑定的 MCP / API 令牌。

    鉴权只用 ``token_hash``（SHA-256）；为支持令牌持有人再次查看与复制，
    签发时额外保存 ``token_ciphertext``（``enc:v1:`` Fernet 对称密文），
    仅本人可通过专门的 reveal 接口解密，且每次查看都会写审计日志。

    ARCH-001 §7 三档作用域：

    - ``PROJECT``：锁死单个 ``project_id``（兼容存量 PAT）；
    - ``USER``：``project_id=NULL``，可选 ``allowed_project_ids`` 白名单，调用时按 Header 指定目标；
    - ``GLOBAL``：``project_id=NULL``，仅 ``SYSTEM_ADMIN`` 可签发，全平台生效。
    """

    __tablename__ = "sys_api_token"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    token_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    token_ciphertext: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="签发时的加密明文（enc:v1:），仅供令牌持有人再次查看；历史令牌为空",
    )
    scopes: Mapped[list | None] = mapped_column(JSON, nullable=False, default=list)
    scope_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="PROJECT",
        server_default="PROJECT",
        comment="PROJECT / USER / GLOBAL",
    )
    allowed_project_ids: Mapped[list | None] = mapped_column(
        JSON, nullable=True, comment="USER 令牌可选的项目白名单；留空跟随本人全部有权项目"
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)


class DomainMember(Base):
    """业务域成员与领域角色绑定（ARCH-001 §8.3）。"""

    __tablename__ = "domain_member"
    __table_args__ = (
        UniqueConstraint("domain_id", "user_id", name="uq_domain_member_domain_user"),
        Index("ix_domain_member_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    domain_id: Mapped[int] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=False
    )
    role_id: Mapped[int] = mapped_column(
        ForeignKey("sys_role.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)


class ProjectInvite(Base):
    """项目 / 领域邀请码（库内仅存 SHA-256 哈希）。"""

    __tablename__ = "project_invite"
    __table_args__ = (
        Index("ix_project_invite_target", "target_type", "project_id", "domain_id"),
        Index("ix_project_invite_domain", "domain_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target_type: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="PROJECT / DOMAIN"
    )
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), nullable=True
    )
    domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="CASCADE"), nullable=True
    )
    role_id: Mapped[int] = mapped_column(
        ForeignKey("sys_role.id", ondelete="RESTRICT"), nullable=False
    )
    label: Mapped[str | None] = mapped_column(String(128))
    code_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    code_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    max_uses: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    used_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now, nullable=False)
