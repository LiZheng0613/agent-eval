"""演示数据（新体系）：三层 RBAC 账号矩阵、入驻治理、PAT、通知与审计。

安全约定：
* 所有演示账号 ``must_change_password=False``，口令可由 ``DEMO_ACCOUNTS_PASSWORD`` 统一覆盖；
* 邀请码、PAT 只落 SHA-256 与脱敏前缀，明文仅出现在演示文档；
* 通知通道密钥按 ``*_encrypted`` 规则经 Fernet 加密。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.config import settings
from agent_eval.core.crypto import encrypt_value
from agent_eval.core.permissions import BUILTIN_ROLE_CODES
from agent_eval.core.security import hash_api_token, hash_password
from agent_eval.db.base import now
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.maintenance import MaintenanceRun
from agent_eval.models.notification import (
    NotificationChannel,
    NotificationDelivery,
    NotificationEvent,
    NotificationPreference,
    NotificationSubscription,
)
from agent_eval.models.user import (
    SysAuditLog,
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from agent_eval.models.workspace import (
    DomainMember,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)


def _password(raw: str) -> str:
    override = (settings.demo_accounts_password or "").strip()
    return override or raw


DEMO_USER_SPECS: list[dict[str, Any]] = [
    {
        "username": "platform_auditor",
        "display_name": "平台安全审计员",
        "password": "Auditor#12345",
        "role": "PLATFORM_AUDITOR",
        "email": "platform_auditor@example.com",
    },
    {
        "username": "newcomer_demo",
        "display_name": "新人入驻演示账号",
        "password": "Newcomer#12345",
        "role": "PLATFORM_MEMBER",
        "email": "newcomer_demo@example.com",
    },
    {
        "username": "bill_director",
        "display_name": "问账域负责人",
        "password": "Director#12345",
        "role": "PLATFORM_MEMBER",
        "domain_role": ("ask-bill", "DOMAIN_OWNER"),
        "email": "bill_director@example.com",
    },
    {
        "username": "bill_qa_lead",
        "display_name": "问账测试主管",
        "password": "QaLead#12345",
        "role": "PLATFORM_MEMBER",
        "domain_role": ("ask-bill", "DOMAIN_QA_LEAD"),
        "email": "bill_qa_lead@example.com",
    },
    {
        "username": "bill_dev_lead",
        "display_name": "问账开发主管",
        "password": "DevLead#12345",
        "role": "PLATFORM_MEMBER",
        "domain_role": ("ask-bill", "DOMAIN_DEV_LEAD"),
        "email": "bill_dev_lead@example.com",
    },
    {
        "username": "plan_owner",
        "display_name": "问计域负责人",
        "password": "PlanOwner#12345",
        "role": "PLATFORM_MEMBER",
        "domain_role": ("ask-plan", "DOMAIN_OWNER"),
        "email": "plan_owner@example.com",
    },
    {
        "username": "cause_viewer",
        "display_name": "问因域观察者",
        "password": "CauseViewer#12345",
        "role": "PLATFORM_MEMBER",
        "domain_role": ("ask-cause", "DOMAIN_VIEWER"),
        "email": "cause_viewer@example.com",
    },
    # ---- 兼容既有项目级账号 ----
    {
        "username": "qa_owner",
        "display_name": "项目执行者（演示）",
        "password": "CaseOwner#12345",
        "role": "PLATFORM_MEMBER",
        "email": "qa_owner@example.com",
    },
    {
        "username": "qa_reviewer",
        "display_name": "项目维护者（演示）",
        "password": "Reviewer#12345",
        "role": "PLATFORM_MEMBER",
        "email": "qa_reviewer@example.com",
    },
    {
        "username": "qa_runner",
        "display_name": "测试执行员（演示）",
        "password": "Runner#12345",
        "role": "PLATFORM_MEMBER",
        "email": "qa_runner@example.com",
    },
    {
        "username": "qa_viewer",
        "display_name": "项目观察者（演示）",
        "password": "Viewer#12345",
        "role": "PLATFORM_MEMBER",
        "email": "qa_viewer@example.com",
    },
    {
        "username": "qa_locked",
        "display_name": "被锁定账号（演示）",
        "password": "Locked#12345",
        "role": "PLATFORM_MEMBER",
        "status": "LOCKED",
        "email": "qa_locked@example.com",
    },
    {
        "username": "qa_disabled",
        "display_name": "已停用账号（演示）",
        "password": "Disabled#12345",
        "role": "PLATFORM_MEMBER",
        "status": "DISABLED",
        "email": "qa_disabled@example.com",
    },
]

PROJECT_MEMBERSHIPS: list[tuple[str, str, str]] = [
    ("qa_owner", "ask-bill-qa", "PROJECT_OWNER"),
    ("qa_owner", "ask-bill-dev", "PROJECT_MAINTAINER"),
    ("qa_owner", "ask-plan-qa", "PROJECT_RUNNER"),
    ("qa_reviewer", "ask-bill-qa", "PROJECT_MAINTAINER"),
    ("qa_reviewer", "ask-bill-dev", "PROJECT_VIEWER"),
    ("qa_reviewer", "ask-cause-qa", "CUSTOM_TRIAGE_ANALYST"),
    ("qa_runner", "ask-bill-qa", "PROJECT_RUNNER"),
    ("qa_runner", "ask-plan-qa", "PROJECT_RUNNER"),
    ("qa_runner", "ask-cause-dev", "PROJECT_RUNNER"),
    ("qa_viewer", "ask-bill-qa", "PROJECT_VIEWER"),
    ("qa_viewer", "ask-cause-qa", "PROJECT_VIEWER"),
    ("qa_locked", "ask-bill-dev", "PROJECT_VIEWER"),
    ("qa_disabled", "ask-bill-dev", "PROJECT_RUNNER"),
    ("bill_director", "ask-bill-dev", "PROJECT_OWNER"),
    ("bill_director", "ask-bill-qa", "PROJECT_OWNER"),
    ("bill_qa_lead", "ask-bill-qa", "PROJECT_OWNER"),
    ("bill_qa_lead", "ask-bill-dev", "PROJECT_VIEWER"),
    ("bill_dev_lead", "ask-bill-dev", "PROJECT_OWNER"),
    ("bill_dev_lead", "ask-bill-qa", "PROJECT_VIEWER"),
    ("plan_owner", "ask-plan-dev", "PROJECT_OWNER"),
    ("plan_owner", "ask-plan-qa", "PROJECT_OWNER"),
    ("cause_viewer", "ask-cause-dev", "PROJECT_VIEWER"),
    ("cause_viewer", "ask-cause-qa", "PROJECT_VIEWER"),
]

PLATFORM_ROLE_USERS: list[tuple[str, str]] = [
    ("platform_auditor", "PLATFORM_AUDITOR"),
    ("newcomer_demo", "PLATFORM_MEMBER"),
    ("bill_director", "PLATFORM_MEMBER"),
    ("bill_qa_lead", "PLATFORM_MEMBER"),
    ("bill_dev_lead", "PLATFORM_MEMBER"),
    ("plan_owner", "PLATFORM_MEMBER"),
    ("cause_viewer", "PLATFORM_MEMBER"),
    ("qa_owner", "PLATFORM_MEMBER"),
    ("qa_reviewer", "PLATFORM_MEMBER"),
    ("qa_runner", "PLATFORM_MEMBER"),
    ("qa_viewer", "PLATFORM_MEMBER"),
    ("qa_locked", "PLATFORM_MEMBER"),
    ("qa_disabled", "PLATFORM_MEMBER"),
]


async def ensure_custom_role(db: AsyncSession) -> SysRole:
    role = (
        await db.execute(
            select(SysRole).where(SysRole.code == "CUSTOM_TRIAGE_ANALYST")
        )
    ).scalar_one_or_none()
    if role is None:
        role = SysRole(
            code="CUSTOM_TRIAGE_ANALYST",
            name="自定义 · 缺陷分诊分析师",
            description="演示自定义项目角色：只读资产 + 候选分诊，不可发起执行。",
            scope="PROJECT",
            data_scope="ALL",
            is_system=False,
            status="ACTIVE",
        )
        db.add(role)
        await db.flush()
    wanted = {
        "project:read",
        "case:read",
        "execution:read",
        "candidate:read",
        "candidate:triage",
        "stats:read",
    }
    permission_ids = (
        await db.execute(
            select(SysPermission.id).where(SysPermission.code.in_(wanted))
        )
    ).scalars().all()
    existing = set(
        (
            await db.execute(
                select(sys_role_permission.c.permission_id).where(
                    sys_role_permission.c.role_id == role.id
                )
            )
        ).scalars().all()
    )
    for permission_id in permission_ids:
        if permission_id in existing:
            continue
        await db.execute(
            insert(sys_role_permission).values(
                role_id=role.id,
                permission_id=permission_id,
                created_at=now(),
            )
        )
    await db.flush()
    return role


async def seed_demo_users(db: AsyncSession) -> dict[str, SysUser]:
    if settings.is_production:
        return {}
    users: dict[str, SysUser] = {}
    locked_until = datetime(2027, 12, 31, 9, 0, 0)
    for spec in DEMO_USER_SPECS:
        username_lower = spec["username"].lower()
        status = spec.get("status", "ACTIVE")
        user = (
            await db.execute(
                select(SysUser).where(SysUser.username_lower == username_lower)
            )
        ).scalar_one_or_none()
        if user is None:
            user = SysUser(
                username=spec["username"],
                username_lower=username_lower,
                display_name=spec["display_name"],
                email=spec.get("email"),
                phone=None,
                password_hash=hash_password(_password(spec["password"])),
                status=status,
                locked_until=locked_until if status == "LOCKED" else None,
                must_change_password=False,
                token_version=1,
                created_by=None,
            )
            db.add(user)
            await db.flush()
        else:
            user.display_name = spec["display_name"]
            user.email = spec.get("email")
            user.status = status
            user.locked_until = locked_until if status == "LOCKED" else None
            user.must_change_password = False
        users[spec["username"]] = user
    await db.flush()
    return users


async def seed_role_bindings(
    db: AsyncSession,
    *,
    users: dict[str, SysUser],
    projects: dict[str, Any],
    domains: dict[str, Any],
) -> None:
    roles = {
        role.code: role for role in (await db.execute(select(SysRole))).scalars().all()
    }
    for username, role_code in PLATFORM_ROLE_USERS:
        user = users.get(username)
        role = roles.get(role_code)
        if user is None or role is None:
            continue
        exists = (
            await db.execute(
                select(sys_user_role.c.user_id).where(
                    sys_user_role.c.user_id == user.id,
                    sys_user_role.c.role_id == role.id,
                )
            )
        ).scalar_one_or_none()
        if exists is None:
            await db.execute(
                insert(sys_user_role).values(
                    user_id=user.id, role_id=role.id, created_at=now()
                )
            )

    for spec in DEMO_USER_SPECS:
        domain_role = spec.get("domain_role")
        if not domain_role:
            continue
        user = users.get(spec["username"])
        domain = domains.get(domain_role[0])
        role = roles.get(domain_role[1])
        if user is None or domain is None or role is None:
            continue
        exists = (
            await db.execute(
                select(DomainMember.id).where(
                    DomainMember.domain_id == domain.id,
                    DomainMember.user_id == user.id,
                )
            )
        ).scalar_one_or_none()
        if exists is None:
            db.add(
                DomainMember(domain_id=domain.id, user_id=user.id, role_id=role.id)
            )

    for username, project_code, role_code in PROJECT_MEMBERSHIPS:
        user = users.get(username)
        project = projects.get(project_code)
        role = roles.get(role_code)
        if user is None or project is None or role is None:
            continue
        exists = (
            await db.execute(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == project.id,
                    ProjectMember.user_id == user.id,
                )
            )
        ).scalar_one_or_none()
        if exists is None:
            db.add(
                ProjectMember(
                    project_id=project.id, user_id=user.id, role_id=role.id
                )
            )
    await db.flush()


async def normalize_admin(db: AsyncSession) -> None:
    admin = (
        await db.execute(
            select(SysUser).where(
                SysUser.username_lower == settings.admin_username.lower()
            )
        )
    ).scalar_one_or_none()
    if admin is None:
        return
    admin.password_hash = hash_password(settings.admin_password)
    admin.must_change_password = False
    admin.status = "ACTIVE"
    admin.locked_until = None
    await db.flush()


INVITE_SPECS: list[dict[str, Any]] = [
    {
        "code": "BILLQA2026",
        "target_type": "PROJECT",
        "project": "ask-bill-qa",
        "domain": None,
        "role": "PROJECT_RUNNER",
        "label": "问账 QA 回归执行邀请码（演示）",
        "max_uses": 20,
        "used_count": 3,
        "expires_in_days": 180,
        "revoked": False,
    },
    {
        "code": "BILLDEV2026",
        "target_type": "DOMAIN",
        "project": None,
        "domain": "ask-bill",
        "role": "DOMAIN_VIEWER",
        "label": "问账业务域观察者邀请码（演示）",
        "max_uses": 10,
        "used_count": 1,
        "expires_in_days": 90,
        "revoked": False,
    },
    {
        "code": "EXHAUSTED2026",
        "target_type": "PROJECT",
        "project": "ask-plan-qa",
        "domain": None,
        "role": "PROJECT_VIEWER",
        "label": "已用尽的问计 QA 邀请码（演示）",
        "max_uses": 2,
        "used_count": 2,
        "expires_in_days": 30,
        "revoked": False,
    },
    {
        "code": "REVOKED2026",
        "target_type": "PROJECT",
        "project": "ask-bill-dev",
        "domain": None,
        "role": "PROJECT_VIEWER",
        "label": "已吊销的问账 DEV 邀请码（演示）",
        "max_uses": 5,
        "used_count": 0,
        "expires_in_days": 60,
        "revoked": True,
    },
]


def hash_invite_code(raw_code: str) -> str:
    return hashlib.sha256(raw_code.strip().upper().encode("utf-8")).hexdigest()


async def seed_invites(
    db: AsyncSession,
    *,
    projects: dict[str, Any],
    domains: dict[str, Any],
    roles: dict[str, SysRole],
    admin_id: int | None,
) -> list[ProjectInvite]:
    rows: list[ProjectInvite] = []
    base = datetime(2026, 11, 10, 9, 0, 0)
    for spec in INVITE_SPECS:
        role = roles.get(spec["role"])
        if role is None:
            continue
        exists = (
            await db.execute(
                select(ProjectInvite).where(
                    ProjectInvite.code_hash == hash_invite_code(spec["code"])
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            rows.append(exists)
            continue
        row = ProjectInvite(
            target_type=spec["target_type"],
            project_id=projects[spec["project"]].id if spec["project"] else None,
            domain_id=domains[spec["domain"]].id if spec["domain"] else None,
            role_id=role.id,
            label=spec["label"],
            code_prefix=spec["code"][:4],
            code_hash=hash_invite_code(spec["code"]),
            max_uses=spec["max_uses"],
            used_count=spec["used_count"],
            expires_at=base + timedelta(days=spec["expires_in_days"]),
            revoked_at=base + timedelta(days=10) if spec["revoked"] else None,
            created_by=admin_id,
            created_at=base,
        )
        db.add(row)
        await db.flush()
        rows.append(row)
    return rows


async def seed_join_requests(
    db: AsyncSession,
    *,
    users: dict[str, SysUser],
    projects: dict[str, Any],
    domains: dict[str, Any],
    roles: dict[str, SysRole],
    reviewer_id: int | None,
) -> None:
    base = datetime(2026, 11, 12, 10, 0, 0)
    specs = [
        {
            "target_type": "PROJECT",
            "request_kind": "JOIN",
            "user": "newcomer_demo",
            "project": "ask-cause-dev",
            "domain": "ask-cause",
            "role": "PROJECT_VIEWER",
            "status": "PENDING",
            "reason": "新人入职，申请加入问因 DEV 项目观察学习。",
        },
        {
            "target_type": "DOMAIN",
            "request_kind": "JOIN",
            "user": "newcomer_demo",
            "project": None,
            "domain": "ask-cause",
            "role": "DOMAIN_VIEWER",
            "status": "PENDING",
            "reason": "希望了解问因域故障归因业务。",
        },
        {
            "target_type": "PROJECT",
            "request_kind": "JOIN",
            "user": "qa_runner",
            "project": "ask-plan-qa",
            "domain": "ask-plan",
            "role": "PROJECT_RUNNER",
            "status": "APPROVED",
            "reason": "承担问计域回归执行。",
        },
        {
            "target_type": "DOMAIN",
            "request_kind": "UPGRADE",
            "user": "qa_viewer",
            "project": None,
            "domain": "ask-bill",
            "role": "DOMAIN_QA_LEAD",
            "status": "REJECTED",
            "reason": "申请升级为问账测试主管。",
        },
        {
            "target_type": "PROJECT",
            "request_kind": "JOIN",
            "user": "cause_viewer",
            "project": "ask-bill-qa",
            "domain": "ask-bill",
            "role": "PROJECT_VIEWER",
            "status": "REJECTED",
            "reason": "跨域临时查看问账数据。",
        },
    ]
    for index, spec in enumerate(specs):
        user = users.get(spec["user"])
        role = roles.get(spec["role"])
        if user is None or role is None:
            continue
        exists = (
            await db.execute(
                select(ApprovalRequest.id).where(
                    ApprovalRequest.requested_by_id == user.id,
                    ApprovalRequest.category == "ACCESS",
                    ApprovalRequest.status == ("WITHDRAWN" if spec["status"] == "CANCELLED" else spec["status"]),
                    ApprovalRequest.submit_note == spec["reason"],
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            continue
        created = base + timedelta(days=index)
        is_project = spec["target_type"] == "PROJECT"
        target_project_id = projects[spec["project"]].id if spec["project"] else None
        target_domain_id = domains[spec["domain"]].id if spec["domain"] else None
        kind = (
            ("UPGRADE_PROJECT_ROLE" if spec["request_kind"] == "UPGRADE" else "JOIN_PROJECT")
            if is_project
            else ("UPGRADE_DOMAIN_ROLE" if spec["request_kind"] == "UPGRADE" else "JOIN_DOMAIN")
        )
        status = "WITHDRAWN" if spec["status"] == "CANCELLED" else spec["status"]
        dedupe = (
            f"ACCESS:P:{target_project_id}:U:{user.id}"
            if is_project
            else f"ACCESS:D:{target_domain_id}:U:{user.id}"
        )
        db.add(
            ApprovalRequest(
                kind=kind,
                category="ACCESS",
                status=status,
                target_scope=spec["target_type"],
                source_domain_id=target_domain_id if is_project else None,
                source_project_id=target_project_id,
                target_domain_id=target_domain_id,
                target_project_id=target_project_id,
                resource_type="project_member" if is_project else "domain_member",
                resource_code=(projects[spec["project"]].code if is_project and spec["project"] else None),
                title=f"入组 / 角色升级申请 · {spec['role']}",
                summary=spec["reason"],
                submit_note=spec["reason"],
                detail_json={
                    "requested_role_id": role.id,
                    "requested_role_code": role.code,
                    "requested_role_name": role.name,
                    "approved_role_id": role.id if spec["status"] == "APPROVED" else None,
                    "approved_role_code": role.code if spec["status"] == "APPROVED" else None,
                },
                requested_by_id=user.id,
                requested_by_name=user.username,
                reviewer_id=reviewer_id if spec["status"] != "PENDING" else None,
                review_comment=(
                    "同意加入。"
                    if spec["status"] == "APPROVED"
                    else "权限范围与岗位不匹配，暂不通过。"
                    if spec["status"] == "REJECTED"
                    else None
                ),
                reviewed_at=created + timedelta(days=1)
                if spec["status"] != "PENDING"
                else None,
                dedupe_key=dedupe if status == "PENDING" else None,
                created_at=created,
                updated_at=created,
            )
        )
    await db.flush()


async def seed_domain_registration_requests(
    db: AsyncSession,
    *,
    users: dict[str, SysUser],
    reviewer_id: int | None,
) -> None:
    applicant = users.get("newcomer_demo") or users.get("qa_owner")
    if applicant is None:
        return
    base = datetime(2026, 11, 15, 11, 0, 0)
    specs = [
        {
            "code": "ask-ops",
            "name": "问维",
            "status": "PENDING",
            "description": "运维问答域：故障处置、变更查询与巡检问答。",
            "reason": "运维团队希望复用评测平台治理运维 Agent。",
            "review_comment": None,
            "reviewed_at": None,
        },
        {
            "code": "ask-data",
            "name": "问数",
            "status": "REJECTED",
            "description": "经营分析问答域。",
            "reason": "申请新建经营分析问答域。",
            "review_comment": "当前阶段聚焦 3 个核心域，暂不扩张；下一季度再评估。",
            "reviewed_at": base + timedelta(days=2),
        },
    ]
    for spec in specs:
        exists = (
            await db.execute(
                select(ApprovalRequest.id).where(
                    ApprovalRequest.kind == "DOMAIN_REGISTRATION",
                    ApprovalRequest.resource_code == spec["code"],
                    ApprovalRequest.status == spec["status"],
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            continue
        db.add(
            ApprovalRequest(
                kind="DOMAIN_REGISTRATION",
                category="ACCESS",
                status=spec["status"],
                target_scope="PLATFORM",
                resource_type="agent_domain",
                resource_code=spec["code"],
                title=f"新业务域注册申请 · {spec['name']}",
                summary=spec["reason"],
                submit_note=spec["reason"],
                detail_json={
                    "domain_code": spec["code"],
                    "domain_name": spec["name"],
                    "description": spec["description"],
                    "stages": ["DEV", "QA"],
                },
                requested_by_id=applicant.id,
                requested_by_name=applicant.username,
                reviewer_id=reviewer_id if spec["status"] != "PENDING" else None,
                review_comment=spec["review_comment"],
                reviewed_at=spec["reviewed_at"],
                dedupe_key=f"DOMAIN_REG:{spec['code'].lower()}" if spec["status"] == "PENDING" else None,
                created_at=base,
                updated_at=base,
            )
        )
    await db.flush()


TOKEN_SPECS: list[dict[str, Any]] = [
    {
        "raw": "ae_pat_bill_qa_pipeline_2026",
        "user": "qa_runner",
        "project": "ask-bill-qa",
        "name": "问账 QA 回归流水线 PAT",
        "scope_type": "PROJECT",
        "scopes": ["task:start", "execution:read", "stats:read"],
        "expires_in_days": 90,
        "revoked": False,
    },
    {
        "raw": "ae_pat_bill_dev_debug_2026",
        "user": "qa_owner",
        "project": "ask-bill-dev",
        "name": "问账 DEV 单条调测 PAT",
        "scope_type": "PROJECT",
        "scopes": ["case:read", "execution:read"],
        "expires_in_days": 30,
        "revoked": False,
    },
    {
        "raw": "ae_pat_cross_project_owner_2026",
        "user": "qa_owner",
        "project": None,
        "name": "跨项目只读 PAT（白名单）",
        "scope_type": "USER",
        "scopes": ["case:read", "execution:read", "stats:read"],
        "allowed_projects": ["ask-bill-qa", "ask-plan-qa", "ask-cause-qa"],
        "expires_in_days": 60,
        "revoked": False,
    },
    {
        "raw": "ae_adm_platform_ops_2026",
        "user": "admin",
        "project": None,
        "name": "平台运维全局令牌",
        "scope_type": "GLOBAL",
        "scopes": ["case:read", "execution:read", "stats:read", "ops:workers:read"],
        "expires_in_days": None,
        "revoked": False,
    },
    {
        "raw": "ae_pat_expired_2024",
        "user": "qa_runner",
        "project": "ask-bill-dev",
        "name": "已过期令牌（演示）",
        "scope_type": "PROJECT",
        "scopes": ["case:read"],
        "expires_in_days": -30,
        "revoked": False,
    },
    {
        "raw": "ae_pat_revoked_2026",
        "user": "qa_reviewer",
        "project": "ask-bill-qa",
        "name": "已吊销令牌（演示）",
        "scope_type": "PROJECT",
        "scopes": ["case:read"],
        "expires_in_days": 30,
        "revoked": True,
    },
]


async def seed_api_tokens(
    db: AsyncSession,
    *,
    users: dict[str, SysUser],
    projects: dict[str, Any],
) -> list[SysApiToken]:
    base = datetime(2026, 11, 6, 9, 0, 0)
    rows: list[SysApiToken] = []
    for spec in TOKEN_SPECS:
        user = users.get(spec["user"])
        if user is None:
            continue
        token_hash = hash_api_token(spec["raw"])
        exists = (
            await db.execute(
                select(SysApiToken).where(SysApiToken.token_hash == token_hash)
            )
        ).scalar_one_or_none()
        if exists is not None:
            rows.append(exists)
            continue
        expires = (
            base + timedelta(days=spec["expires_in_days"])
            if spec.get("expires_in_days") is not None
            else None
        )
        row = SysApiToken(
            user_id=user.id,
            project_id=projects[spec["project"]].id if spec.get("project") else None,
            name=spec["name"],
            token_prefix=spec["raw"][:16],
            token_hash=token_hash,
            scopes=list(spec["scopes"]),
            scope_type=spec["scope_type"],
            allowed_project_ids=(
                [projects[code].id for code in spec["allowed_projects"]]
                if spec.get("allowed_projects")
                else None
            ),
            expires_at=expires,
            last_used_at=base + timedelta(days=3),
            revoked_at=base + timedelta(days=12) if spec["revoked"] else None,
            created_at=base,
        )
        db.add(row)
        await db.flush()
        rows.append(row)
    return rows


async def seed_notifications(
    db: AsyncSession,
    *,
    users: dict[str, SysUser],
    projects: dict[str, Any],
    domains: dict[str, Any],
    refs: dict[str, Any],
) -> None:
    base = datetime(2026, 11, 18, 9, 0, 0)
    preference_users = [
        "admin",
        "bill_director",
        "bill_qa_lead",
        "bill_dev_lead",
        "qa_owner",
        "qa_reviewer",
    ]
    for username in preference_users:
        user = users.get(username)
        if user is None:
            continue
        row = await db.get(NotificationPreference, user.id)
        if row is None:
            row = NotificationPreference(user_id=user.id)
            db.add(row)
        row.inbox_enabled = True
        row.websocket_enabled = True
        row.external_push_enabled = username in {"bill_qa_lead", "qa_owner"}
        row.quiet_hours = (
            {"start": "22:00", "end": "08:00", "timezone": "Asia/Shanghai"}
            if username == "bill_qa_lead"
            else None
        )
    await db.flush()

    channel_specs = [
        {
            "user": "qa_owner",
            "name": "质量治理飞书群 Webhook",
            "url": "https://hooks.example.com/agent-eval/quality",
            "active": True,
            "status": "OK",
            "error": None,
        },
        {
            "user": "bill_qa_lead",
            "name": "问账 QA 告警 Webhook（已停用）",
            "url": "https://hooks.example.com/agent-eval/bill-qa",
            "active": False,
            "status": "FAILED",
            "error": "HTTP 503：目标服务不可用",
        },
    ]
    channels: dict[str, NotificationChannel] = {}
    for spec in channel_specs:
        user = users.get(spec["user"])
        if user is None:
            continue
        exists = (
            await db.execute(
                select(NotificationChannel).where(
                    NotificationChannel.user_id == user.id,
                    NotificationChannel.name == spec["name"],
                )
            )
        ).scalar_one_or_none()
        config = {
            "url": spec["url"],
            "method": "POST",
            "headers": {"X-Demo-Source": "agent-eval"},
            "signing_secret_encrypted": encrypt_value("demo-signing-secret"),
            "bearer_token_encrypted": encrypt_value("demo-bearer-token"),
        }
        if exists is None:
            exists = NotificationChannel(
                user_id=user.id,
                name=spec["name"],
                channel_type="GENERIC_WEBHOOK",
                is_active=spec["active"],
                config_json=config,
                last_test_at=base,
                last_test_status=spec["status"],
                last_error=spec["error"],
            )
            db.add(exists)
            await db.flush()
        else:
            exists.config_json = config
            exists.is_active = spec["active"]
            exists.last_test_status = spec["status"]
            exists.last_error = spec["error"]
        channels[spec["user"]] = exists
    await db.flush()

    subscription_specs = [
        ("qa_owner", "INBOX", None, "*", "ALL_ACCESSIBLE", None, None, None),
        ("qa_owner", "WEBSOCKET", None, "task.*", "OWN_ONLY", None, None, None),
        ("qa_owner", "CHANNEL", "qa_owner", "quality.pass_rate_drop", "PROJECT", None, "ask-bill-qa", {"pass_rate_below": 90}),
        ("qa_owner", "CHANNEL", "qa_owner", "task.failed", "DOMAIN", "ask-bill", None, None),
        ("bill_qa_lead", "INBOX", None, "quality.*", "DOMAIN", "ask-bill", None, None),
        ("bill_qa_lead", "WEBSOCKET", None, "case_promotion.*", "DOMAIN", "ask-bill", None, None),
        ("bill_director", "INBOX", None, "*", "ALL_ACCESSIBLE", None, None, None),
        ("bill_dev_lead", "INBOX", None, "case_transfer.*", "PROJECT", None, "ask-bill-dev", None),
        ("admin", "INBOX", None, "admin.*", "ALL_ACCESSIBLE", None, None, None),
        ("qa_reviewer", "INBOX", None, "case_promotion.*", "PROJECT", None, "ask-bill-qa", None),
    ]
    for (
        username,
        target_kind,
        channel_user,
        event_type,
        scope_type,
        domain,
        project_code,
        condition,
    ) in subscription_specs:
        user = users.get(username)
        if user is None:
            continue
        channel_id = (
            channels[channel_user].id
            if target_kind == "CHANNEL" and channel_user in channels
            else None
        )
        exists = (
            await db.execute(
                select(NotificationSubscription.id).where(
                    NotificationSubscription.user_id == user.id,
                    NotificationSubscription.target_kind == target_kind,
                    NotificationSubscription.event_type == event_type,
                    NotificationSubscription.scope_type == scope_type,
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            continue
        db.add(
            NotificationSubscription(
                user_id=user.id,
                target_kind=target_kind,
                channel_id=channel_id,
                event_type=event_type,
                enabled=True,
                scope_type=scope_type,
                domain_id=domains[domain].id if domain else None,
                project_id=projects[project_code].id if project_code else None,
                condition_config=condition,
            )
        )
    await db.flush()

    task_id = refs.get("task_id")
    execution_id = refs.get("execution_id")
    promotion_id = refs.get("promotion_id")
    event_specs = [
        {
            "uid": "evt-demo-task-completed",
            "type": "task.completed",
            "category": "TASK",
            "level": "success",
            "project": "ask-bill-qa",
            "title": "问账全量回归完成：通过率 77.4%",
            "message": "DEMO-TASK-001 已完成 67 条用例，通过 53 条、失败 11 条、异常 2 条、熔断 1 条。",
            "payload": {"pass_rate": 77.4, "total": 67},
            "hint": {"task_id": task_id, "project_code": "ask-bill-qa"},
            "days_ago": 3,
        },
        {
            "uid": "evt-demo-quality-drop",
            "type": "quality.pass_rate_drop",
            "category": "QUALITY",
            "level": "warning",
            "project": "ask-bill-qa",
            "title": "问账域通过率跌破 90% 阈值",
            "message": "最近一次全量回归通过率 77.4%，低于订阅阈值 90%，请关注失败用例归因。",
            "payload": {"pass_rate": 77.4, "threshold": 90},
            "hint": {"task_id": task_id, "project_code": "ask-bill-qa"},
            "days_ago": 2,
        },
        {
            "uid": "evt-demo-promotion-submitted",
            "type": "case_promotion.submitted",
            "category": "CASE_FLOW",
            "level": "info",
            "project": "ask-bill-qa",
            "title": "收到新的 DEV→QA 用例晋级申请",
            "message": "问账开发提交「账单费用构成明细」晋级申请，等待 QA 审批。",
            "payload": {"status": "PENDING_REVIEW"},
            "hint": {"promotion_id": promotion_id, "project_code": "ask-bill-qa"},
            "days_ago": 1,
        },
        {
            "uid": "evt-demo-telemetry-failed",
            "type": "telemetry.backfill_failed",
            "category": "TELEMETRY",
            "level": "error",
            "project": "ask-cause-qa",
            "title": "Telemetry 回填失败：Provider 不可用",
            "message": "问因 QA 环境的观测底座 Provider 探活异常，部分执行记录回填失败。",
            "payload": {"telemetry_status": "FAILED", "provider": "TELEM-CAUSE-FAILED"},
            "hint": {"execution_id": execution_id, "project_code": "ask-cause-qa"},
            "days_ago": 1,
        },
        {
            "uid": "evt-demo-security",
            "type": "admin.security_event",
            "category": "PLATFORM",
            "level": "warning",
            "project": "ask-bill-qa",
            "title": "检测到账号锁定事件",
            "message": "演示账号 qa_locked 连续登录失败被锁定，锁定截止 2027-12-31 09:00。",
            "payload": {"username": "qa_locked"},
            "hint": None,
            "days_ago": 0,
        },
    ]
    events: dict[str, NotificationEvent] = {}
    for index, spec in enumerate(event_specs):
        exists = (
            await db.execute(
                select(NotificationEvent).where(
                    NotificationEvent.event_uid == spec["uid"]
                )
            )
        ).scalar_one_or_none()
        project = projects.get(spec["project"])
        if exists is None:
            exists = NotificationEvent(
                event_uid=spec["uid"],
                event_type=spec["type"],
                category=spec["category"],
                level=spec["level"],
                domain_id=project.domain_id if project else None,
                project_id=project.id if project else None,
                project_code=spec["project"],
                stage=project.stage if project else None,
                actor_user_id=users.get("qa_owner").id if users.get("qa_owner") else None,
                actor_username="qa_owner",
                owner_user_id=users.get("qa_owner").id if users.get("qa_owner") else None,
                resource_type="task" if "task_id" in (spec["hint"] or {}) else "promotion",
                resource_id=str((spec["hint"] or {}).get("task_id") or ""),
                title=spec["title"],
                message=spec["message"],
                payload_json=spec["payload"],
                agent_hint_json=spec["hint"],
                dispatch_status="DISPATCHED",
                created_at=base - timedelta(days=spec["days_ago"], hours=index),
            )
            db.add(exists)
            await db.flush()
        events[spec["uid"]] = exists

    delivery_users = {
        "admin": users.get("admin"),
        "bill_director": users.get("bill_director"),
        "bill_qa_lead": users.get("bill_qa_lead"),
        "qa_owner": users.get("qa_owner"),
    }
    delivery_plan = [
        ("evt-demo-task-completed", ["qa_owner", "bill_qa_lead"], "INBOX", "SENT", True),
        ("evt-demo-quality-drop", ["bill_qa_lead", "bill_director"], "INBOX", "SENT", False),
        ("evt-demo-promotion-submitted", ["bill_qa_lead", "qa_owner"], "INBOX", "SENT", False),
        ("evt-demo-telemetry-failed", ["admin", "qa_owner"], "INBOX", "SENT", False),
        ("evt-demo-security", ["admin"], "INBOX", "SENT", False),
        ("evt-demo-task-completed", ["qa_owner"], "WEBSOCKET", "SENT", True),
    ]
    for uid, targets, kind, status, read in delivery_plan:
        event = events.get(uid)
        if event is None:
            continue
        for target in targets:
            user = delivery_users.get(target)
            if user is None:
                continue
            exists = (
                await db.execute(
                    select(NotificationDelivery.id).where(
                        NotificationDelivery.event_id == event.id,
                        NotificationDelivery.user_id == user.id,
                        NotificationDelivery.delivery_kind == kind,
                    )
                )
            ).scalar_one_or_none()
            if exists is not None:
                continue
            db.add(
                NotificationDelivery(
                    event_id=event.id,
                    user_id=user.id,
                    delivery_kind=kind,
                    status=status,
                    read_at=event.created_at + timedelta(hours=1) if read else None,
                    attempts=1,
                    sent_at=event.created_at + timedelta(seconds=5),
                    created_at=event.created_at,
                )
            )

    external_plan = [
        ("evt-demo-task-completed", "qa_owner", "SENT", 200, None, 1),
        ("evt-demo-quality-drop", "bill_qa_lead", "SKIPPED_QUIET", None, "免打扰时段，跳过外部推送", 0),
        ("evt-demo-promotion-submitted", "qa_owner", "FAILED", 503, "HTTP 503：目标服务不可用", 2),
        ("evt-demo-security", "admin", "DEAD", 410, "重试次数耗尽（DEAD）", 5),
    ]
    for uid, target, status, http_status, error, attempts in external_plan:
        event = events.get(uid)
        user = delivery_users.get(target)
        if event is None or user is None:
            continue
        exists = (
            await db.execute(
                select(NotificationDelivery.id).where(
                    NotificationDelivery.event_id == event.id,
                    NotificationDelivery.user_id == user.id,
                    NotificationDelivery.delivery_kind == "EXTERNAL",
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            continue
        channel = channels.get(target)
        db.add(
            NotificationDelivery(
                event_id=event.id,
                user_id=user.id,
                delivery_kind="EXTERNAL",
                channel_id=channel.id if channel else None,
                status=status,
                attempts=attempts,
                http_status=http_status,
                error_message=error,
                sent_at=event.created_at + timedelta(seconds=10),
                next_retry_at=(
                    datetime(2027, 12, 31, 9, 0, 0)
                    if status == "FAILED"
                    else None
                ),
                created_at=event.created_at,
            )
        )
    await db.flush()


async def seed_maintenance_runs(
    db: AsyncSession,
    *,
    projects: dict[str, Any],
    operator: str = "admin",
) -> None:
    base = datetime(2026, 11, 14, 2, 0, 0)
    specs = [
        {
            "project": "ask-bill-qa",
            "dry_run": True,
            "status": "COMPLETED",
            "categories": ["EXECUTION", "TRACE", "TASK"],
            "stats": {"executions": 12, "traces": 12, "tasks": 2, "freed_bytes": 0},
            "hours": 0,
        },
        {
            "project": "ask-bill-qa",
            "dry_run": False,
            "status": "COMPLETED",
            "categories": ["EXECUTION", "TRACE", "TASK"],
            "stats": {"executions": 12, "traces": 12, "tasks": 2, "freed_bytes": 18874368},
            "hours": 1,
        },
        {
            "project": "ask-bill-dev",
            "dry_run": False,
            "status": "COMPLETED",
            "categories": ["EXECUTION", "TRACE"],
            "stats": {"executions": 20, "traces": 20, "freed_bytes": 25165824},
            "hours": 24,
        },
        {
            "project": "ask-plan-qa",
            "dry_run": True,
            "status": "COMPLETED",
            "categories": ["EXECUTION", "TRACE", "TASK", "AUDIT"],
            "stats": {"executions": 4, "traces": 4, "tasks": 1, "audits": 3, "freed_bytes": 0},
            "hours": 48,
        },
    ]
    for spec in specs:
        project = projects.get(spec["project"])
        if project is None:
            continue
        started = base - timedelta(hours=spec["hours"])
        exists = (
            await db.execute(
                select(MaintenanceRun.id).where(
                    MaintenanceRun.project_id == project.id,
                    MaintenanceRun.started_at == started,
                    MaintenanceRun.dry_run == spec["dry_run"],
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            continue
        db.add(
            MaintenanceRun(
                project_id=project.id,
                job_name="data_cleanup",
                trigger_type="SCHEDULE" if spec["hours"] else "MANUAL",
                operator=operator,
                dry_run=spec["dry_run"],
                status=spec["status"],
                categories=spec["categories"],
                stats=spec["stats"],
                started_at=started,
                finished_at=started + timedelta(minutes=3),
            )
        )
    await db.flush()


async def seed_audit_logs(
    db: AsyncSession,
    *,
    users: dict[str, SysUser],
    projects: dict[str, Any],
    domains: dict[str, Any],
    refs: dict[str, Any],
) -> None:
    """写入覆盖全平台业务的干净审计日志（无 PYTEST 噪音）。"""
    base = datetime(2026, 11, 10, 8, 30, 0)
    specs = [
        ("admin", "auth.login", "auth", None, "/api/v1/auth/login", None, None),
        ("admin", "user.create", "user", "platform_auditor", "/api/v1/users", None, "平台安全审计员初始化"),
        ("admin", "user.create", "user", "newcomer_demo", "/api/v1/users", None, "新人入驻演示账号初始化"),
        ("bill_director", "domain.member.grant", "domain_member", "bill_qa_lead", "/api/v1/domains/ask-bill/members", "ask-bill", "授予 DOMAIN_QA_LEAD"),
        ("bill_dev_lead", "project.invite.create", "project_invite", "BILLQA2026", "/api/v1/projects/ask-bill-qa/invites", "ask-bill", "签发项目邀请码"),
        ("newcomer_demo", "join_request.create", "project_join_request", "ask-bill-qa", "/api/v1/onboarding/join-requests", "ask-bill", "提交项目加入申请"),
        ("newcomer_demo", "domain_registration.create", "domain_registration_request", "ask-ops", "/api/v1/onboarding/domain-registrations", None, "申请注册问维域"),
        ("qa_owner", "environment.probe", "environment", "BILL-QA-AGENT", "/api/v1/environments/probe", "ask-bill", "环境探活 OK"),
        ("qa_reviewer", "capability.certify", "capability", "cause_attribution", "/api/v1/capabilities", "ask-cause", "取数能力认证通过"),
        ("qa_reviewer", "case.promotion.approve", "case_promotion", "DEMO-SINGLE-001", "/api/v1/case-flow/promotions", "ask-bill", "DEV→QA 晋级审批通过"),
        ("bill_qa_lead", "case.promotion.changes_requested", "case_promotion", "DEMO-STATIC-001", "/api/v1/case-flow/promotions", "ask-bill", "要求补充取证后重提"),
        ("qa_owner", "token.create", "sys_api_token", "ask-bill-qa", "/api/v1/auth/tokens", "ask-bill", "签发项目级 PAT"),
        ("admin", "token.revoke", "sys_api_token", "ae_pat_revoked", "/api/v1/auth/tokens", None, "吊销令牌"),
        ("bill_qa_lead", "notification.channel.update", "notification_channel", "bill-qa-webhook", "/api/v1/notifications/channels", "ask-bill", "停用失败 Webhook"),
        ("admin", "maintenance.cleanup.trigger", "maintenance_run", "ask-bill-qa", "/api/v1/maintenance/runs", "ask-bill", "触发数据保留清理"),
        ("admin", "prompt.publish", "prompt_template", "BILL_JUDGE_DOMAIN", "/api/v1/prompts", "ask-bill", "发布域级裁判 Prompt"),
        ("plan_owner", "asset.caliber.create", "caliber", "plan_cost_efficiency", "/api/v1/calibers", "ask-plan", "新增套餐性价比口径"),
        ("cause_viewer", "audit.export", "sys_audit_log", None, "/api/v1/audit/export", None, "导出平台审计日志"),
    ]
    for index, (actor, action, resource, resource_id, path, domain_code, detail) in enumerate(specs):
        created = base + timedelta(hours=index * 6)
        exists = (
            await db.execute(
                select(SysAuditLog.id).where(
                    SysAuditLog.actor_username == actor,
                    SysAuditLog.action == action,
                    SysAuditLog.resource == resource,
                    SysAuditLog.created_at == created,
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            continue
        user = users.get(actor)
        project_code = None
        if domain_code == "ask-bill":
            project_code = "ask-bill-qa"
        elif domain_code == "ask-cause":
            project_code = "ask-cause-qa"
        elif domain_code == "ask-plan":
            project_code = "ask-plan-qa"
        project = projects.get(project_code) if project_code else None
        db.add(
            SysAuditLog(
                project_id=project.id if project else None,
                domain_id=domains[domain_code].id if domain_code else None,
                request_id=f"demo-audit-{index + 1:03d}",
                actor_id=user.id if user else None,
                actor_username=actor,
                action=action,
                resource=resource,
                resource_id=str(refs.get(resource) or resource_id)
                if refs.get(resource)
                else resource_id,
                method="POST",
                path=path,
                ip="10.20.30.40",
                user_agent="agent-eval-demo",
                status_code=200,
                success=True,
                detail={"summary": detail} if detail else None,
                created_at=created,
            )
        )
    await db.flush()


async def purge_governance(db: AsyncSession) -> None:
    """清空全部演示账号 / 入驻 / PAT / 通知 / 运维 / 审计数据。"""
    for model in (
        NotificationDelivery,
        NotificationEvent,
        NotificationSubscription,
        NotificationChannel,
        NotificationPreference,
        MaintenanceRun,
        SysAuditLog,
        SysApiToken,
        ApprovalRequest,
        ProjectInvite,
    ):
        await db.execute(delete(model))

    admin_code = settings.admin_username.lower()
    demo_user_ids = (
        await db.execute(
            select(SysUser.id).where(func.lower(SysUser.username) != admin_code)
        )
    ).scalars().all()
    if demo_user_ids:
        await db.execute(
            delete(ProjectMember).where(ProjectMember.user_id.in_(demo_user_ids))
        )
        await db.execute(
            delete(DomainMember).where(DomainMember.user_id.in_(demo_user_ids))
        )
        await db.execute(
            delete(sys_user_role).where(sys_user_role.c.user_id.in_(demo_user_ids))
        )
        await db.execute(delete(SysUser).where(SysUser.id.in_(demo_user_ids)))

    custom_roles = (
        await db.execute(
            select(SysRole.id).where(SysRole.code.notin_(BUILTIN_ROLE_CODES))
        )
    ).scalars().all()
    if custom_roles:
        await db.execute(
            delete(sys_role_permission).where(
                sys_role_permission.c.role_id.in_(custom_roles)
            )
        )
        await db.execute(delete(SysRole).where(SysRole.id.in_(custom_roles)))
    await db.flush()
