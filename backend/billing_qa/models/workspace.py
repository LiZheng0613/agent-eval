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

from billing_qa.db.base import Base, TimestampMixin, now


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
    """用户绑定的 MCP / API 令牌（仅存 SHA-256 哈希）。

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


class ProjectJoinRequest(Base, TimestampMixin):
    """项目 / 领域加入或角色升级申请（ARCH-001 §8.3）。"""

    __tablename__ = "project_join_request"
    __table_args__ = (
        Index(
            "uq_join_request_pending_project",
            "user_id",
            "project_id",
            unique=True,
            postgresql_where=text(
                "status = 'PENDING' AND target_type = 'PROJECT' AND project_id IS NOT NULL"
            ),
        ),
        Index(
            "uq_join_request_pending_domain",
            "user_id",
            "domain_id",
            unique=True,
            # PROJECT 申请同样携带 domain_id，必须限定 target_type 才不会误伤同域多项目申请
            postgresql_where=text(
                "status = 'PENDING' AND target_type = 'DOMAIN' AND domain_id IS NOT NULL"
            ),
        ),
        Index("ix_join_request_target_status", "target_type", "status"),
        Index("ix_join_request_project_status", "project_id", "status"),
        Index("ix_join_request_domain_status", "domain_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target_type: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="PROJECT / DOMAIN"
    )
    request_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="JOIN / UPGRADE"
    )
    project_id: Mapped[int | None] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), nullable=True
    )
    domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="CASCADE"), nullable=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    requested_role_id: Mapped[int] = mapped_column(
        ForeignKey("sys_role.id", ondelete="RESTRICT"), nullable=False
    )
    approved_role_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_role.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PENDING", comment="PENDING / APPROVED / REJECTED / CANCELLED"
    )
    reviewer_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True
    )
    review_comment: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)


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


class DomainRegistrationRequest(Base, TimestampMixin):
    """新业务域注册申请（审批通过后原子建域 + DEV/QA + DOMAIN_OWNER）。"""

    __tablename__ = "domain_registration_request"
    __table_args__ = (
        Index(
            "uq_domain_registration_pending_code",
            "domain_code",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index("ix_domain_registration_applicant", "applicant_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    domain_code: Mapped[str] = mapped_column(String(64), nullable=False)
    domain_name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    stages: Mapped[list | None] = mapped_column(JSON, comment='["DEV","QA"]')
    reason: Mapped[str | None] = mapped_column(Text)
    applicant_id: Mapped[int] = mapped_column(
        ForeignKey("sys_user.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PENDING", comment="PENDING / APPROVED / REJECTED / CANCELLED"
    )
    reviewer_id: Mapped[int | None] = mapped_column(
        ForeignKey("sys_user.id", ondelete="SET NULL"), nullable=True
    )
    review_comment: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_domain_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_domain.id", ondelete="SET NULL"), nullable=True
    )
