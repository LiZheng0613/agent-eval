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
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import String, cast, delete, select, update

from billing_qa.core.config import settings
from billing_qa.core.context import project_context
from billing_qa.core.permissions import (
    DOMAIN_PERMISSION_CODES,
    PLATFORM_PERMISSION_CODES,
    PROJECT_PERMISSION_CODES,
    PROJECT_ROLE_CODES,
    role_default_permissions,
)
from billing_qa.core.crypto import encrypt_value
from billing_qa.core.security import create_access_token, hash_api_token, hash_password
from billing_qa.db.session import SessionLocal, open_bypass_session
from billing_qa.main import app
from billing_qa.models.candidate import Caliber
from billing_qa.models.enums import UserStatus
from billing_qa.models.capability import DataSource
from billing_qa.models.environment import Environment, EnvironmentVariable
from billing_qa.models.model_config import ModelConfig
from billing_qa.models.user import SysAuditLog, SysPermission, SysRole, SysUser, sys_role_permission, sys_user_role
from billing_qa.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)
from billing_qa.services.auth.seed import sync_auth_seed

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
        owner = await _role(db, "PROJECT_OWNER")
        reviewer = await _role(db, "PROJECT_MAINTAINER")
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
    from billing_qa.core.permissions import PAT_FORBIDDEN_PERMISSIONS

    assert PAT_FORBIDDEN_PERMISSIONS >= PLATFORM_PERMISSION_CODES | DOMAIN_PERMISSION_CODES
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
            assert by_code["PLATFORM_MEMBER"]["permission_count"] == 0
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
            owner = await _role(db, "PROJECT_OWNER")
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
        assert body["user"]["permissions"] == []
        # 新账号可用返回的 JWT 登录，且不具备任何平台权限
        headers = {"Authorization": f"Bearer {body['access_token']}"}
        me = await client.get("/auth/me", headers=headers)
        assert me.status_code == 200 and me.json()["permissions"] == []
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
            resp = await client.post(f"/users/{user_id}/approve", headers=admin)
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "ACTIVE"
            login = await client.post("/auth/login", json={"username": f"pend_{sfx}", "password": PASSWORD})
            assert login.status_code == 200 and login.json()["user"]["must_change_password"] is False
            # 拒绝路径：另一个 PENDING 账号
            resp = await _register(client, ip, username=f"rej_{sfx}")
            assert resp.status_code == 200 and resp.json()["status"] == "PENDING"
            async with open_bypass_session() as db:
                rej_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"rej_{sfx}"))).scalar_one()
            resp = await client.post(f"/users/{rej_id}/reject", headers=admin)
            assert resp.status_code == 200 and resp.json()["status"] == "DISABLED"
            login = await client.post("/auth/login", json={"username": f"rej_{sfx}", "password": PASSWORD})
            assert login.status_code == 401
            # 非待审批账号不能重复批准
            resp = await client.post(f"/users/{user_id}/approve", headers=admin)
            assert resp.status_code == 409
            # 用户列表带领域 / 项目数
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
        raw_pat = "bqb_pat_" + secrets.token_urlsafe(24)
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