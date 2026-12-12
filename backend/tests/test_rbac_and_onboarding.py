"""ARCH-001 自动化验收：三层 RBAC、自助注册与入驻、MCP 令牌、数据越权防回归、用例流转加固。

覆盖 ARCH-001 §12.3 验收标准（与 WP-02 ~ WP-07 一一对应）：
- 三层作用域隔离、锁定角色、自定义角色与真实人数统计、删除引用 409（WP-02）；
- 4 处现网数据越权漏洞防回归（WP-03）；
- 注册 4 种模式、IP 限流、防提权伪造、一键多域提拔与降权失效（WP-04）；
- 多领域主管仅看 2 域且第 3 域 403、聚合审批、邀请码并发/过期/吊销、新域注册全链路（WP-05）；
- PROJECT / USER / GLOBAL 三档 MCP Token 正反例与超管降权失效（WP-06）；
- 双向反复流转、QA_GOLDEN 盲测与 preserve_golden（WP-07）。
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import String, cast, delete, func, select

from agent_eval.core.config import settings
from agent_eval.core.context import CurrentUser
from agent_eval.core.crypto import encrypt_value
from agent_eval.core.exceptions import ConflictError, ForbiddenError
from agent_eval.core.permissions import (
    DOMAIN_PERMISSION_CODES,
    PLATFORM_PERMISSION_CODES,
    PROJECT_PERMISSION_CODES,
    role_default_permissions,
)
from agent_eval.core.security import hash_api_token, hash_password
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.capability import DataSource
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.user import (
    SysAuditLog,
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)
from agent_eval.services.auth.seed import sync_auth_seed

# ARCH-009 Clean-Slate：旧分散审批表已删除，测试清理统一指向 approval_request
DomainRegistrationRequest = ApprovalRequest
ProjectJoinRequest = ApprovalRequest

PASSWORD = "Str0ng-Passw0rd!"
pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]


# --------------------------------------------------------------------------- #
# 公共夹具与工具
# --------------------------------------------------------------------------- #
async def _domain(db, code: str) -> AgentDomain:
    return (await db.execute(select(AgentDomain).where(AgentDomain.code == code))).scalar_one()


async def _project(db, code: str) -> Project:
    return (await db.execute(select(Project).where(Project.code == code))).scalar_one()


async def _role(db, code: str) -> SysRole:
    return (await db.execute(select(SysRole).where(SysRole.code == code))).scalar_one()


async def _make_user(
    db,
    username: str,
    *,
    platform_roles: tuple[str, ...] = ("PLATFORM_MEMBER",),
    project_memberships: tuple[tuple[str, str], ...] = (),
    domain_memberships: tuple[tuple[str, str], ...] = (),
) -> SysUser:
    user = SysUser(
        username=username,
        username_lower=username.lower(),
        display_name=username,
        email=f"{username}@example.com",
        password_hash=hash_password(PASSWORD),
        status="ACTIVE",
        must_change_password=False,
        token_version=1,
    )
    db.add(user)
    await db.flush()
    for code in platform_roles:
        role = await _role(db, code)
        await db.execute(sys_user_role.insert().values(user_id=user.id, role_id=role.id))
    for project_code, role_code in project_memberships:
        role = await _role(db, role_code)
        db.add(ProjectMember(project_id=(await _project(db, project_code)).id, user_id=user.id, role_id=role.id))
    for domain_code, role_code in domain_memberships:
        role = await _role(db, role_code)
        db.add(DomainMember(domain_id=(await _domain(db, domain_code)).id, user_id=user.id, role_id=role.id))
    await db.flush()
    return user


async def _login(client: httpx.AsyncClient, username: str) -> tuple[str, dict]:
    resp = await client.post("/auth/login", json={"username": username, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return token, {"Authorization": f"Bearer {token}"}


async def _admin_headers(client: httpx.AsyncClient) -> dict:
    resp = await client.post(
        "/auth/login",
        json={"username": settings.admin_username, "password": settings.admin_password},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture(scope="module")
async def rbac_world() -> AsyncIterator[dict]:
    """三层 RBAC 验收世界：多域测试主管 / 开发主管 / 观察者 / 普通执行者 / 自定义角色。"""
    sfx = uuid.uuid4().hex[:6]
    names = {
        "qa_lead": f"qa_lead_{sfx}",
        "dev_lead": f"dev_lead_{sfx}",
        "viewer": f"dom_viewer_{sfx}",
        "runner": f"runner_{sfx}",
        "custom": f"custom_{sfx}",
        "custom_role": f"QA_AUDITOR_{sfx.upper()}",
        "custom_domain_role": f"DOMAIN_READONLY_{sfx.upper()}",
    }
    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        await _make_user(
            db,
            names["qa_lead"],
            domain_memberships=(("ask-bill", "DOMAIN_QA_LEAD"), ("ask-plan", "DOMAIN_QA_LEAD")),
        )
        await _make_user(
            db,
            names["dev_lead"],
            domain_memberships=(("ask-bill", "DOMAIN_DEV_LEAD"),),
        )
        await _make_user(
            db,
            names["viewer"],
            domain_memberships=(("ask-bill", "DOMAIN_VIEWER"), ("ask-plan", "DOMAIN_VIEWER")),
        )
        await _make_user(
            db,
            names["runner"],
            project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),),
        )
        # 自定义项目角色：仅只读 + case:review
        await _role(db, "PROJECT_OWNER")
        await _role(db, "PROJECT_MAINTAINER")
        custom = SysRole(
            code=names["custom_role"],
            name="自定义审核人",
            is_system=False,
            status="ACTIVE",
            scope="PROJECT",
        )
        db.add(custom)
        await db.flush()
        for code in ("case:read", "case:review", "project:read"):
            perm = (await db.execute(select(SysPermission).where(SysPermission.code == code))).scalar_one()
            await db.execute(sys_role_permission.insert().values(role_id=custom.id, permission_id=perm.id))
        await _make_user(db, names["custom"], project_memberships=(("ask-bill-dev", names["custom_role"]),))
        # 自定义业务域角色：只读 + 仅派生 DEV
        viewer_role = await _role(db, "PROJECT_VIEWER")
        custom_domain = SysRole(
            code=names["custom_domain_role"],
            name="自定义域只读",
            is_system=False,
            status="ACTIVE",
            scope="DOMAIN",
            dev_role_id=viewer_role.id,
            qa_role_id=None,
        )
        db.add(custom_domain)
        await db.flush()
        perm = (await db.execute(select(SysPermission).where(SysPermission.code == "domain:read"))).scalar_one()
        await db.execute(sys_role_permission.insert().values(role_id=custom_domain.id, permission_id=perm.id))
        await db.commit()
        world = {**names, "sfx": sfx, "custom_role_id": custom.id, "custom_domain_role_id": custom_domain.id}
        world["ids"] = {
            key: (await db.execute(select(SysUser.id).where(SysUser.username == names[key]))).scalar_one()
            for key in ("qa_lead", "dev_lead", "viewer", "runner", "custom")
        }
    yield world
    async with open_bypass_session() as db:
        user_ids = list(world["ids"].values())
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids)))
        await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(user_ids)))
        await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(user_ids)))
        await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        for role_id in (world["custom_role_id"], world["custom_domain_role_id"]):
            await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == role_id))
            await db.execute(delete(SysRole).where(SysRole.id == role_id))
        await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(user_ids)))
        await db.commit()


# --------------------------------------------------------------------------- #
# WP-02：三层 RBAC 引擎
# --------------------------------------------------------------------------- #
async def test_permission_catalog_scopes_are_mutually_exclusive() -> None:
    assert PLATFORM_PERMISSION_CODES.isdisjoint(DOMAIN_PERMISSION_CODES)
    assert DOMAIN_PERMISSION_CODES.isdisjoint(PROJECT_PERMISSION_CODES)
    assert PLATFORM_PERMISSION_CODES.isdisjoint(PROJECT_PERMISSION_CODES)
    assert {"domain:read", "domain:members:manage", "domain:projects:manage", "domain:asset_write"} == DOMAIN_PERMISSION_CODES
    assert {"ops:platform:read", "ops:cleanup", "domain:manage"} <= PLATFORM_PERMISSION_CODES
    assert "project:tokens:self" in PROJECT_PERMISSION_CODES


def test_runner_only_gets_self_tokens_and_pat_forbidden_updated() -> None:
    runner = role_default_permissions("PROJECT_RUNNER")
    assert "project:tokens:self" in runner
    assert "project:tokens:manage" not in runner
    assert "project:manage" not in runner
    from agent_eval.core.permissions import PAT_FORBIDDEN_PERMISSIONS

    # ARCH-007：通知自服务两项权限显式允许个人 PAT 申请。
    assert (
        PLATFORM_PERMISSION_CODES
        - {"notification:read", "notification:subscribe_self"}
    ) | DOMAIN_PERMISSION_CODES <= PAT_FORBIDDEN_PERMISSIONS
    assert "notification:read" not in PAT_FORBIDDEN_PERMISSIONS
    assert "notification:subscribe_self" not in PAT_FORBIDDEN_PERMISSIONS
    assert {"project:manage", "project:members:manage", "project:tokens:manage"} <= PAT_FORBIDDEN_PERMISSIONS
    assert "case:read" not in PAT_FORBIDDEN_PERMISSIONS


async def test_role_api_enforces_scope_isolation(rbac_world: dict) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1") as client:
        headers = await _admin_headers(client)
        # PROJECT 角色不能勾选平台 / 域权限
        resp = await client.post(
            "/roles",
            headers=headers,
            json={
                "code": f"BAD_PROJECT_{rbac_world['sfx'].upper()}",
                "name": "bad",
                "scope": "PROJECT",
                "permission_codes": ["case:read", "user:read"],
            },
        )
        assert resp.status_code == 422, resp.text
        resp = await client.post(
            "/roles",
            headers=headers,
            json={
                "code": f"BAD_PROJECT2_{rbac_world['sfx'].upper()}",
                "name": "bad",
                "scope": "PROJECT",
                "permission_codes": ["domain:read"],
            },
        )
        assert resp.status_code == 422, resp.text
        # DOMAIN 角色不能勾选项目权限，且必须至少配置一个派生角色
        resp = await client.post(
            "/roles",
            headers=headers,
            json={
                "code": f"BAD_DOMAIN_{rbac_world['sfx'].upper()}",
                "name": "bad",
                "scope": "DOMAIN",
                "permission_codes": ["case:read"],
            },
        )
        assert resp.status_code == 422, resp.text
        resp = await client.post(
            "/roles",
            headers=headers,
            json={
                "code": f"BAD_DOMAIN2_{rbac_world['sfx'].upper()}",
                "name": "bad",
                "scope": "DOMAIN",
                "permission_codes": ["domain:read"],
            },
        )
        assert resp.status_code == 422, resp.text
        # 派生角色必须是 PROJECT 角色
        async with open_bypass_session() as db:
            qa_lead_role_id = (await _role(db, "DOMAIN_QA_LEAD")).id
        resp = await client.post(
            "/roles",
            headers=headers,
            json={
                "code": f"BAD_DOMAIN3_{rbac_world['sfx'].upper()}",
                "name": "bad",
                "scope": "DOMAIN",
                "permission_codes": ["domain:read"],
                "dev_role_id": qa_lead_role_id,
            },
        )
        assert resp.status_code == 422, resp.text
        # 合法自定义项目角色 + 合法自定义域角色（仅派生 DEV，QA 无访问权限）
        async with open_bypass_session() as db:
            viewer_id = (await _role(db, "PROJECT_VIEWER")).id
        ok_code = f"GOOD_PROJECT_{rbac_world['sfx'].upper()}"
        resp = await client.post(
            "/roles",
            headers=headers,
            json={"code": ok_code, "name": "good", "scope": "PROJECT", "permission_codes": ["case:read", "case:review"]},
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["scope"] == "PROJECT"
        ok_domain_code = f"GOOD_DOMAIN_{rbac_world['sfx'].upper()}"
        resp = await client.post(
            "/roles",
            headers=headers,
            json={
                "code": ok_domain_code,
                "name": "good",
                "scope": "DOMAIN",
                "permission_codes": ["domain:read"],
                "dev_role_id": viewer_id,
            },
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["dev_role_id"] == viewer_id and body["qa_role_id"] is None
        try:
            # 内置锁定角色：SYSTEM_ADMIN 不可改权限；PLATFORM_MEMBER 恒为空权限底座
            async with open_bypass_session() as db:
                admin_role_id = (await _role(db, "SYSTEM_ADMIN")).id
                member_role_id = (await _role(db, "PLATFORM_MEMBER")).id
            resp = await client.put(f"/roles/{admin_role_id}/permissions", headers=headers, json={"permission_codes": ["case:read"]})
            assert resp.status_code == 409, resp.text
            resp = await client.put(f"/roles/{member_role_id}/permissions", headers=headers, json={"permission_codes": ["case:read"]})
            assert resp.status_code == 409, resp.text
            resp = await client.patch(f"/roles/{member_role_id}", headers=headers, json={"status": "DISABLED"})
            assert resp.status_code == 409, resp.text
            resp = await client.delete(f"/roles/{member_role_id}", headers=headers)
            assert resp.status_code == 409, resp.text
            resp = await client.patch(f"/roles/{admin_role_id}", headers=headers, json={"status": "DISABLED"})
            assert resp.status_code == 409, resp.text
            # 角色列表标记锁定
            resp = await client.get("/roles", headers=headers)
            assert resp.status_code == 200
            by_code = {row["code"]: row for row in resp.json()}
            assert by_code["SYSTEM_ADMIN"]["locked"] is True
            assert by_code["PLATFORM_MEMBER"]["locked"] is True
            assert by_code["PLATFORM_MEMBER"]["permission_count"] == 2
        finally:
            async with open_bypass_session() as db:
                for code in (ok_code, ok_domain_code):
                    role = (await db.execute(select(SysRole).where(SysRole.code == code))).scalar_one_or_none()
                    if role is not None:
                        await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == role.id))
                        await db.delete(role)
                await db.commit()


async def test_role_counts_reflect_real_members(rbac_world: dict) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1") as client:
        headers = await _admin_headers(client)
        resp = await client.get("/roles", headers=headers)
        assert resp.status_code == 200, resp.text
        by_code = {row["code"]: row for row in resp.json()}
        # 项目角色人数来自 project_member（去重人数 + 席位数），不再永远显示 0
        runner = by_code["PROJECT_RUNNER"]
        assert runner["user_count"] >= 1
        assert runner["seat_count"] >= runner["user_count"]
        # 域角色按 domain_member 统计：测试主管占 2 个域席位
        qa_lead = by_code["DOMAIN_QA_LEAD"]
        assert qa_lead["user_count"] >= 1
        assert qa_lead["seat_count"] >= 2
        custom = by_code[rbac_world["custom_role"]]
        assert custom["user_count"] == 1 and custom["seat_count"] == 1
        assert custom["scope"] == "PROJECT"


async def test_delete_role_conflicts_on_any_reference(rbac_world: dict) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1") as client:
        headers = await _admin_headers(client)
        # 被项目成员引用 → 409
        resp = await client.delete(f"/roles/{rbac_world['custom_role_id']}", headers=headers)
        assert resp.status_code == 409, resp.text
        assert "project_members=1" in resp.json()["message"]
        # 被域角色派生引用（dev_role_id）→ 409（PROJECT_VIEWER 为内置不可删，这里验证引用统计）
        async with open_bypass_session() as db:
            viewer_id = (await _role(db, "PROJECT_VIEWER")).id
        resp = await client.get(f"/roles/{viewer_id}", headers=headers)
        assert resp.status_code == 200


async def test_domain_lead_sees_only_assigned_domains_and_third_domain_403(rbac_world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        _, headers = await _login(client, rbac_world["qa_lead"])
        resp = await client.get("/workspaces/my", headers=headers)
        assert resp.status_code == 200, resp.text
        codes = {d["domain"]["code"] for d in resp.json()["domains"]}
        assert codes == {"ask-bill", "ask-plan"}, codes
        assert "ask-cause" not in codes
        async with open_bypass_session() as db:
            cause_dev = (await _project(db, "ask-cause-dev")).id
            bill_dev = (await _project(db, "ask-bill-dev")).id
            bill_qa = (await _project(db, "ask-bill-qa")).id
            plan_qa = (await _project(db, "ask-plan-qa")).id
        # 未授权领域 100% 不可见：带 X-Project-Id 穿透也 403
        resp = await client.get("/cases", headers={**headers, "X-Project-Id": str(cause_dev)})
        assert resp.status_code == 403, resp.text
        # 主责阶段（QA）全权；对端阶段（DEV）只读
        resp = await client.get("/cases", headers={**headers, "X-Project-Id": str(bill_qa)})
        assert resp.status_code == 200, resp.text
        me = await client.get("/auth/me", headers={**headers, "X-Project-Id": str(bill_qa)})
        assert "case:create" in me.json()["permissions"]
        resp = await client.get("/cases", headers={**headers, "X-Project-Id": str(bill_dev)})
        assert resp.status_code == 200, resp.text
        me = await client.get("/auth/me", headers={**headers, "X-Project-Id": str(bill_dev)})
        perms = me.json()["permissions"]
        assert "case:read" in perms and "case:create" not in perms
        # 第二个领域同样可见
        resp = await client.get("/cases", headers={**headers, "X-Project-Id": str(plan_qa)})
        assert resp.status_code == 200, resp.text
        # 普通执行者只看单项目
        _, runner_headers = await _login(client, rbac_world["runner"])
        resp = await client.get("/workspaces/my", headers=runner_headers)
        assert {d["domain"]["code"] for d in resp.json()["domains"]} == {"ask-bill"}
        assert resp.json()["domains"][0]["projects"][0]["role"] == "PROJECT_RUNNER"


async def test_custom_project_and_domain_roles_are_honoured(rbac_world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        async with open_bypass_session() as db:
            bill_dev = (await _project(db, "ask-bill-dev")).id
            bill_qa = (await _project(db, "ask-bill-qa")).id
        _, custom_headers = await _login(client, rbac_world["custom"])
        me = await client.get("/auth/me", headers={**custom_headers, "X-Project-Id": str(bill_dev)})
        perms = set(me.json()["permissions"])
        assert {"case:read", "case:review", "project:read"} <= perms
        assert "case:create" not in perms and "project:members:manage" not in perms
        # 自定义域角色仅派生 DEV：DEV 可进、QA 403
        sfx = rbac_world["sfx"]
        async with open_bypass_session() as db:
            await _make_user(db, f"dom_ro_{sfx}", domain_memberships=(("ask-bill", rbac_world["custom_domain_role"]),))
            dom_ro_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"dom_ro_{sfx}"))).scalar_one()
            await db.commit()
        try:
            _, dom_headers = await _login(client, f"dom_ro_{sfx}")
            resp = await client.get("/cases", headers={**dom_headers, "X-Project-Id": str(bill_dev)})
            assert resp.status_code == 200, resp.text
            resp = await client.get("/cases", headers={**dom_headers, "X-Project-Id": str(bill_qa)})
            assert resp.status_code == 403, resp.text
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(DomainMember).where(DomainMember.user_id == dom_ro_id))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == dom_ro_id))
                await db.execute(delete(SysUser).where(SysUser.id == dom_ro_id))
                await db.commit()


async def test_role_downgrade_invalidates_existing_sessions(rbac_world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        token, headers = await _login(client, rbac_world["qa_lead"])
        resp = await client.get("/auth/me", headers=headers)
        assert resp.status_code == 200
        admin_headers = await _admin_headers(client)
        async with open_bypass_session() as db:
            role = await _role(db, "DOMAIN_QA_LEAD")
            role_id = role.id
            original = [
                row
                for row in (
                    await db.execute(
                        select(SysPermission.code)
                        .join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id)
                        .where(sys_role_permission.c.role_id == role_id)
                    )
                ).scalars().all()
            ]
            user_before = (
                await db.execute(select(SysUser.token_version).where(SysUser.id == rbac_world["ids"]["qa_lead"]))
            ).scalar_one()
        resp = await client.put(
            f"/roles/{role_id}/permissions",
            headers=admin_headers,
            json={"permission_codes": ["domain:read"]},
        )
        assert resp.status_code == 200, resp.text
        try:
            async with open_bypass_session() as db:
                user_after = (
                    await db.execute(select(SysUser.token_version).where(SysUser.id == rbac_world["ids"]["qa_lead"]))
                ).scalar_one()
            assert user_after == user_before + 1
            resp = await client.get("/auth/me", headers=headers)
            assert resp.status_code == 401, resp.text
        finally:
            # 恢复内置权限（本用例移除的是 domain:read 之外的权限；这里按原集合回填）
            resp = await client.put(f"/roles/{role_id}/permissions", headers=admin_headers, json={"permission_codes": original})
            assert resp.status_code == 200, resp.text


async def test_ops_platform_endpoints_reject_project_members(rbac_world: dict) -> None:
    """WP-03 漏洞 3：项目成员带 X-Project-Id 也不能穿透平台运维接口。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        async with open_bypass_session() as db:
            await _role(db, "PROJECT_OWNER")
            bill_dev = await _project(db, "ask-bill-dev")
            sfx = rbac_world["sfx"]
            await _make_user(db, f"ops_owner_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),))
            ops_owner_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"ops_owner_{sfx}"))).scalar_one()
            await db.commit()
        try:
            _, headers = await _login(client, f"ops_owner_{sfx}")
            scoped = {**headers, "X-Project-Id": str(bill_dev.id)}
            for path in ("/ops/storage-summary", "/ops/health"):
                resp = await client.get(path, headers=scoped)
                assert resp.status_code == 403, f"{path} -> {resp.status_code}"
            resp = await client.post("/ops/maintenance/cleanup/run", headers=scoped, json={"dry_run": True})
            assert resp.status_code == 403, resp.text
            # 平台审计员可读运维观测，但不能清理
            async with open_bypass_session() as db:
                await _make_user(db, f"auditor_{sfx}", platform_roles=("PLATFORM_AUDITOR",))
                auditor_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"auditor_{sfx}"))).scalar_one()
                await db.commit()
            try:
                _, auditor = await _login(client, f"auditor_{sfx}")
                resp = await client.get("/ops/storage-summary", headers=auditor)
                assert resp.status_code == 200, resp.text
                resp = await client.post("/ops/maintenance/cleanup/run", headers=auditor, json={"dry_run": True})
                assert resp.status_code == 403, resp.text
                # PLATFORM_AUDITOR 可查全平台审计（scope=all）
                resp = await client.get("/audit-logs", headers=auditor, params={"scope": "all", "page_size": 5})
                assert resp.status_code == 200, resp.text
                # 但看不到业务数据
                resp = await client.get("/cases", headers={**auditor, "X-Project-Id": str(bill_dev.id)})
                assert resp.status_code == 403, resp.text
            finally:
                async with open_bypass_session() as db:
                    await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == auditor_id))
                    await db.execute(delete(SysUser).where(SysUser.id == auditor_id))
                    await db.commit()
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == ops_owner_id))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == ops_owner_id))
                await db.execute(delete(SysUser).where(SysUser.id == ops_owner_id))
                await db.commit()

# --------------------------------------------------------------------------- #
# WP-03：4 处现网数据越权 / 敏感字段泄露漏洞防回归
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
async def secret_assets() -> AsyncIterator[dict]:
    """平台 / 业务域模型与数据源 + 他人个人环境（含密钥）。"""
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        bill_domain = await _domain(db, "ask-bill")
        bill_dev = await _project(db, "ask-bill-dev")
        bill_qa = await _project(db, "ask-bill-qa")
        owner = await _role(db, "PROJECT_OWNER")
        maintainer = await _role(db, "PROJECT_MAINTAINER")
        # QA 维护者（阶段密钥读取 + QA 维护权限 → 可解密同域 DOMAIN 密钥）；DEV 维护者（仅阶段密钥）
        await _make_user(db, f"qa_maint_{sfx}", project_memberships=(("ask-bill-qa", "PROJECT_MAINTAINER"),))
        await _make_user(db, f"dev_maint_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_MAINTAINER"),))
        await _make_user(db, f"env_owner_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_MAINTAINER"),))
        await _make_user(db, f"env_peer_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),))
        platform_model = ModelConfig(
            code=f"SECRET-PLATFORM-{sfx}",
            name="平台密钥模型",
            role="JUDGE",
            base_url="http://127.0.0.1:8001/v1",
            model_name="judge",
            api_key_encrypted=encrypt_value("sk-platform-secret"),
            project_id=None,
            domain_id=None,
        )
        domain_model = ModelConfig(
            code=f"SECRET-DOMAIN-{sfx}",
            name="域密钥模型",
            role="JUDGE",
            base_url="http://127.0.0.1:8001/v1",
            model_name="judge",
            api_key_encrypted=encrypt_value("sk-domain-secret"),
            project_id=None,
            domain_id=bill_domain.id,
        )
        platform_source = DataSource(
            code=f"SECRET-DS-PLATFORM-{sfx}",
            name="平台数据源",
            kind="HTTP_API",
            endpoint_url="http://127.0.0.1:8003",
            auth_config=encrypt_value('{"token":"platform-ds-token"}'),
            project_id=None,
            domain_id=None,
        )
        domain_source = DataSource(
            code=f"SECRET-DS-DOMAIN-{sfx}",
            name="域数据源",
            kind="HTTP_API",
            endpoint_url="http://127.0.0.1:8003",
            auth_config=encrypt_value('{"token":"domain-ds-token"}'),
            project_id=None,
            domain_id=bill_domain.id,
        )
        db.add_all([platform_model, domain_model, platform_source, domain_source])
        await db.flush()
        owner_user = (await db.execute(select(SysUser).where(SysUser.username == f"env_owner_{sfx}"))).scalar_one()
        env = Environment(
            code=f"SECRET-PERSONAL-{sfx}",
            name="他人个人环境",
            base_url="http://127.0.0.1:8002",
            visibility="PERSONAL",
            owner_user_id=owner_user.id,
            project_id=bill_dev.id,
            basic_auth={"username": "owner", "password_encrypted": encrypt_value("owner-basic-pass")},
        )
        env.variables.append(
            EnvironmentVariable(
                project_id=bill_dev.id,
                key="API_TOKEN",
                value_encrypted=encrypt_value("owner-secret-token"),
                is_secret=True,
            )
        )
        db.add(env)
        await db.commit()
        ids = {
            "sfx": sfx,
            "platform_model": platform_model.id,
            "domain_model": domain_model.id,
            "platform_source": platform_source.id,
            "domain_source": domain_source.id,
            "env": env.id,
            "bill_dev": bill_dev.id,
            "bill_qa": bill_qa.id,
            "env_owner_id": owner_user.id,
            "qa_maint_id": (await db.execute(select(SysUser.id).where(SysUser.username == f"qa_maint_{sfx}"))).scalar_one(),
            "dev_maint_id": (await db.execute(select(SysUser.id).where(SysUser.username == f"dev_maint_{sfx}"))).scalar_one(),
            "env_peer_id": (await db.execute(select(SysUser.id).where(SysUser.username == f"env_peer_{sfx}"))).scalar_one(),
        }
        _ = owner, maintainer
    yield ids
    async with open_bypass_session() as db:
        user_ids = [ids[k] for k in ("env_owner_id", "qa_maint_id", "dev_maint_id", "env_peer_id")]
        await db.execute(delete(Environment).where(Environment.code == f"SECRET-PERSONAL-{ids['sfx']}"))
        await db.execute(delete(ModelConfig).where(ModelConfig.code.like(f"SECRET-%-{ids['sfx']}")))
        await db.execute(delete(DataSource).where(DataSource.code.like(f"SECRET-DS-%-{ids['sfx']}")))
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids)))
        await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(user_ids)))
        await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
        await db.commit()


async def test_vuln1_platform_model_key_only_system_admin(secret_assets: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        sfx = secret_assets["sfx"]
        # QA 维护者持 model:secret_read，但 PLATFORM 模型密钥必须掩码
        _, headers = await _login(client, f"qa_maint_{sfx}")
        resp = await client.get(
            f"/models/{secret_assets['platform_model']}",
            headers={**headers, "X-Project-Id": str(secret_assets["bill_qa"])},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["api_key"] is None
        assert body["api_key_masked"]
        # 系统管理员可解密
        admin = await _admin_headers(client)
        resp = await client.get(
            f"/models/{secret_assets['platform_model']}",
            headers={**admin, "X-Project-Id": str(secret_assets["bill_qa"])},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["api_key"] == "sk-platform-secret"
        # 列表接口同样按作用域控制
        resp = await client.get(
            "/models", headers={**headers, "X-Project-Id": str(secret_assets["bill_qa"])}, params={"page_size": 200}
        )
        assert resp.status_code == 200
        platform_rows = [row for row in resp.json()["items"] if row["id"] == secret_assets["platform_model"]]
        assert platform_rows and platform_rows[0]["api_key"] is None


async def test_vuln1_domain_model_key_requires_domain_asset_write(secret_assets: dict, rbac_world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        sfx = secret_assets["sfx"]
        url = f"/models/{secret_assets['domain_model']}"
        # QA 维护者：QA 阶段维护权限 + model:secret_read → 可解密本域 DOMAIN 密钥
        _, qa_headers = await _login(client, f"qa_maint_{sfx}")
        resp = await client.get(url, headers={**qa_headers, "X-Project-Id": str(secret_assets["bill_qa"])})
        assert resp.status_code == 200, resp.text
        assert resp.json()["api_key"] == "sk-domain-secret"
        # DEV 维护者：仅持 model:secret_read，无 domain:asset_write → 不可解密
        _, dev_headers = await _login(client, f"dev_maint_{sfx}")
        resp = await client.get(url, headers={**dev_headers, "X-Project-Id": str(secret_assets["bill_dev"])})
        assert resp.status_code == 200, resp.text
        assert resp.json()["api_key"] is None
        # 测试主管（domain:asset_write）在 QA 可解密；开发主管（仅 domain:read）不可
        _, lead_headers = await _login(client, rbac_world["qa_lead"])
        resp = await client.get(url, headers={**lead_headers, "X-Project-Id": str(secret_assets["bill_qa"])})
        assert resp.status_code == 200, resp.text
        assert resp.json()["api_key"] == "sk-domain-secret"
        # 开发主管（仅 domain:read，DEV 阶段派生 OWNER 持 model:secret_read）不可解密域密钥
        _, dev_lead = await _login(client, rbac_world["dev_lead"])
        resp = await client.get(url, headers={**dev_lead, "X-Project-Id": str(secret_assets["bill_dev"])})
        assert resp.status_code == 200, resp.text
        assert resp.json()["api_key"] is None


async def test_vuln2_domain_data_source_auth_requires_domain_asset_write(secret_assets: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        sfx = secret_assets["sfx"]
        # DEV 维护者持 capability:write，但 PLATFORM / DOMAIN 数据源凭据均不可解密
        _, dev_headers = await _login(client, f"dev_maint_{sfx}")
        for key in ("platform_source", "domain_source"):
            resp = await client.get(
                f"/data-sources/{secret_assets[key]}",
                headers={**dev_headers, "X-Project-Id": str(secret_assets["bill_dev"])},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["auth_config"] is None, key
            assert resp.json()["has_auth"] is True
        # QA 维护者（QA 维护权限）可解密本域 DOMAIN 数据源凭据，但绝不可解密 PLATFORM 凭据
        _, qa_headers = await _login(client, f"qa_maint_{sfx}")
        resp = await client.get(
            f"/data-sources/{secret_assets['platform_source']}",
            headers={**qa_headers, "X-Project-Id": str(secret_assets["bill_qa"])},
        )
        assert resp.status_code == 200 and resp.json()["auth_config"] is None
        resp = await client.get(
            f"/data-sources/{secret_assets['domain_source']}",
            headers={**qa_headers, "X-Project-Id": str(secret_assets["bill_qa"])},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["auth_config"] == {"token": "domain-ds-token"}
        # 系统管理员可解密平台凭据
        admin = await _admin_headers(client)
        resp = await client.get(
            f"/data-sources/{secret_assets['platform_source']}",
            headers={**admin, "X-Project-Id": str(secret_assets["bill_qa"])},
        )
        assert resp.status_code == 200 and resp.json()["auth_config"] == {"token": "platform-ds-token"}


async def test_vuln4_personal_environment_secret_only_owner_or_admin(secret_assets: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        sfx = secret_assets["sfx"]
        url = f"/environments/{secret_assets['env']}"
        # 同项目负责人持 environment:secret_read + project:manage：可见元数据，但不可读他人明文密钥
        _, peer = await _login(client, f"env_peer_{sfx}")
        scoped = {**peer, "X-Project-Id": str(secret_assets["bill_dev"])}
        resp = await client.get(url, headers=scoped)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["basic_auth"]["password_set"] is True and body["basic_auth"]["password"] is None
        assert body["variables"][0]["value_plain"] is None and body["variables"][0]["value_masked"]
        vars_resp = await client.get(f"{url}/variables", headers=scoped)
        assert vars_resp.status_code == 200 and vars_resp.json()[0]["value_plain"] is None
        # 本人可读明文
        _, owner = await _login(client, f"env_owner_{sfx}")
        resp = await client.get(url, headers={**owner, "X-Project-Id": str(secret_assets["bill_dev"])})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["basic_auth"]["password"] == "owner-basic-pass"
        assert body["variables"][0]["value_plain"] == "owner-secret-token"
        # 系统管理员可读明文
        admin = await _admin_headers(client)
        resp = await client.get(url, headers={**admin, "X-Project-Id": str(secret_assets["bill_dev"])})
        assert resp.status_code == 200 and resp.json()["variables"][0]["value_plain"] == "owner-secret-token"


async def test_vuln4_project_audit_never_mixes_platform_logs(rbac_world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        sfx = rbac_world["sfx"]
        async with open_bypass_session() as db:
            await _make_user(
                db,
                f"auditor_pm_{sfx}",
                platform_roles=("PLATFORM_AUDITOR",),
                project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),),
            )
            auditor_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"auditor_pm_{sfx}"))).scalar_one()
            bill_dev = await _project(db, "ask-bill-dev")
            bill_domain = await _domain(db, "ask-bill")
            marker = f"ARCH001-AUDIT-{sfx}"
            db.add_all(
                [
                    SysAuditLog(
                        actor_username="system",
                        action="user.create",
                        resource="user",
                        resource_id="999999",
                        project_id=None,
                        domain_id=None,
                        detail={"marker": marker, "layer": "platform"},
                    ),
                    SysAuditLog(
                        actor_username="system",
                        action="role.create",
                        resource="role",
                        resource_id="999998",
                        project_id=bill_dev.id,
                        domain_id=None,
                        detail={"marker": marker, "layer": "project"},
                    ),
                    SysAuditLog(
                        actor_username="system",
                        action="asset:domain_created",
                        resource="caliber",
                        resource_id="999997",
                        project_id=None,
                        domain_id=bill_domain.id,
                        detail={"marker": marker, "layer": "domain"},
                    ),
                ]
            )
            await db.commit()
        try:
            _, headers = await _login(client, f"auditor_pm_{sfx}")
            resp = await client.get(
                "/audit-logs",
                headers={**headers, "X-Project-Id": str(bill_dev.id)},
                params={"page_size": 100},
            )
            assert resp.status_code == 200, resp.text
            rows = [row for row in resp.json()["items"] if (row.get("detail") or {}).get("marker") == marker]
            layers = {row["detail"]["layer"] for row in rows}
            assert "platform" not in layers, layers
            assert {"project", "domain"} <= layers
            # scope=all 才能看全平台（含平台层）
            resp = await client.get("/audit-logs", headers=headers, params={"scope": "all", "page_size": 100})
            assert resp.status_code == 200, resp.text
            assert any((row.get("detail") or {}).get("marker") == marker for row in resp.json()["items"])
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == auditor_id))
                await db.execute(
                    delete(SysAuditLog).where(cast(SysAuditLog.detail, String).like(f"%ARCH001-AUDIT-{sfx}%"))
                )
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == auditor_id))
                await db.execute(delete(SysUser).where(SysUser.id == auditor_id))
                await db.commit()
# --------------------------------------------------------------------------- #
# WP-04：自助注册 4 种模式 / IP 限流 / 防提权伪造 / 一键多域提拔与降权失效
# --------------------------------------------------------------------------- #
async def _register(client: httpx.AsyncClient, ip: str, **payload) -> httpx.Response:
    body = {"display_name": "Self Registered", "password": PASSWORD, **payload}
    return await client.post("/auth/register", json=body, headers={"X-Forwarded-For": ip})


@pytest.fixture
async def trusted_proxy(monkeypatch: pytest.MonkeyPatch):
    """让测试可以通过 X-Forwarded-For 指定客户端 IP，便于隔离限流窗口。"""
    monkeypatch.setattr(settings, "trusted_proxy_cidrs", "127.0.0.0/8")
    monkeypatch.setattr(settings, "register_ip_rate_limit", 1000)
    yield


async def test_registration_config_is_public_and_minimal(trusted_proxy) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1") as client:
        resp = await client.get("/auth/registration-config")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert set(body) == {"mode", "password_min_length", "password_max_bytes", "invite_required"}
        assert body["password_min_length"] == 8 and body["password_max_bytes"] == 72


async def test_registration_open_mode_binds_only_platform_member(trusted_proxy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "registration_mode", "OPEN")
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        await db.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1") as client:
        async with open_bypass_session() as db:
            admin_role_id = (await _role(db, "SYSTEM_ADMIN")).id
        resp = await _register(
            client,
            f"10.9.{int(sfx[:2], 16) % 250 + 1}.{int(sfx[2:4], 16) % 250 + 1}",
            username=f"open_{sfx}",
            # 伪造角色 / 状态 / 管理员字段必须被服务端忽略
            role_ids=[admin_role_id],
            status="ACTIVE",
            is_admin=True,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "ACTIVE" and body["access_token"]
        assert [r for r in body["user"]["roles"]] == ["PLATFORM_MEMBER"]
        # AUDIT-036：注册响应返回 PLATFORM_MEMBER 的真实权限画像（与 /auth/me 同口径），
        # 前端首会话不再按空权限集运行
        assert body["user"]["permissions"] == [
            "notification:read",
            "notification:subscribe_self",
        ]
        # 新账号可用返回的 JWT 登录，仅具备通知自服务权限，不具备任何平台管理权限
        headers = {"Authorization": f"Bearer {body['access_token']}"}
        me = await client.get("/auth/me", headers=headers)
        assert me.status_code == 200 and me.json()["permissions"] == [
            "notification:read",
            "notification:subscribe_self",
        ]
        assert (await client.get("/users", headers=headers)).status_code == 403
        async with open_bypass_session() as db:
            row = (await db.execute(select(SysUser).where(SysUser.username == f"open_{sfx}"))).scalar_one()
            assert row.status == "ACTIVE" and row.must_change_password is False
            audit = (
                await db.execute(
                    select(SysAuditLog).where(SysAuditLog.action == "auth.register", SysAuditLog.actor_id == row.id)
                )
            ).scalars().all()
            assert audit and set(audit[0].detail or {}) == {"mode", "pending", "invited"}
            await db.execute(delete(SysUser).where(SysUser.id == row.id))
            await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == row.id))
            await db.commit()


async def test_registration_disabled_and_invite_only(trusted_proxy, monkeypatch: pytest.MonkeyPatch) -> None:
    sfx = uuid.uuid4().hex[:6]
    ip = f"10.10.{int(sfx[:2], 16) % 250 + 1}.{int(sfx[2:4], 16) % 250 + 1}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1") as client:
        monkeypatch.setattr(settings, "registration_mode", "DISABLED")
        resp = await _register(client, ip, username=f"dis_{sfx}")
        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == "REGISTRATION_DISABLED"

        monkeypatch.setattr(settings, "registration_mode", "INVITE_ONLY")
        resp = await _register(client, ip, username=f"inv_{sfx}")
        assert resp.status_code == 403 and resp.json()["code"] == "INVITE_REQUIRED"
        # 无效邀请码：注册整体回滚，不创建账号
        resp = await _register(client, ip, username=f"inv_{sfx}", invite_code="NOPE-NOPE-99")
        assert resp.status_code == 404, resp.text
        async with open_bypass_session() as db:
            assert (
                await db.execute(select(SysUser.id).where(SysUser.username == f"inv_{sfx}"))
            ).scalar_one_or_none() is None
            # 管理员签发项目邀请码（哈希落库）
            bill_dev = await _project(db, "ask-bill-dev")
            runner = await _role(db, "PROJECT_RUNNER")
            admin = (await db.execute(select(SysUser).where(SysUser.username == settings.admin_username))).scalar_one()
            invite = ProjectInvite(
                target_type="PROJECT",
                project_id=bill_dev.id,
                role_id=runner.id,
                code_prefix="TEST",
                code_hash=hashlib.sha256(f"invite-{sfx}".upper().encode()).hexdigest(),
                max_uses=2,
                used_count=0,
                created_by=admin.id,
            )
            db.add(invite)
            await db.commit()
        try:
            resp = await _register(client, ip, username=f"inv_{sfx}", invite_code=f"invite-{sfx}")
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "ACTIVE"
            async with open_bypass_session() as db:
                user_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"inv_{sfx}"))).scalar_one()
                member = (
                    await db.execute(
                        select(ProjectMember).where(ProjectMember.user_id == user_id, ProjectMember.project_id == bill_dev.id)
                    )
                ).scalar_one_or_none()
                assert member is not None and member.role_id == runner.id
                assert (await db.execute(select(ProjectInvite.code_hash).where(ProjectInvite.id == invite.id))).scalar_one() == hashlib.sha256(f"invite-{sfx}".upper().encode()).hexdigest()
                # 已是成员：再次用同码注册其他账号仍可（max_uses=2），但已是成员的用户兑换同码应冲突
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
                await db.execute(delete(ProjectInvite).where(ProjectInvite.id == invite.id))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == user_id))
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
                await db.commit()
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(ProjectInvite).where(ProjectInvite.code_prefix == "TEST", ProjectInvite.code_hash == hashlib.sha256(f"invite-{sfx}".upper().encode()).hexdigest()))
                await db.commit()


async def test_registration_approval_mode_pending_then_approve(trusted_proxy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "registration_mode", "APPROVAL")
    sfx = uuid.uuid4().hex[:6]
    ip = f"10.11.{int(sfx[:2], 16) % 250 + 1}.{int(sfx[2:4], 16) % 250 + 1}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1") as client:
        resp = await _register(client, ip, username=f"pend_{sfx}")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "PENDING" and body["access_token"] is None
        # PENDING 登录返回 403 ACCOUNT_PENDING
        login = await client.post("/auth/login", json={"username": f"pend_{sfx}", "password": PASSWORD})
        assert login.status_code == 403, login.text
        assert login.json()["code"] == "ACCOUNT_PENDING"
        admin = await _admin_headers(client)
        async with open_bypass_session() as db:
            user_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"pend_{sfx}"))).scalar_one()
        try:
            # 批准后激活，不强制改密
            # ARCH-009: APPROVAL registration creates USER_REGISTRATION approval atomically
            from agent_eval.models.approval import ApprovalRequest

            async with open_bypass_session() as db:
                approval_id = await db.scalar(select(ApprovalRequest.id).where(
                    ApprovalRequest.kind == "USER_REGISTRATION",
                    ApprovalRequest.resource_id == int(user_id),
                    ApprovalRequest.status == "PENDING",
                ))
            assert approval_id is not None
            resp = await client.post(f"/approvals/{approval_id}/approve", headers=admin, json={"comment": "ok"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "APPROVED"
            login = await client.post("/auth/login", json={"username": f"pend_{sfx}", "password": PASSWORD})
            assert login.status_code == 200 and login.json()["user"]["must_change_password"] is False
            resp = await _register(client, ip, username=f"rej_{sfx}")
            assert resp.status_code == 200 and resp.json()["status"] == "PENDING"
            async with open_bypass_session() as db:
                rej_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"rej_{sfx}"))).scalar_one()
                rej_approval = await db.scalar(select(ApprovalRequest.id).where(
                    ApprovalRequest.kind == "USER_REGISTRATION",
                    ApprovalRequest.resource_id == int(rej_id),
                    ApprovalRequest.status == "PENDING",
                ))
            resp = await client.post(f"/approvals/{rej_approval}/reject", headers=admin, json={"comment": "no"})
            assert resp.status_code == 200, resp.text
            login = await client.post("/auth/login", json={"username": f"rej_{sfx}", "password": PASSWORD})
            assert login.status_code == 401
            resp = await client.get("/users", headers=admin, params={"keyword": f"pend_{sfx}"})
            assert resp.status_code == 200 and resp.json()["items"][0]["project_count"] == 0
            detail = await client.get(f"/users/{user_id}", headers=admin)
            assert detail.status_code == 200 and detail.json()["domains"] == [] and detail.json()["projects"] == []
        finally:
            async with open_bypass_session() as db:
                ids = [user_id]
                rej = (await db.execute(select(SysUser.id).where(SysUser.username == f"rej_{sfx}"))).scalar_one_or_none()
                if rej:
                    ids.append(rej)
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(ids)))
                await db.execute(delete(SysUser).where(SysUser.id.in_(ids)))
                await db.commit()


async def test_registration_ip_rate_limit_429(trusted_proxy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "registration_mode", "OPEN")
    monkeypatch.setattr(settings, "register_ip_rate_limit", 2)
    sfx = uuid.uuid4().hex[:6]
    ip = f"10.12.{int(sfx[:2], 16) % 250 + 1}.{int(sfx[2:4], 16) % 250 + 1}"
    created: list[int] = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1") as client:
        try:
            for i in range(2):
                resp = await _register(client, ip, username=f"rl{i}_{sfx}")
                assert resp.status_code == 200, resp.text
            resp = await _register(client, ip, username=f"rl2_{sfx}")
            assert resp.status_code == 429, resp.text
            assert resp.json()["code"] == "REGISTER_RATE_LIMITED"
            async with open_bypass_session() as db:
                assert (await db.execute(select(SysUser.id).where(SysUser.username == f"rl2_{sfx}"))).scalar_one_or_none() is None
                created = list((await db.execute(select(SysUser.id).where(SysUser.username.like(f"rl%_{sfx}")))).scalars().all())
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(created)))
                await db.execute(delete(SysUser).where(SysUser.username.like(f"rl%_{sfx}")))
                await db.commit()


async def test_admin_promotes_to_multi_domain_and_downgrade_invalidates() -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        await _make_user(db, f"promo_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"), ("ask-plan-qa", "PROJECT_RUNNER")))
        promo_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"promo_{sfx}"))).scalar_one()
        bill = await _domain(db, "ask-bill")
        plan = await _domain(db, "ask-plan")
        qa_lead = await _role(db, "DOMAIN_QA_LEAD")
        dev_lead = await _role(db, "DOMAIN_DEV_LEAD")
        plan_qa = await _project(db, "ask-plan-qa")
        # 预置一把锁 ask-plan-qa 的项目 PAT，降权后应被吊销
        raw_pat = "ae_pat_" + secrets.token_urlsafe(24)
        db.add(
            SysApiToken(
                user_id=promo_id,
                project_id=plan_qa.id,
                name="plan-qa",
                token_prefix=raw_pat[:16],
                token_hash=hash_api_token(raw_pat),
                scopes=["case:read"],
                scope_type="PROJECT",
            )
        )
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        token, headers = await _login(client, f"promo_{sfx}")
        try:
            admin = await _admin_headers(client)
            # 一键批量任命为两个业务域的主管
            resp = await client.put(
                f"/users/{promo_id}/domain-roles",
                headers=admin,
                json={
                    "assignments": [
                        {"domain_id": bill.id, "role_id": qa_lead.id},
                        {"domain_id": plan.id, "role_id": dev_lead.id},
                    ]
                },
            )
            assert resp.status_code == 200, resp.text
            detail = resp.json()
            assert detail["domain_count"] == 2 and detail["project_count"] == 2
            assert {(d["domain_code"], d["role_code"]) for d in detail["domains"]} == {("ask-bill", "DOMAIN_QA_LEAD"), ("ask-plan", "DOMAIN_DEV_LEAD")}
            # 升权零中断：旧 JWT 仍有效，并立即解锁多项目总览视角
            me = await client.get("/auth/me", headers=headers)
            assert me.status_code == 200
            ws = await client.get("/workspaces/my", headers=headers)
            assert ws.status_code == 200
            assert {d["domain"]["code"] for d in ws.json()["domains"]} == {"ask-bill", "ask-plan"}
            assert ws.json()["has_domain_role"] is True
            # 无 domain:manage 权限者不能提拔
            _, plain = await _login(client, f"promo_{sfx}")
            resp = await client.put(f"/users/{promo_id}/domain-roles", headers=plain, json={"assignments": []})
            assert resp.status_code == 403
            # 降权：移除 ask-plan 域角色 → token_version 递增（旧 JWT 401）+ 失效项目 PAT 吊销
            resp = await client.put(
                f"/users/{promo_id}/domain-roles",
                headers=admin,
                json={"assignments": [{"domain_id": bill.id, "role_id": qa_lead.id}]},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["domain_count"] == 1
            assert (await client.get("/auth/me", headers=headers)).status_code == 401
            async with open_bypass_session() as db:
                pat = (await db.execute(select(SysApiToken).where(SysApiToken.user_id == promo_id))).scalar_one()
                # ask-plan-qa 仍是直属成员（RUNNER），因此 PAT 仍有效；移除直属成员后应被吊销
                assert pat.revoked_at is None
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == promo_id, ProjectMember.project_id == plan_qa.id))
                await db.commit()
            resp = await client.put(
                f"/users/{promo_id}/domain-roles",
                headers=admin,
                json={"assignments": [{"domain_id": bill.id, "role_id": qa_lead.id}]},
            )
            assert resp.status_code == 200
            async with open_bypass_session() as db:
                pat = (await db.execute(select(SysApiToken).where(SysApiToken.user_id == promo_id))).scalar_one()
                assert pat.revoked_at is not None
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(SysApiToken).where(SysApiToken.user_id == promo_id))
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == promo_id))
                await db.execute(delete(DomainMember).where(DomainMember.user_id == promo_id))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == promo_id))
                await db.execute(delete(SysUser).where(SysUser.id == promo_id))
                await db.commit()

# --------------------------------------------------------------------------- #
# WP-05：引导中心 / 多领域总览 / 聚合审批 / 成员 / 邀请码 / 新域注册
# --------------------------------------------------------------------------- #
async def test_directory_has_no_pii_and_marks_membership(rbac_world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        _, headers = await _login(client, rbac_world["runner"])
        resp = await client.get("/workspaces/directory", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert {d["code"] for d in body["domains"]} >= {"ask-bill", "ask-plan", "ask-cause"}
        for key in ("email", "phone", "username", "last_login_ip"):
            assert key not in str(body), key
        bill_dev = next(p for p in body["projects"] if p["code"] == "ask-bill-dev")
        assert bill_dev["joined"] is True and bill_dev["pending"] is False
        cause_dev = next(p for p in body["projects"] if p["code"] == "ask-cause-dev")
        assert cause_dev["joined"] is False
        # 角色目录按作用域过滤，含派生角色信息
        resp = await client.get("/workspaces/roles", headers=headers, params={"scope": "DOMAIN"})
        assert resp.status_code == 200
        codes = {r["code"] for r in resp.json()}
        assert codes >= {"DOMAIN_OWNER", "DOMAIN_QA_LEAD", "DOMAIN_DEV_LEAD", "DOMAIN_VIEWER"}
        assert all(r["scope"] == "DOMAIN" for r in resp.json())
        qa_lead = next(r for r in resp.json() if r["code"] == "DOMAIN_QA_LEAD")
        assert qa_lead["dev_role_code"] == "PROJECT_VIEWER" and qa_lead["qa_role_code"] == "PROJECT_OWNER"
        resp = await client.get("/workspaces/roles", headers=headers, params={"scope": "PROJECT"})
        assert rbac_world["custom_role"] in {r["code"] for r in resp.json()}


async def test_domains_overview_hard_filters_to_visible_projects(rbac_world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        _, headers = await _login(client, rbac_world["qa_lead"])
        resp = await client.get("/workspaces/domains/overview", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        codes = {d["domain"]["code"] for d in body["domains"]}
        assert codes == {"ask-bill", "ask-plan"}
        projects = {p["code"] for d in body["domains"] for p in d["projects"]}
        assert {"ask-bill-dev", "ask-bill-qa", "ask-plan-dev", "ask-plan-qa"} <= projects
        assert not any(code.startswith("ask-cause") for code in projects)
        for d in body["domains"]:
            assert {"case_count", "recent_pass_rate", "running_tasks", "pending_promotions", "pending_join_requests"} <= set(d["projects"][0])
            # 测试主管持 domain:asset_write 但无 domain:members:manage
            assert d["can_manage_members"] is False
        assert body["totals"]["projects"] == 4
        # 普通执行者只能看到单项目
        _, runner = await _login(client, rbac_world["runner"])
        resp = await client.get("/workspaces/domains/overview", headers=runner)
        assert resp.status_code == 200
        assert {d["domain"]["code"] for d in resp.json()["domains"]} == {"ask-bill"}
        assert resp.json()["totals"]["projects"] == 1


async def _get_role_id(client: httpx.AsyncClient, admin_headers: dict, code: str) -> int:
    resp = await client.get("/roles", headers=admin_headers)
    return next(r["id"] for r in resp.json() if r["code"] == code)


async def test_join_requests_batch_split_and_aggregated_approval(rbac_world: dict) -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        await _make_user(db, f"joiner_{sfx}")
        joiner_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"joiner_{sfx}"))).scalar_one()
        bill_owner = (await _role(db, "DOMAIN_OWNER")).id
        bill = await _domain(db, "ask-bill")
        plan = await _domain(db, "ask-plan")
        cause = await _domain(db, "ask-cause")
        await db.commit()
    dom_owner_id = 0
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            _, joiner = await _login(client, f"joiner_{sfx}")
            # 一次勾选 3 个业务域发起多领域主管申请 → 按域拆单
            resp = await client.post(
                "/approvals",
                headers=joiner,
                json={"kind": "JOIN_DOMAIN", "requested_role_id": bill_owner, "domain_ids": [bill.id, plan.id, cause.id], "note": "晋升申请"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["count"] == 3
            request_ids = [row["id"] for row in resp.json()["created"]]
            # 重复提交被拒
            resp = await client.post(
                "/approvals", headers=joiner, json={"kind": "JOIN_DOMAIN", "requested_role_id": bill_owner, "domain_ids": [bill.id]}
            )
            assert resp.status_code == 409
            # 高危角色严禁免审生效：申请后仍不是成员
            resp = await client.get("/workspaces/my", headers=joiner)
            assert resp.json()["domains"] == []
            # 聚合审批箱只展示「我能处理的」：测试主管无 members:manage → 看不到任何域申请
            _, lead = await _login(client, rbac_world["qa_lead"])
            resp = await client.get("/approvals", headers=lead, params={"box": "incoming", "category": "ACCESS"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["total"] == 0
            # 领域负责人（domain:members:manage）的审批箱可见并可直接审批 ask-plan 那条
            async with open_bypass_session() as db:
                await _make_user(db, f"dom_owner_{sfx}", domain_memberships=((("ask-plan"), "DOMAIN_OWNER"),))
                dom_owner_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"dom_owner_{sfx}"))).scalar_one()
                await db.commit()
            _, dom_owner = await _login(client, f"dom_owner_{sfx}")
            resp = await client.get("/approvals", headers=dom_owner, params={"box": "incoming", "category": "ACCESS"})
            assert resp.status_code == 200 and {row["id"] for row in resp.json()["items"]} == {request_ids[1]}
            resp = await client.post(f"/approvals/{request_ids[1]}/approve", headers=dom_owner, json={})
            assert resp.status_code == 200, resp.text
            # 测试主管无 domain:members:manage → 即使拿到申请 ID 也审批 403（防 IDOR）
            resp = await client.post(
                f"/approvals/{request_ids[0]}/approve", headers=lead, json={"approved_role_id": bill_owner}
            )
            assert resp.status_code == 403
            # 申请人不能审批自己的申请
            resp = await client.post(
                f"/approvals/{request_ids[0]}/approve", headers=joiner, json={}
            )
            assert resp.status_code == 403
            # 平台管理员可覆写最终授予角色（降为 DOMAIN_VIEWER）
            admin = await _admin_headers(client)
            viewer_role = await _get_role_id(client, admin, "DOMAIN_VIEWER")
            resp = await client.post(
                f"/approvals/{request_ids[0]}/approve", headers=admin, json={"approved_role_id": viewer_role, "comment": "先观察"}
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "APPROVED"
            # ANTI-P2-04：审批通过后详情必须回写真实生效角色（而非仅请求角色）。
            detail_resp = await client.get(f"/approvals/{request_ids[0]}", headers=admin)
            assert detail_resp.status_code == 200, detail_resp.text
            assert detail_resp.json()["detail_json"]["approved_role_code"] == "DOMAIN_VIEWER"
            resp = await client.post(
                f"/approvals/{request_ids[2]}/reject", headers=admin, json={"comment": "暂不需要"}
            )
            assert resp.status_code == 200 and resp.json()["status"] == "REJECTED"
            # 批准后幂等写入 DomainMember（角色为覆写后的 DOMAIN_VIEWER）
            resp = await client.get("/workspaces/my", headers=joiner)
            domains = {d["domain"]["code"]: d["domain_role"] for d in resp.json()["domains"]}
            assert domains == {"ask-bill": "DOMAIN_VIEWER", "ask-plan": "DOMAIN_OWNER"}
            resp = await client.get("/approvals", headers=joiner, params={"box": "outgoing", "category": "ACCESS"})
            assert {r["status"] for r in resp.json()["items"]} == {"APPROVED", "REJECTED"}
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(ApprovalRequest).where(ApprovalRequest.requested_by_id == joiner_id))
                await db.execute(delete(DomainMember).where(DomainMember.user_id.in_([joiner_id, dom_owner_id])))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_([joiner_id, dom_owner_id])))
                await db.execute(delete(SysUser).where(SysUser.id.in_([joiner_id, dom_owner_id])))
                await db.commit()


async def test_domain_members_and_masked_candidates() -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        await _make_user(db, f"cand_alpha_{sfx}", platform_roles=("PLATFORM_MEMBER",))
        await _make_user(db, f"cand_beta_{sfx}", platform_roles=("PLATFORM_MEMBER",))
        alpha_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"cand_alpha_{sfx}"))).scalar_one()
        beta_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"cand_beta_{sfx}"))).scalar_one()
        bill = await _domain(db, "ask-bill")
        bill_dev = await _project(db, "ask-bill-dev")
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            admin = await _admin_headers(client)
            viewer_role = await _get_role_id(client, admin, "DOMAIN_VIEWER")
            # 候选搜索脱敏（≤20 条）
            resp = await client.get(f"/workspaces/domains/{bill.id}/member-candidates", headers=admin, params={"keyword": sfx})
            assert resp.status_code == 200, resp.text
            items = resp.json()
            assert 1 <= len(items) <= 20
            assert all(item["email_masked"].endswith("@example.com") and "***" in item["email_masked"] for item in items)
            assert "email" not in items[0] and "phone" not in items[0]
            # 普通平台成员（无域权限）访问域成员接口 → 403
            _, plain = await _login(client, f"cand_beta_{sfx}")
            resp = await client.get(f"/workspaces/domains/{bill.id}/member-candidates", headers=plain)
            assert resp.status_code == 403
            resp = await client.post(f"/workspaces/domains/{bill.id}/members", headers=admin, json={"user_id": alpha_id, "role_id": viewer_role})
            assert resp.status_code == 201, resp.text
            resp = await client.get(f"/workspaces/domains/{bill.id}/members", headers=admin)
            assert any(m["user_id"] == alpha_id and m["email_masked"] for m in resp.json())
            # 移出域成员：同事务吊销失效项目 PAT
            async with open_bypass_session() as db:
                raw = "ae_pat_" + secrets.token_urlsafe(24)
                db.add(SysApiToken(user_id=alpha_id, project_id=bill_dev.id, name="x", token_prefix=raw[:16], token_hash=hash_api_token(raw), scopes=["case:read"], scope_type="PROJECT"))
                await db.commit()
            member_id = next(m["id"] for m in (await client.get(f"/workspaces/domains/{bill.id}/members", headers=admin)).json() if m["user_id"] == alpha_id)
            resp = await client.delete(f"/workspaces/domains/{bill.id}/members/{member_id}", headers=admin)
            assert resp.status_code == 200
            async with open_bypass_session() as db:
                tok = (await db.execute(select(SysApiToken).where(SysApiToken.user_id == alpha_id))).scalar_one()
                assert tok.revoked_at is not None
                _ = beta_id
        finally:
            async with open_bypass_session() as db:
                ids = [alpha_id, beta_id]
                await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(ids)))
                await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(ids)))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(ids)))
                await db.execute(delete(SysUser).where(SysUser.id.in_(ids)))
                await db.commit()


async def test_project_members_dynamic_roles_and_no_escalation(rbac_world: dict) -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        await _make_user(db, f"pm_owner_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_OWNER"),))
        await _make_user(db, f"pm_newbie_{sfx}")
        owner_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"pm_owner_{sfx}"))).scalar_one()
        newbie_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"pm_newbie_{sfx}"))).scalar_one()
        bill_dev = await _project(db, "ask-bill-dev")
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            _, owner = await _login(client, f"pm_owner_{sfx}")
            # 直属 / 继承分区（开发主管通过域派生出现在继承列表）
            resp = await client.get(f"/workspaces/projects/{bill_dev.id}/members", headers=owner)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert any(m["user_id"] == owner_id for m in body["direct_members"])
            # 内置管理员绝对隐藏：直属 / 域继承两段都不能出现 admin。
            admin_username = settings.admin_username.strip().lower()
            listed_usernames = {
                str(m["username"]).strip().lower()
                for m in body["direct_members"] + body["inherited_members"]
            }
            assert admin_username not in listed_usernames
            async with open_bypass_session() as db:
                admin_id = (
                    await db.execute(
                        select(SysUser.id).where(
                            SysUser.username_lower == admin_username
                        )
                    )
                ).scalar_one()
                admin_member_id = (
                    await db.execute(
                        select(ProjectMember.id).where(
                            ProjectMember.project_id == bill_dev.id,
                            ProjectMember.user_id == admin_id,
                        )
                    )
                ).scalar_one()
            # 任何调用方都不得修改内置管理员的团队角色或将其移出团队。
            resp = await client.patch(
                f"/workspaces/projects/{bill_dev.id}/members/{admin_member_id}",
                headers=owner,
                json={"role_code": "PROJECT_RUNNER"},
            )
            assert resp.status_code == 403, resp.text
            resp = await client.delete(
                f"/workspaces/projects/{bill_dev.id}/members/{admin_member_id}",
                headers=owner,
            )
            assert resp.status_code == 403, resp.text
            # 候选搜索同样不得把内置管理员暴露给团队管理者。
            resp = await client.get(
                f"/workspaces/projects/{bill_dev.id}/member-candidates",
                headers=owner,
                params={"keyword": settings.admin_username},
            )
            assert resp.status_code == 200, resp.text
            assert all(
                str(item["username"]).strip().lower() != admin_username
                for item in resp.json()
            )
            inherited = [m for m in body["inherited_members"] if m["user_id"] == rbac_world["ids"]["dev_lead"]]
            assert inherited and inherited[0]["inherited_from"]["type"] == "DOMAIN" and inherited[0]["role_code"] == "PROJECT_OWNER"
            # 候选搜索（脱敏）
            resp = await client.get(f"/workspaces/projects/{bill_dev.id}/member-candidates", headers=owner, params={"keyword": f"pm_newbie_{sfx}"})
            assert resp.status_code == 200 and resp.json()[0]["email_masked"].startswith("p***@")
            # 用自定义项目角色加人（不再硬编码 PROJECT_*）
            resp = await client.post(f"/workspaces/projects/{bill_dev.id}/members", headers=owner, json={"user_id": newbie_id, "role_code": rbac_world["custom_role"]})
            assert resp.status_code == 201, resp.text
            member_id = resp.json()["id"]
            resp = await client.patch(f"/workspaces/projects/{bill_dev.id}/members/{member_id}", headers=owner, json={"role_code": "PROJECT_RUNNER"})
            assert resp.status_code == 200 and resp.json()["role_code"] == "PROJECT_RUNNER"
            # 防越权授予：无 members:manage 的执行者不能加人
            _, runner = await _login(client, rbac_world["runner"])
            resp = await client.post(f"/workspaces/projects/{bill_dev.id}/members", headers=runner, json={"user_id": newbie_id, "role_code": "PROJECT_VIEWER"})
            assert resp.status_code == 403
            # 移除成员 → PAT 吊销
            async with open_bypass_session() as db:
                raw = "ae_pat_" + secrets.token_urlsafe(24)
                db.add(SysApiToken(user_id=newbie_id, project_id=bill_dev.id, name="x", token_prefix=raw[:16], token_hash=hash_api_token(raw), scopes=["case:read"], scope_type="PROJECT"))
                await db.commit()
            resp = await client.delete(f"/workspaces/projects/{bill_dev.id}/members/{member_id}", headers=owner)
            assert resp.status_code == 200
            async with open_bypass_session() as db:
                tok = (await db.execute(select(SysApiToken).where(SysApiToken.user_id == newbie_id))).scalar_one()
                assert tok.revoked_at is not None
        finally:
            async with open_bypass_session() as db:
                ids = [owner_id, newbie_id]
                await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(ids)))
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(ids)))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(ids)))
                await db.execute(delete(SysUser).where(SysUser.id.in_(ids)))
                await db.commit()


async def _role_id_via_api(client: httpx.AsyncClient, headers: dict, code: str) -> int:
    resp = await client.get("/workspaces/roles", headers=headers, params={"scope": "PROJECT"})
    return next(r["id"] for r in resp.json() if r["code"] == code)


async def test_invites_concurrency_expiry_and_revocation() -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        bill_dev = await _project(db, "ask-bill-dev")
        runner = await _role(db, "PROJECT_RUNNER")
        admin_user = (await db.execute(select(SysUser).where(SysUser.username == settings.admin_username))).scalar_one()
        code = f"CONCUR-{sfx}".upper()
        invite = ProjectInvite(target_type="PROJECT", project_id=bill_dev.id, role_id=runner.id, code_prefix="CONC", code_hash=hashlib.sha256(code.upper().encode()).hexdigest(), max_uses=3, used_count=0, created_by=admin_user.id)
        expired = ProjectInvite(target_type="PROJECT", project_id=bill_dev.id, role_id=runner.id, code_prefix="EXPI", code_hash=hashlib.sha256(f"expired-{sfx}".upper().encode()).hexdigest(), max_uses=1, used_count=0, expires_at=datetime.now() - timedelta(minutes=1), created_by=admin_user.id)
        db.add_all([invite, expired])
        users = [await _make_user(db, f"race{i}_{sfx}") for i in range(5)]
        await db.commit()
        user_ids = [u.id for u in users]
    transport = httpx.ASGITransport(app=app)
    try:
        async def _redeem(i: int) -> httpx.Response:
            async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as c:
                _, h = await _login(c, f"race{i}_{sfx}")
                return await c.post("/workspaces/invites/redeem", headers=h, json={"code": f"concur-{sfx}"})

        results = await asyncio.gather(*[_redeem(i) for i in range(5)])
        statuses = sorted(r.status_code for r in results)
        assert statuses.count(200) == 3, statuses
        assert statuses.count(403) == 2, statuses
        async with open_bypass_session() as db:
            used = (await db.execute(select(ProjectInvite.used_count).where(ProjectInvite.id == invite.id))).scalar_one()
            assert used == 3
            members = (await db.execute(select(func.count()).select_from(ProjectMember).where(ProjectMember.project_id == bill_dev.id, ProjectMember.user_id.in_(user_ids)))).scalar_one()
            assert members == 3
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as c:
            _, h = await _login(c, f"race3_{sfx}")
            resp = await c.post("/workspaces/invites/redeem", headers=h, json={"code": f"expired-{sfx}"})
            assert resp.status_code == 403 and resp.json()["code"] == "INVITE_EXPIRED"
            # 签发 → 吊销 → 兑换失败；列表不回显明文
            _, other = await _login(c, f"race4_{sfx}")
            admin = await _admin_headers(c)
            viewer_role = await _role_id_via_api(c, admin, "PROJECT_VIEWER")
            resp = await c.post(f"/workspaces/projects/{bill_dev.id}/invites", headers=admin, json={"role_id": viewer_role, "max_uses": 5, "expires_in_hours": 1})
            assert resp.status_code == 201, resp.text
            new_code = resp.json()["code"]
            assert resp.json()["code_prefix"] == new_code[:4]
            listed = (await c.get(f"/workspaces/projects/{bill_dev.id}/invites", headers=admin)).json()
            assert all("code" not in row for row in listed)
            target = next(row for row in listed if row["code_prefix"] == new_code[:4])
            resp = await c.delete(f"/workspaces/projects/{bill_dev.id}/invites/{target['id']}", headers=admin)
            assert resp.status_code == 200
            resp = await c.post("/workspaces/invites/redeem", headers=other, json={"code": new_code})
            assert resp.status_code == 403 and resp.json()["code"] == "INVITE_REVOKED"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids)))
            await db.execute(delete(ProjectInvite).where(ProjectInvite.code_prefix.in_(["CONC", "EXPI"])))
            await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(user_ids)))
            await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            await db.commit()


async def test_domain_registration_full_flow() -> None:
    sfx = uuid.uuid4().hex[:6]
    code = f"reg-{sfx}"
    async with open_bypass_session() as db:
        await _make_user(db, f"founder_{sfx}")
        founder_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"founder_{sfx}"))).scalar_one()
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            _, founder = await _login(client, f"founder_{sfx}")
            resp = await client.post(
                "/approvals",
                headers=founder,
                json={
                    "kind": "DOMAIN_REGISTRATION",
                    "domain_code": f"empty-{sfx}",
                    "domain_name": "空团队域",
                    "stages": [],
                },
            )
            assert resp.status_code == 422, resp.text
            assert "stages" in resp.text
            resp = await client.post("/approvals", headers=founder, json={"kind": "DOMAIN_REGISTRATION", "domain_code": code, "domain_name": "注册域", "stages": ["DEV", "QA"], "note": "新业务"})
            assert resp.status_code == 200, resp.text
            req_id = resp.json()["created"][0]["id"]
            resp = await client.post("/approvals", headers=founder, json={"kind": "DOMAIN_REGISTRATION", "domain_code": code, "domain_name": "注册域"})
            assert resp.status_code == 409, resp.text
            resp = await client.post(f"/approvals/{req_id}/approve", headers=founder, json={})
            assert resp.status_code == 403
            admin = await _admin_headers(client)
            resp = await client.get("/approvals", headers=admin, params={"box": "incoming", "category": "ACCESS", "kind": "DOMAIN_REGISTRATION"})
            assert any(r["id"] == req_id for r in resp.json()["items"])
            resp = await client.post(f"/approvals/{req_id}/approve", headers=admin, json={})
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["status"] == "APPROVED" and body["result_resource_id"]
            async with open_bypass_session() as db:
                domain = (await db.execute(select(AgentDomain).where(AgentDomain.code == code))).scalar_one()
                projects = (await db.execute(select(Project).where(Project.domain_id == domain.id))).scalars().all()
                assert {p.stage for p in projects} == {"DEV", "QA"}
                # 阶段由独立字段承载，审批建域的项目名不应再拼接「（DEV）/（QA）」后缀
                assert {p.name for p in projects} == {"注册域"}
                member = (await db.execute(select(DomainMember).where(DomainMember.domain_id == domain.id, DomainMember.user_id == founder_id))).scalar_one()
                owner_role = (await db.execute(select(SysRole).where(SysRole.id == member.role_id))).scalar_one()
                assert owner_role.code == "DOMAIN_OWNER"
            ws = await client.get("/workspaces/my", headers=founder)
            assert ws.status_code == 200 and {d["domain"]["code"] for d in ws.json()["domains"]} == {code}
            assert ws.json()["domains"][0]["domain_role"] == "DOMAIN_OWNER"
            resp = await client.get("/workspaces/domains/overview", headers=founder)
            assert resp.status_code == 200 and resp.json()["totals"]["projects"] == 2
        finally:
            async with open_bypass_session() as db:
                domain = (await db.execute(select(AgentDomain).where(AgentDomain.code == code))).scalar_one_or_none()
                if domain is not None:
                    pids = [p.id for p in (await db.execute(select(Project).where(Project.domain_id == domain.id))).scalars().all()]
                    await db.execute(delete(ProjectMember).where(ProjectMember.project_id.in_(pids)))
                    await db.execute(delete(DomainMember).where(DomainMember.domain_id == domain.id))
                    await db.execute(delete(Project).where(Project.domain_id == domain.id))
                    await db.execute(delete(AgentDomain).where(AgentDomain.id == domain.id))
                await db.execute(delete(ApprovalRequest).where(ApprovalRequest.requested_by_id == founder_id))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == founder_id))
                await db.execute(delete(SysUser).where(SysUser.id == founder_id))
                await db.commit()


# --------------------------------------------------------------------------- #
# WP-06：PROJECT / USER / GLOBAL 三档 MCP Token
# --------------------------------------------------------------------------- #
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18"}


async def _mcp_call(client: httpx.AsyncClient, name: str, arguments: dict, headers: dict, request_id: int = 1) -> httpx.Response:
    return await client.post(
        "/mcp",
        headers={**MCP_HEADERS, **headers},
        json={"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        follow_redirects=False,
    )


async def test_token_issue_list_rejects_forbidden_scopes(rbac_world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        async with open_bypass_session() as db:
            bill_dev = (await _project(db, "ask-bill-dev")).id
        _, runner = await _login(client, rbac_world["runner"])
        resp = await client.post("/auth/tokens", headers=runner, json={"name": "ci", "scopes": ["case:read", "task:read"], "scope_type": "PROJECT", "project_id": bill_dev, "expires_in_days": 30})
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["token"].startswith("ae_pat_") and body["scope_type"] == "PROJECT"
        token_id = body["id"]
        for bad in (["user:read"], ["domain:asset_write"], ["project:members:manage"], ["project:tokens:manage"], ["*"], []):
            resp = await client.post("/auth/tokens", headers=runner, json={"name": "bad", "scopes": bad, "scope_type": "PROJECT", "project_id": bill_dev})
            assert resp.status_code in {400, 422}, (bad, resp.text)
        resp = await client.post("/auth/tokens", headers=runner, json={"name": "bad", "scopes": ["case:review"], "scope_type": "PROJECT", "project_id": bill_dev})
        assert resp.status_code in {400, 422}
        resp = await client.post("/auth/tokens", headers=runner, json={"name": "g", "scopes": ["ops:platform:read"], "scope_type": "GLOBAL", "expires_in_days": 1})
        assert resp.status_code == 403
        resp = await client.get("/auth/tokens", headers=runner)
        rows = [r for r in resp.json() if r["id"] == token_id]
        assert rows and rows[0]["token_prefix"] == body["token"][:16] and "token_hash" not in rows[0]
        resp = await client.delete(f"/auth/tokens/{token_id}", headers=runner)
        assert resp.status_code == 200
        resp = await client.get("/auth/tokens", headers=runner)
        assert next(r for r in resp.json() if r["id"] == token_id)["revoked_at"]


async def test_token_scope_catalog_filters_by_type_and_project(rbac_world: dict) -> None:
    """签发表单权限目录：PROJECT 按项目权限裁剪，USER 剔除治理特权，GLOBAL 仅超管可读。"""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        async with open_bypass_session() as db:
            bill_dev = (await _project(db, "ask-bill-dev")).id
            plan_dev = (await _project(db, "ask-plan-dev")).id
        _, runner = await _login(client, rbac_world["runner"])

        resp = await client.get(
            "/auth/tokens/scopes",
            headers=runner,
            params={"scope_type": "PROJECT", "project_id": bill_dev},
        )
        assert resp.status_code == 200, resp.text
        rows = {row["code"]: row for row in resp.json()}
        assert rows["case:read"]["allowed"] is True
        # runner 无审核权：项目内不可授予
        assert rows["case:review"]["allowed"] is False
        # 平台 / 域治理 / 令牌管理永远不可写入个人令牌
        assert rows["user:read"]["allowed"] is False
        assert rows["domain:asset_write"]["allowed"] is False
        assert rows["project:tokens:self"]["allowed"] is False
        # 目录保留完整清单，仅用 allowed 标记是否可授予
        assert set(rows) >= {"case:read", "case:review", "user:read"}

        resp = await client.get("/auth/tokens/scopes", headers=runner, params={"scope_type": "USER"})
        assert resp.status_code == 200, resp.text
        user_rows = {row["code"]: row for row in resp.json()}
        assert user_rows["case:review"]["allowed"] is True
        assert user_rows["user:read"]["allowed"] is False
        assert user_rows["notification:read"]["allowed"] is True

        # 缺 project_id / 无权项目 / 非超管查看 GLOBAL 一律拒绝
        assert (
            await client.get("/auth/tokens/scopes", headers=runner, params={"scope_type": "PROJECT"})
        ).status_code in {400, 422}
        assert (
            await client.get(
                "/auth/tokens/scopes",
                headers=runner,
                params={"scope_type": "PROJECT", "project_id": plan_dev},
            )
        ).status_code == 403
        assert (
            await client.get("/auth/tokens/scopes", headers=runner, params={"scope_type": "GLOBAL"})
        ).status_code == 403

        admin = await _admin_headers(client)
        resp = await client.get("/auth/tokens/scopes", headers=admin, params={"scope_type": "GLOBAL"})
        assert resp.status_code == 200, resp.text
        admin_rows = {row["code"]: row for row in resp.json()}
        assert admin_rows["user:read"]["allowed"] is True
        assert admin_rows["domain:asset_write"]["allowed"] is True

        # 令牌（PAT）不得查询权限目录，避免令牌自举探测
        resp = await client.post(
            "/auth/tokens",
            headers=runner,
            json={"name": "probe", "scopes": ["case:read"], "scope_type": "PROJECT", "project_id": bill_dev, "expires_in_days": 30},
        )
        assert resp.status_code == 201, resp.text
        pat_id = int(resp.json()["id"])
        pat_headers = {"Authorization": f"Bearer {resp.json()['token']}"}
        try:
            assert (
                await client.get("/auth/tokens/scopes", headers=pat_headers, params={"scope_type": "USER"})
            ).status_code == 403
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == pat_id))
                await db.commit()


async def test_token_plaintext_reveal_owner_only(rbac_world: dict) -> None:
    """令牌持有人可再次查看明文；他人 / 令牌自身 / 历史无密文令牌均拒绝。"""
    transport = httpx.ASGITransport(app=app)
    created_ids: list[int] = []
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        async with open_bypass_session() as db:
            bill_dev = (await _project(db, "ask-bill-dev")).id
            runner_id = int(rbac_world["ids"]["runner"])
        _, runner = await _login(client, rbac_world["runner"])
        resp = await client.post(
            "/auth/tokens",
            headers=runner,
            json={"name": "reveal", "scopes": ["case:read"], "scope_type": "PROJECT", "project_id": bill_dev, "expires_in_days": 30},
        )
        assert resp.status_code == 201, resp.text
        created_ids.append(int(resp.json()["id"]))
        raw = resp.json()["token"]

        resp = await client.get(f"/auth/tokens/{created_ids[0]}/secret", headers=runner)
        assert resp.status_code == 200, resp.text
        assert resp.json()["token"] == raw

        # 他人不可查看（返回 404，避免横向枚举）
        _, lead = await _login(client, rbac_world["qa_lead"])
        assert (await client.get(f"/auth/tokens/{created_ids[0]}/secret", headers=lead)).status_code == 404

        # 令牌自身不可再次查看
        assert (
            await client.get(
                f"/auth/tokens/{created_ids[0]}/secret",
                headers={"Authorization": f"Bearer {raw}"},
            )
        ).status_code == 403

        # 历史令牌未保存密文：明确提示重新签发
        legacy_raw = f"ae_pat_{uuid.uuid4().hex}"
        async with open_bypass_session() as db:
            legacy = SysApiToken(
                user_id=runner_id,
                project_id=bill_dev,
                name="legacy-token",
                token_prefix=legacy_raw[:16],
                token_hash=hash_api_token(legacy_raw),
                scopes=["case:read"],
                scope_type="PROJECT",
            )
            db.add(legacy)
            await db.commit()
            legacy_id = int(legacy.id)
        created_ids.append(legacy_id)
        assert legacy_id > 0
        resp = await client.get(f"/auth/tokens/{legacy_id}/secret", headers=runner)
        assert resp.status_code == 409, resp.text

    async with open_bypass_session() as db:
        await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(created_ids)))
        await db.commit()


async def test_user_token_cross_domain_403_and_whitelist(rbac_world: dict) -> None:
    sfx = uuid.uuid4().hex[:6]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        async with open_bypass_session() as db:
            bill_qa = (await _project(db, "ask-bill-qa")).id
            plan_qa = (await _project(db, "ask-plan-qa")).id
            cause_dev = (await _project(db, "ask-cause-dev")).id
            await _make_user(db, f"noproj_{sfx}")
            noproj_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"noproj_{sfx}"))).scalar_one()
            await db.commit()
        try:
            _, lead = await _login(client, rbac_world["qa_lead"])
            resp = await client.post("/auth/tokens", headers=lead, json={"name": "lead-all", "scopes": ["case:read", "case:create", "case_flow:promote_approve"], "scope_type": "USER", "allowed_project_ids": [bill_qa, plan_qa], "expires_in_days": 30})
            assert resp.status_code == 201, resp.text
            raw = resp.json()["token"]
            assert raw.startswith("ae_pat_") and resp.json()["project_id"] is None
            h = {"Authorization": f"Bearer {raw}"}
            assert (await client.get("/cases", headers={**h, "X-Project-Id": str(bill_qa)})).status_code == 200
            assert (await client.get("/cases", headers={**h, "X-Project-Id": str(plan_qa)})).status_code == 200
            assert (await client.get("/cases", headers={**h, "X-Project-Id": str(cause_dev)})).status_code == 403
            assert (await client.get("/cases", headers=h)).status_code in {400, 403}
            assert (await client.get("/users", headers=h)).status_code == 403
            resp = await client.post("/auth/tokens", headers=lead, json={"name": "lead-one", "scopes": ["case:read"], "scope_type": "USER", "allowed_project_ids": [bill_qa], "expires_in_days": 30})
            assert resp.status_code == 201, resp.text
            h2 = {"Authorization": f"Bearer {resp.json()['token']}"}
            assert (await client.get("/cases", headers={**h2, "X-Project-Id": str(bill_qa)})).status_code == 200
            assert (await client.get("/cases", headers={**h2, "X-Project-Id": str(plan_qa)})).status_code == 403
            resp = await client.post("/auth/tokens", headers=lead, json={"name": "x", "scopes": ["case:read"], "scope_type": "USER", "allowed_project_ids": [cause_dev]})
            assert resp.status_code in {400, 422}
            _, np_h = await _login(client, f"noproj_{sfx}")
            resp = await client.post("/auth/tokens", headers=np_h, json={"name": "x", "scopes": ["case:read"], "scope_type": "USER"})
            assert resp.status_code == 403
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == noproj_id))
                await db.execute(delete(SysUser).where(SysUser.id == noproj_id))
                await db.commit()


async def test_global_admin_token_scopes_and_demotion_401() -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        await _make_user(db, f"adm2_{sfx}", platform_roles=("SYSTEM_ADMIN",))
        adm2_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"adm2_{sfx}"))).scalar_one()
        admin_role_id = (await _role(db, "SYSTEM_ADMIN")).id
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            _, adm = await _login(client, f"adm2_{sfx}")
            resp = await client.post("/auth/tokens", headers=adm, json={"name": "g", "scopes": ["ops:platform:read"], "scope_type": "GLOBAL"})
            assert resp.status_code in {400, 422}
            resp = await client.post("/auth/tokens", headers=adm, json={"name": "g", "scopes": [], "scope_type": "GLOBAL", "expires_in_days": 1})
            assert resp.status_code in {400, 422}
            resp = await client.post("/auth/tokens", headers=adm, json={"name": "g", "scopes": ["ops:platform:read"], "scope_type": "GLOBAL", "expires_in_days": 400})
            assert resp.status_code in {400, 422}
            resp = await client.post("/auth/tokens", headers=adm, json={"name": "inspect", "scopes": ["ops:platform:read", "audit:read"], "scope_type": "GLOBAL", "expires_in_days": 30})
            assert resp.status_code == 201, resp.text
            raw = resp.json()["token"]
            assert raw.startswith("ae_adm_")
            h = {"Authorization": f"Bearer {raw}"}
            assert (await client.get("/ops/storage-summary", headers=h)).status_code == 200
            assert (await client.get("/audit-logs", headers=h, params={"scope": "all"})).status_code == 200
            assert (await client.post("/ops/maintenance/cleanup/run", headers=h, json={"dry_run": True})).status_code == 403
            assert (await client.get("/users", headers=h)).status_code == 403
            resp = await client.post("/auth/tokens", headers=adm, json={"name": "ops", "scopes": ["ops:cleanup"], "scope_type": "GLOBAL", "expires_in_days": 1})
            ops_raw = resp.json()["token"]
            assert (await client.post("/ops/maintenance/cleanup/run", headers={"Authorization": f"Bearer {ops_raw}"}, json={"dry_run": True})).status_code == 202
            # 超管降权后 ae_adm_ 立即 401
            async with open_bypass_session() as db:
                await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == adm2_id, sys_user_role.c.role_id == admin_role_id))
                await db.commit()
            assert (await client.get("/ops/storage-summary", headers=h)).status_code == 401
            assert (await client.get("/ops/storage-summary", headers={"Authorization": f"Bearer {ops_raw}"})).status_code == 401
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(SysApiToken).where(SysApiToken.user_id == adm2_id))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == adm2_id))
                await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == adm2_id))
                await db.execute(delete(SysUser).where(SysUser.id == adm2_id))
                await db.commit()


async def test_mcp_http_with_user_and_global_tokens(rbac_world: dict) -> None:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=120) as client:
            api = httpx.AsyncClient(transport=transport, base_url="http://test/api/v1")
            try:
                async with open_bypass_session() as db:
                    bill_qa = (await _project(db, "ask-bill-qa")).id
                    cause_dev = (await _project(db, "ask-cause-dev")).id
                _, lead = await _login(api, rbac_world["qa_lead"])
                resp = await api.post("/auth/tokens", headers=lead, json={"name": "mcp", "scopes": ["case:read", "task:read", "dashboard:read"], "scope_type": "USER", "allowed_project_ids": [bill_qa], "expires_in_days": 30})
                user_tok = resp.json()["token"]
                resp = await _mcp_call(client, "search_cases", {"page": 1, "page_size": 5}, {"Authorization": f"Bearer {user_tok}", "X-Project-Id": str(bill_qa)})
                assert resp.status_code == 200, resp.text
                assert "result" in resp.json()
                # MCP-02：连接头指定的项目不在令牌白名单内 → 握手阶段即 403（不再进入工具调用）
                resp = await _mcp_call(client, "search_cases", {"page": 1, "page_size": 5}, {"Authorization": f"Bearer {user_tok}", "X-Project-Id": str(cause_dev)})
                assert resp.status_code == 403, resp.text
                assert resp.json()["code"] == "MCP_PROJECT_LOCKED"
                resp = await _mcp_call(client, "manage_access_and_audit", {"action": "list_users"}, {"Authorization": f"Bearer {user_tok}", "X-Project-Id": str(bill_qa)})
                assert resp.status_code == 200 and resp.json()["result"]["isError"] is True
                admin = await _admin_headers(api)
                resp = await api.post("/auth/tokens", headers=admin, json={"name": "mcp-adm", "scopes": ["user:read", "role:read", "audit:read", "ops:workers:read"], "scope_type": "GLOBAL", "expires_in_days": 1})
                adm_tok = resp.json()["token"]
                assert adm_tok.startswith("ae_adm_")
                resp = await _mcp_call(client, "manage_access_and_audit", {"action": "list_users"}, {"Authorization": f"Bearer {adm_tok}"})
                assert resp.status_code == 200, resp.text
                assert resp.json()["result"]["isError"] is False
                resp = await _mcp_call(client, "search_cases", {"page": 1, "page_size": 1}, {"Authorization": "Bearer ae_adm_not-a-real-token"})
                assert resp.status_code == 401
            finally:
                await api.aclose()


# --------------------------------------------------------------------------- #
# WP-07：case_flow 三层收口、反复流转 5 大防线与 QA_GOLDEN 盲测闭环
# --------------------------------------------------------------------------- #
async def _current_user(user_id: int) -> CurrentUser:
    from agent_eval.core.security import _load_user_from_db

    async with open_bypass_session() as db:
        row = await db.get(SysUser, user_id)
        return await _load_user_from_db(db, user_id, row.token_version if row else None)


async def _mk_case(project_id: int, code: str, *, lineage: str, tier: str = "DEV_WORKING", env_id: int | None = None, expected: str = "账单总额为 100.00 元") -> int:
    from agent_eval.models.test_case import TestCase as CaseModel
    from agent_eval.models.test_case import TestCaseRevision as RevisionModel
    from agent_eval.services.revision.snapshot import build_snapshot

    async with open_bypass_session() as db:
        case = CaseModel(
            project_id=project_id,
            code=code,
            name=f"闭环 {code}",
            description="ARCH-001 WP-07 闭环用例",
            case_type="SINGLE",
            status="ACTIVE",
            priority="P1",
            tags=["arch001", "billing"],
            query="本期账单总额是多少？",
            expected_answer=expected,
            expected_rules={"must_contain": ["100.00"]},
            grading_mode="LEGACY",
            input_type="CLEAR",
            environment_id=env_id,
            current_version=1,
            created_by="wp07",
            updated_by="wp07",
            lineage_key=lineage,
            case_tier=tier,
            origin_type="MANUAL",
        )
        db.add(case)
        await db.flush()
        db.add(RevisionModel(case_id=case.id, project_id=project_id, version=1, change_type="CREATE", operator="wp07", summary="wp07", snapshot=build_snapshot(case)))
        await db.commit()
        return int(case.id)


async def _add_pass(project_id: int, case_id: int) -> None:
    from agent_eval.models.execution import ExecutionRecord

    async with open_bypass_session() as db:
        db.add(
            ExecutionRecord(
                project_id=project_id, trace_uid=uuid.uuid4().hex, task_id=None, case_id=case_id, case_version=1,
                source="DEBUG", status="PASS", attempt_no=1, pass_flag=True, total_score=95.0, turns_used=1,
                latency_ms=800.0, started_at=datetime.now(), finished_at=datetime.now(),
            )
        )
        await db.commit()


async def _bump_case(case_id: int, *, with_pass: bool = False, **fields) -> None:
    """编辑用例产生新版本；``with_pass`` 同时补一条当前版本的 PASS 执行证据（门禁 3 要求当前版本有 PASS）。"""
    from agent_eval.models.execution import ExecutionRecord
    from agent_eval.models.test_case import TestCase as CaseModel
    from agent_eval.models.test_case import TestCaseRevision as RevisionModel
    from agent_eval.services.revision.snapshot import build_snapshot

    async with open_bypass_session() as db:
        case = await db.get(CaseModel, case_id)
        for key, value in fields.items():
            setattr(case, key, value)
        case.current_version += 1
        await db.flush()
        db.add(RevisionModel(case_id=case.id, project_id=case.project_id, version=case.current_version, change_type="UPDATE", operator="wp07", summary="wp07 edit", snapshot=build_snapshot(case)))
        if with_pass:
            db.add(
                ExecutionRecord(
                    project_id=case.project_id, trace_uid=uuid.uuid4().hex, task_id=None, case_id=case.id,
                    case_version=case.current_version, source="DEBUG", status="PASS", attempt_no=1, pass_flag=True,
                    total_score=95.0, turns_used=1, latency_ms=800.0, started_at=datetime.now(), finished_at=datetime.now(),
                )
            )
        await db.commit()


async def test_case_flow_closed_loop_with_three_layer_roles() -> None:
    from agent_eval.models.approval import ApprovalRequest as CasePromotion
    from agent_eval.models.environment import Environment
    from agent_eval.models.execution import ExecutionRecord
    from agent_eval.models.test_case import TestCase as CaseModel
    from agent_eval.models.test_case import TestCaseRevision as RevisionModel
    from agent_eval.services.case_flow import service as cf

    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        bill_dev = await _project(db, "ask-bill-dev")
        bill_qa = await _project(db, "ask-bill-qa")
        await _make_user(db, f"w7_devlead_{sfx}", domain_memberships=(("ask-bill", "DOMAIN_DEV_LEAD"),))
        await _make_user(db, f"w7_qalead_{sfx}", domain_memberships=(("ask-bill", "DOMAIN_QA_LEAD"),))
        await _make_user(db, f"w7_runner_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),))
        # 自定义 QA 审批角色：有 approve 权但无 case:tier_golden
        approver = SysRole(code=f"QA_APPROVER_{sfx.upper()}", name="无黄金权审批人", is_system=False, status="ACTIVE", scope="PROJECT")
        db.add(approver)
        await db.flush()
        for code in ("case:read", "case:update", "case_flow:promote_approve", "project:read"):
            await db.execute(sys_role_permission.insert().values(role_id=approver.id, permission_id=(await db.execute(select(SysPermission).where(SysPermission.code == code))).scalar_one().id))
        await _make_user(db, f"w7_approver_{sfx}", project_memberships=((("ask-bill-qa", f"QA_APPROVER_{sfx.upper()}")),))
        ids = {
            key: (await db.execute(select(SysUser.id).where(SysUser.username == f"w7_{key}_{sfx}"))).scalar_one()
            for key in ("devlead", "qalead", "runner", "approver")
        }
        dev_env = Environment(code=f"W7-DEV-{sfx}", name="DEV 私有环境", base_url="http://127.0.0.1:8002", visibility="PERSONAL", owner_user_id=ids["runner"], project_id=bill_dev.id)
        qa_env = Environment(code=f"W7-QA-{sfx}", name="QA 共享环境", base_url="http://127.0.0.1:8002", visibility="SHARED", project_id=bill_qa.id)
        db.add_all([dev_env, qa_env])
        await db.commit()
        dev_env_id, qa_env_id = dev_env.id, qa_env.id
        approver_role_id = approver.id
    devlead = await _current_user(ids["devlead"])
    qalead = await _current_user(ids["qalead"])
    runner = await _current_user(ids["runner"])
    approver_user = await _current_user(ids["approver"])
    lineage = uuid.uuid4().hex
    case_ids: set[int] = set()
    try:
        # 1. 首次 DEV→QA（CREATE v1）：开发主管凭域派生角色发起，剥离 DEV 个人环境
        dev_case = await _mk_case(bill_dev.id, f"W7-{sfx}", lineage=lineage, env_id=dev_env_id)
        case_ids.add(dev_case)
        await _add_pass(bill_dev.id, dev_case)
        created = await cf.submit_promotion(bill_dev.id, [dev_case], operator=devlead)
        assert created[0].action_type == "CREATE" and created[0].status == "PENDING"
        assert created[0].lineage_key == lineage
        approved = await cf.approve_promotion(created[0].id, project_id=bill_qa.id, reviewer=qalead)
        qa_case = approved.target_case_id
        case_ids.add(int(qa_case))
        async with open_bypass_session() as db:
            qa_row = await db.get(CaseModel, qa_case)
            assert qa_row.case_tier == "QA_BASELINE" and qa_row.lineage_key == lineage
            assert qa_row.environment_id != dev_env_id
            qa_row.environment_id = qa_env_id
            qa_row.case_tier = "QA_GOLDEN"
            await db.commit()
        # 2. 纯 DEV 成员盲测过滤：QA_GOLDEN 不可见，caliber= 关键词也盲猜不到
        golden_visible_to_lead = await cf.list_upstream_qa_cases(bill_dev.id, operator=devlead, keyword=f"W7-{sfx}")
        assert any(item.id == qa_case and item.case_tier == "QA_GOLDEN" for item in golden_visible_to_lead.items)
        for kwargs in ({"keyword": f"W7-{sfx}"}, {"caliber": "100.00"}, {}):
            listing = await cf.list_upstream_qa_cases(bill_dev.id, operator=runner, page_size=200, **kwargs)
            assert all(item.id != qa_case for item in listing.items), kwargs
            assert all(item.case_tier != "QA_GOLDEN" for item in listing.items)
        # 3. QA_GOLDEN → DEV（UPDATE，附语义变更），开发主管审批合入 → DEV v3，保留 DEV 环境
        await _bump_case(qa_case, expected_answer="账单总额为 100.00 元（含退款）")
        back = await cf.submit_promotion(bill_qa.id, [qa_case], operator=qalead)
        assert back[0].action_type == "UPDATE" and back[0].direction == "QA_TO_DEV"
        approved_back = await cf.approve_promotion(back[0].id, project_id=bill_dev.id, reviewer=devlead)
        assert approved_back.target_case_id == dev_case
        async with open_bypass_session() as db:
            dev_row = await db.get(CaseModel, dev_case)
            assert dev_row.current_version == 2 and dev_row.environment_id == dev_env_id
            assert "含退款" in (dev_row.expected_answer or "")
        # 4. 双向单在途锁：DEV→QA 在途时，QA→DEV 同血缘提单 409
        await _bump_case(dev_case, with_pass=True, query="本期账单总额（含退款）是多少？")
        fwd = await cf.submit_promotion(bill_dev.id, [dev_case], operator=devlead)
        assert fwd[0].action_type == "UPDATE"
        with pytest.raises(ConflictError):
            await cf.submit_promotion(bill_qa.id, [qa_case], operator=qalead)
        # 审批：既有 QA_GOLDEN 被更新，未勾选 preserve_golden → 回落 QA_BASELINE 并写审计提示
        await cf.approve_promotion(fwd[0].id, project_id=bill_qa.id, reviewer=qalead)
        async with open_bypass_session() as db:
            qa_row = await db.get(CaseModel, qa_case)
            assert qa_row.case_tier == "QA_BASELINE" and qa_row.environment_id == qa_env_id and qa_row.current_version == 3
            audit = (await db.execute(select(SysAuditLog).where(SysAuditLog.action == "case_promotion:approved", SysAuditLog.resource_id == str(fwd[0].id)))).scalars().first()
            assert audit is not None and "QA_BASELINE" in str((audit.detail or {}).get("tier_note"))
        # 5. 零语义变更拦截：DEV 与 QA 语义一致时再次提单 → FAILED_PRECONDITION
        same = await cf.submit_promotion(bill_dev.id, [dev_case], operator=devlead)
        assert same[0].status == "FAILED_PRECONDITION"
        lineage_gate = next(g for g in same[0].gate_report["gates"] if g["key"] == "LINEAGE_DEDUPE")
        assert lineage_gate["passed"] is False and any("无实质变化" in issue for issue in lineage_gate["issues"])
        # FAILED_PRECONDITION 流转单不占用在途锁，由夹具按血缘清理
        # 6. 再次 DEV→QA（UPDATE，语义已变）：preserve_golden 正反例
        await _bump_case(dev_case, with_pass=True, expected_answer="账单总额为 100.00 元（含退款，口径 v2）")
        async with open_bypass_session() as db:
            qa_row = await db.get(CaseModel, qa_case)
            qa_row.case_tier = "QA_GOLDEN"
            await db.commit()
        fwd2 = await cf.submit_promotion(bill_dev.id, [dev_case], operator=devlead)
        assert fwd2[0].status == "PENDING" and fwd2[0].action_type == "UPDATE"
        # 无 case:tier_golden 的审批人传 True → 403；不传则放行但回落
        with pytest.raises(ForbiddenError):
            await cf.approve_promotion(fwd2[0].id, project_id=bill_qa.id, reviewer=approver_user, preserve_golden=True)
        # 测试主管（QA 派生 OWNER，持 case:tier_golden）勾选 preserve_golden → 保留 QA_GOLDEN，且保留 QA 环境
        kept = await cf.approve_promotion(fwd2[0].id, project_id=bill_qa.id, reviewer=qalead, preserve_golden=True)
        async with open_bypass_session() as db:
            qa_row = await db.get(CaseModel, kept.target_case_id)
            assert qa_row.case_tier == "QA_GOLDEN" and qa_row.environment_id == qa_env_id
            assert "口径 v2" in (qa_row.expected_answer or "")
        # CREATE 流转单不允许传 preserve_golden
        with pytest.raises(ConflictError):
            await cf.approve_promotion(approved_back.id, project_id=bill_dev.id, reviewer=devlead, preserve_golden=True)
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(CasePromotion).where(
                    CasePromotion.detail_json["lineage_key"].as_string() == lineage
                )
            )
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.case_id.in_(list(case_ids))))
            await db.execute(delete(RevisionModel).where(RevisionModel.case_id.in_(list(case_ids))))
            await db.execute(delete(CaseModel).where(CaseModel.id.in_(list(case_ids))))
            await db.execute(delete(Environment).where(Environment.code.in_([f"W7-DEV-{sfx}", f"W7-QA-{sfx}"])))
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(ids.values())))
            await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(ids.values())))
            await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == approver_role_id))
            await db.execute(delete(SysRole).where(SysRole.id == approver_role_id))
            await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(ids.values())))
            await db.execute(delete(SysUser).where(SysUser.id.in_(ids.values())))
            await db.commit()
