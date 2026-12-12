"""深度审计 Batch A · WP-02 回归（AUDIT-007 ~ 018）。

- AUDIT-007：内置角色权限清空被禁止；运行时算权严格按 sys_role_permission（fail-closed），
  不再回退代码默认权限；零权限行的内置角色由种子自动补种。
- AUDIT-008：PROJECT 令牌单项目锁定对 ``/workspaces/projects/{id}/...`` 路径参数生效。
- AUDIT-009：最后一名 DOMAIN_OWNER / PROJECT_OWNER 判定带 ``FOR UPDATE`` 行锁。
- AUDIT-010：``safe_client_kwargs`` 强制 ``trust_env=False``；守卫传输把已校验 IP 固定到 TCP
  连接（Host / SNI 保留原主机），重绑定到内网的二次解析被拦截；适配器不再永久缓存校验。
- AUDIT-011：ASSET 审批执行与审批单终态同事务原子提交。
- AUDIT-012：``credential_patch`` 仅允许凭据键；占位符 / 无关 patch 不激活缺密资产。
- AUDIT-013：USER_REGISTRATION 审批复核账号状态；直改状态同事务完结在途单。
- AUDIT-014：CASE_* 置 STALE 使用条件更新，不覆盖并发终态。
- AUDIT-015：ENV_SHARE_IN_PROJECT 指纹含归属，归属易主后不可再批准。
- AUDIT-017：环境 Basic 凭据只发给同源 pre_hook 或显式 use_env_basic。
- AUDIT-018：body_template 敏感字面量进脱敏全集、读取掩码、保存时 *** 不覆盖原值。
"""

from __future__ import annotations

import asyncio
import socket
import uuid
from typing import Any

import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import delete, select
from sqlalchemy import event as sa_event
from test_deep_audit_batch_a_wp01 import _UNCLEAR_SNAPSHOT, _grade
from test_rbac_and_onboarding import PASSWORD, _current_user, _login, _make_user, _project, _role

from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.crypto import decrypt_value, encrypt_value
from agent_eval.core.exceptions import ConflictError, ValidationError
from agent_eval.core.net_guard import (
    GuardedAsyncTransport,
    PinnedAsyncHTTPTransport,
    SSRFBlockedError,
    resolve_pinned_target,
    safe_client_kwargs,
    safe_request_kwargs,
    same_origin,
)
from agent_eval.core.project_scope import (
    _role_permissions,
    compute_domain_permissions,
    compute_project_permissions,
)
from agent_eval.core.rbac_hierarchy import count_domain_owners
from agent_eval.core.security import hash_password
from agent_eval.db.session import engine, open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import Caliber
from agent_eval.models.environment import Environment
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
)
from agent_eval.schemas.approval import ApprovalDecisionRequest
from agent_eval.schemas.case import AnswerEnvelope, ResponseContract
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.approvals.handlers import handler_for
from agent_eval.services.approvals.handlers.base import ReviewAction
from agent_eval.services.asset_collaboration import (
    CALIBER_SPEC,
    MODEL_SPEC,
    _apply_credential_patch,
)
from agent_eval.services.auth.seed import sync_auth_seed
from agent_eval.services.auth.service import update_user
from agent_eval.services.telemetry.secret_scope import collect_environment_secret_values

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]
BASE = "http://t/api/v1"
DEV_CODE = "ask-bill-dev"
QA_CODE = "ask-bill-qa"


async def _admin() -> CurrentUser:
    async with open_bypass_session() as db:
        admin_id = (await db.execute(select(SysUser.id).where(SysUser.username == "admin"))).scalar_one()
    return await _current_user(int(admin_id))


async def _admin_headers(client: httpx.AsyncClient) -> dict:
    from agent_eval.core.config import settings

    resp = await client.post(
        "/auth/login", json={"username": settings.admin_username, "password": settings.admin_password}
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _project_info(code: str) -> ProjectInfo:
    async with open_bypass_session() as db:
        row = await _project(db, code)
    return ProjectInfo(id=int(row.id), code=row.code, stage=row.stage, domain_id=int(row.domain_id))


async def _user_id(username: str) -> int:
    async with open_bypass_session() as db:
        return int((await db.execute(select(SysUser.id).where(SysUser.username == username))).scalar_one())


async def _pending_user(username: str) -> int:
    async with open_bypass_session() as db:
        member_role = await _role(db, "PLATFORM_MEMBER")
        user = SysUser(
            username=username,
            username_lower=username,
            display_name=username,
            email=f"{username}@example.com",
            password_hash=hash_password(PASSWORD),
            status="PENDING",
            must_change_password=True,
            token_version=1,
        )
        db.add(user)
        await db.flush()
        await db.execute(sys_user_role.insert().values(user_id=user.id, role_id=member_role.id))
        await db.commit()
        return int(user.id)


async def _drop_users(ids: list[int]) -> None:
    async with open_bypass_session() as db:
        if ids:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.resource_id.in_(ids)))
            await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(ids)))
            await db.execute(delete(SysAuditLog).where(SysAuditLog.resource_id.in_([str(i) for i in ids])))
            await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id.in_(ids)))
            await db.execute(delete(SysUser).where(SysUser.id.in_(ids)))
        await db.commit()


# --------------------------------------------------------------------------- #
# AUDIT-007
# --------------------------------------------------------------------------- #
async def test_audit007_builtin_role_cannot_be_emptied_and_runtime_is_fail_closed(monkeypatch) -> None:
    from agent_eval.core.asset_scope import _role_permission_codes
    from agent_eval.core.permissions import BuiltinRole
    from agent_eval.services.auth import seed as seed_module

    sfx = uuid.uuid4().hex[:6]
    custom_code = f"EMPTY_OK_{sfx.upper()}"
    repair_code = f"REPAIR_{sfx.upper()}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        admin = await _admin_headers(client)
        async with open_bypass_session() as db:
            runner_role = await _role(db, "PROJECT_RUNNER")
            owner_role = await _role(db, "PROJECT_OWNER")
            custom = SysRole(code=custom_code, name="可清空自定义角色", is_system=False, status="ACTIVE", scope="PROJECT")
            repair = SysRole(code=repair_code, name="待补种内置角色", is_system=True, status="ACTIVE", scope="PROJECT")
            db.add_all([custom, repair])
            await db.flush()
            runner_id, owner_id, custom_id, repair_id = runner_role.id, owner_role.id, custom.id, repair.id
            perm_case_read = (await db.execute(select(SysPermission.id).where(SysPermission.code == "case:read"))).scalar_one()
            await db.execute(sys_role_permission.insert().values(role_id=custom_id, permission_id=perm_case_read))
            await db.commit()
        try:
            # 1) 内置角色清空权限 → 409；自定义角色允许清空 → 200
            resp = await client.put(f"/roles/{runner_id}/permissions", headers=admin, json={"permission_codes": []})
            assert resp.status_code == 409, resp.text
            resp = await client.put(f"/roles/{custom_id}/permissions", headers=admin, json={"permission_codes": []})
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert not (await db.execute(select(sys_role_permission).where(sys_role_permission.c.role_id == custom_id))).first()
                # 2) 运行时算权 fail-closed：无权限行的角色即使编码是内置角色也不回退默认权限
                assert await _role_permissions(db, custom_id, "PROJECT_OWNER") == frozenset()
                assert await _role_permission_codes(db, custom_id, "DOMAIN_OWNER") == frozenset()
                real_runner = await _role_permissions(db, runner_id, "PROJECT_RUNNER")
                db_rows = frozenset(
                    (
                        await db.execute(
                            select(SysPermission.code).join(
                                sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id
                            ).where(sys_role_permission.c.role_id == runner_id)
                        )
                    ).scalars().all()
                )
                assert real_runner and real_runner == db_rows
                assert "case:create" in real_runner
                assert await _role_permissions(db, owner_id, "anything") == frozenset(
                    (
                        await db.execute(
                            select(SysPermission.code).join(
                                sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id
                            ).where(sys_role_permission.c.role_id == owner_id)
                        )
                    ).scalars().all()
                )
                # 3) 种子修复：零权限行的（可编辑）内置角色自动补种默认权限
                monkeypatch.setattr(
                    seed_module,
                    "BUILTIN_ROLES",
                    (*seed_module.BUILTIN_ROLES, BuiltinRole(code=repair_code, name="待补种", description="", data_scope="SELF", is_system=True, permissions=frozenset({"case:read", "project:read"}), scope="PROJECT")),
                )
                await sync_auth_seed(db)
                seeded = await _role_permissions(db, repair_id, repair_code)
                assert seeded == frozenset({"case:read", "project:read"})
                # 删除一行后运行时严格按库计算（绝不 fail-open 回全量）
                await db.execute(
                    delete(sys_role_permission).where(
                        sys_role_permission.c.role_id == repair_id,
                        sys_role_permission.c.permission_id == perm_case_read,
                    )
                )
                await db.commit()
                assert await _role_permissions(db, repair_id, repair_code) == frozenset({"project:read"})
                await sync_auth_seed(db)
                assert await _role_permissions(db, repair_id, repair_code) == frozenset({"project:read"})
        finally:
            async with open_bypass_session() as db:
                for role_id in (custom_id, repair_id):
                    await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == role_id))
                await db.execute(delete(SysRole).where(SysRole.code.in_([custom_code, repair_code])))
                await db.commit()


async def test_audit007_compute_permissions_follow_db_rows_exactly() -> None:
    """成员的 project / domain 权限与其角色在 sys_role_permission 中的实际行严格一致。"""
    sfx = uuid.uuid4().hex[:6]
    username = f"audit007_{sfx}"
    dom_code, proj_code = f"audit007-dom-{sfx}", f"audit007-prj-{sfx}"
    async with open_bypass_session() as db:
        domain = AgentDomain(code=dom_code, name="AUDIT007 域", is_active=True)
        db.add(domain)
        await db.flush()
        project = Project(domain_id=domain.id, code=proj_code, name="AUDIT007 项目", stage="DEV", is_active=True)
        db.add(project)
        await db.flush()
        viewer = await _role(db, "PROJECT_VIEWER")
        owner = await _role(db, "DOMAIN_OWNER")
        # 让临时域派生到 PROJECT_VIEWER（dev_role_id）
        owner.dev_role_id = viewer.id
        owner.qa_role_id = viewer.id
        member_role = await _role(db, "PLATFORM_MEMBER")
        user = SysUser(
            username=username,
            username_lower=username,
            display_name=username,
            email=f"{username}@example.com",
            password_hash=hash_password(PASSWORD),
            status="ACTIVE",
            must_change_password=False,
            token_version=1,
        )
        db.add(user)
        await db.flush()
        await db.execute(sys_user_role.insert().values(user_id=user.id, role_id=member_role.id))
        db.add(DomainMember(domain_id=domain.id, user_id=user.id, role_id=owner.id))
        db.add(ProjectMember(project_id=project.id, user_id=user.id, role_id=viewer.id))
        await db.commit()
        user_id, project_id, domain_id = int(user.id), int(project.id), int(domain.id)
        viewer_db = frozenset(
            (
                await db.execute(
                    select(SysPermission.code).join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id).where(sys_role_permission.c.role_id == viewer.id)
                )
            ).scalars().all()
        )
        owner_db = frozenset(
            (
                await db.execute(
                    select(SysPermission.code).join(sys_role_permission, sys_role_permission.c.permission_id == SysPermission.id).where(sys_role_permission.c.role_id == owner.id)
                )
            ).scalars().all()
        )
    try:
        current = await _current_user(user_id)
        async with open_bypass_session() as db:
            project_row = await db.get(Project, project_id)
            perms, _ = await compute_project_permissions(db, current, project_row)
            expected_project = frozenset(viewer_db) | {"project:read"}
            assert perms == expected_project
            dom_perms = await compute_domain_permissions(db, current, domain_id)
            assert dom_perms == frozenset(p for p in owner_db if p.startswith("domain:"))
    finally:
        async with open_bypass_session() as db:
            owner = await _role(db, "DOMAIN_OWNER")
            await sync_auth_seed(db, force_reset_builtin_roles=True)
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
            await db.execute(delete(DomainMember).where(DomainMember.user_id == user_id))
            await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id == user_id))
            await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.execute(delete(Project).where(Project.id == project_id))
            await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
            await db.commit()


# --------------------------------------------------------------------------- #
# AUDIT-008
# --------------------------------------------------------------------------- #
async def test_audit008_project_pat_lock_applies_to_path_project_endpoints() -> None:
    sfx = uuid.uuid4().hex[:6]
    username = f"audit008_{sfx}"
    async with open_bypass_session() as db:
        dev = await _project(db, DEV_CODE)
        qa = await _project(db, QA_CODE)
        await _make_user(db, username, project_memberships=((DEV_CODE, "PROJECT_RUNNER"), (QA_CODE, "PROJECT_RUNNER")))
        await db.commit()
        dev_id, qa_id = dev.id, qa.id
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            _, user_h = await _login(client, username)
            resp = await client.post(
                "/auth/tokens",
                headers=user_h,
                json={"name": "locked-a", "scopes": ["project:read"], "scope_type": "PROJECT", "project_id": dev_id, "expires_in_days": 30},
            )
            assert resp.status_code == 201, resp.text
            pat = {"Authorization": f"Bearer {resp.json()['token']}"}
            # 锁定项目 A：可访问 A 的成员 / 候选成员
            assert (await client.get(f"/workspaces/projects/{dev_id}/members", headers={**pat, "X-Project-Id": str(dev_id)})).status_code == 200
            assert (await client.get(f"/workspaces/projects/{dev_id}/user-options", headers={**pat, "X-Project-Id": str(dev_id)})).status_code == 200
            # 用户同时是 B 成员，但令牌锁定 A：路径参数指向 B 一律 403（即使头指向 A）
            for path in ("members", "user-options"):
                resp = await client.get(f"/workspaces/projects/{qa_id}/{path}", headers={**pat, "X-Project-Id": str(dev_id)})
                assert resp.status_code == 403, (path, resp.text)
                resp = await client.get(f"/workspaces/projects/{qa_id}/{path}", headers={**pat, "X-Project-Id": str(qa_id)})
                assert resp.status_code == 403, (path, resp.text)
            resp = await client.patch(f"/workspaces/projects/{qa_id}", headers={**pat, "X-Project-Id": str(dev_id)}, json={"name": "x"})
            assert resp.status_code == 403, resp.text
    finally:
        await _drop_users([await _user_id(username)])


# --------------------------------------------------------------------------- #
# AUDIT-009
# --------------------------------------------------------------------------- #
async def test_audit009_last_owner_protection_takes_row_locks() -> None:
    sfx = uuid.uuid4().hex[:6]
    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(str(statement).split()))

    sa_event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        async with open_bypass_session() as db:
            domain = AgentDomain(code=f"audit009-dom-{sfx}", name="AUDIT009 域", is_active=True)
            db.add(domain)
            await db.flush()
            project = Project(domain_id=domain.id, code=f"audit009-prj-{sfx}", name="AUDIT009 项目", stage="DEV", is_active=True)
            db.add(project)
            await db.flush()
            owner = await _role(db, "DOMAIN_OWNER")
            proj_owner = await _role(db, "PROJECT_OWNER")
            member_role = await _role(db, "PLATFORM_MEMBER")
            ids: list[int] = []
            for index in range(2):
                name = f"audit009_{index}_{sfx}"
                user = SysUser(
                    username=name,
                    username_lower=name,
                    display_name=name,
                    email=f"{name}@example.com",
                    password_hash=hash_password(PASSWORD),
                    status="ACTIVE",
                    must_change_password=False,
                    token_version=1,
                )
                db.add(user)
                await db.flush()
                ids.append(int(user.id))
                await db.execute(sys_user_role.insert().values(user_id=user.id, role_id=member_role.id))
                db.add(DomainMember(domain_id=domain.id, user_id=user.id, role_id=owner.id))
                db.add(ProjectMember(project_id=project.id, user_id=user.id, role_id=proj_owner.id))
            await db.commit()
            domain_id, project_id = int(domain.id), int(project.id)
        try:
            async with open_bypass_session() as db:
                statements.clear()
                assert await count_domain_owners(db, domain_id, for_update=True) == 2
                assert any("FOR UPDATE" in item and "agent_domain" in item for item in statements), statements
                assert any("FOR UPDATE" in item and "domain_member" in item for item in statements), statements
                statements.clear()
                assert await count_domain_owners(db, domain_id) == 2
                assert not any("FOR UPDATE" in item for item in statements)
            from agent_eval.api.v1.workspaces import _count_owners

            async with open_bypass_session() as db:
                statements.clear()
                assert await _count_owners(db, project_id, for_update=True) == 2
                assert any("FOR UPDATE" in item and "project_member" in item for item in statements), statements
                assert any("FOR UPDATE" in item and "FROM project" in item for item in statements), statements
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(ProjectMember).where(ProjectMember.project_id == project_id))
                await db.execute(delete(DomainMember).where(DomainMember.domain_id == domain_id))
                await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id.in_(ids)))
                await db.execute(delete(SysUser).where(SysUser.id.in_(ids)))
                await db.execute(delete(Project).where(Project.id == project_id))
                await db.execute(delete(AgentDomain).where(AgentDomain.id == domain_id))
                await db.commit()
    finally:
        sa_event.remove(engine.sync_engine, "before_cursor_execute", _capture)


# --------------------------------------------------------------------------- #
# AUDIT-010
# --------------------------------------------------------------------------- #
def _fake_getaddrinfo(monkeypatch: pytest.MonkeyPatch, addresses: list[str]) -> list[str]:
    """替换事件循环的 getaddrinfo；返回调用记录列表（可断言是否发生二次解析）。"""
    import asyncio

    calls: list[str] = []

    async def fake_getaddrinfo(host, port, *args: Any, **kwargs: Any):
        calls.append(str(host))
        family = socket.AF_INET6 if ":" in addresses[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port)) for address in addresses]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_getaddrinfo)
    return calls


def _make_getaddrinfo(addresses: list[str]):
    async def fake_getaddrinfo(host, port, *args: Any, **kwargs: Any):
        family = socket.AF_INET6 if ":" in addresses[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port)) for address in addresses]

    return fake_getaddrinfo


def test_audit010_safe_client_kwargs_disable_trust_env_and_guard_transport() -> None:
    kwargs = safe_client_kwargs(timeout=5.0)
    assert kwargs["trust_env"] is False
    assert kwargs["follow_redirects"] is False
    assert isinstance(kwargs["transport"], GuardedAsyncTransport)
    # 调用方显式传入自定义 transport（测试 MockTransport）时不得被覆盖；trust_env 仍强制关闭
    mock = httpx.MockTransport(lambda request: httpx.Response(200))
    kwargs = safe_client_kwargs(transport=mock, trust_env=True)
    assert kwargs["transport"] is mock and kwargs["trust_env"] is False
    # 请求级参数不含 transport / trust_env（它们只能用于构造客户端）
    request_kwargs = safe_request_kwargs(timeout=1.0)
    assert request_kwargs == {"follow_redirects": False, "timeout": 1.0}
    # verify / limits 透传给内置传输
    kwargs = safe_client_kwargs(verify=False, limits=httpx.Limits(max_connections=3))
    guarded = kwargs["transport"]
    assert guarded._kwargs["verify"] is False and guarded._kwargs["limits"].max_connections == 3


def test_audit010_same_origin_normalizes_scheme_host_port() -> None:
    assert same_origin("http://127.0.0.1:8002", "http://127.0.0.1:8002/api/v1/conversation") is True
    assert same_origin("https://sso.partner.com", "https://sso.partner.com:443/token") is True
    assert same_origin("http://127.0.0.1:8002", "https://127.0.0.1:8002") is False
    assert same_origin("http://127.0.0.1:8002", "http://sms-tool.corp.com") is False
    assert same_origin("http://127.0.0.1:8002", "not a url") is False


@pytest.mark.asyncio
async def test_audit010_pinned_transport_pins_ip_and_keeps_host_and_sni(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_getaddrinfo(monkeypatch, ["93.184.216.34"])
    target = await resolve_pinned_target("https://api.example.com/v1/chat")
    assert target.pinned_ip == "93.184.216.34" and target.addresses == ("93.184.216.34",)
    assert target.host == "api.example.com" and target.port == 443

    captured: list[httpx.Request] = []

    async def fake_handle(self, request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_handle)
    transport = PinnedAsyncHTTPTransport(target)
    request = httpx.Request("POST", "https://api.example.com/v1/chat", json={"a": 1})
    response = await transport.handle_async_request(request)
    assert response.status_code == 200
    forwarded = captured[0]
    # TCP 连接目标固定为已校验 IP；Host 头与 TLS SNI 保留原始主机名
    assert forwarded.url.host == "93.184.216.34" and (forwarded.url.port or 443) == 443
    assert forwarded.url.path == "/v1/chat"
    assert forwarded.headers["Host"] == "api.example.com"
    assert forwarded.extensions["sni_hostname"] == "api.example.com"
    # 非绑定主机一律拒绝
    with pytest.raises(SSRFBlockedError):
        await transport.handle_async_request(httpx.Request("GET", "https://evil.example.com/"))
    await transport.aclose()


@pytest.mark.asyncio
async def test_audit010_guarded_transport_blocks_rebinding_to_private_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.core import net_guard
    from agent_eval.core.config import settings

    # 测试基座默认放行回环网段；本测试必须显式关闭放行以验证拦截
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "")
    monkeypatch.setattr(settings, "ssrf_allowlist_hosts", "")
    monkeypatch.setattr(net_guard, "PIN_TTL_SECONDS", 0.0)
    calls = _fake_getaddrinfo(monkeypatch, ["93.184.216.34"])
    captured: list[httpx.Request] = []

    async def fake_handle(self, request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_handle)
    guarded = GuardedAsyncTransport()
    # 首次解析为公网 IP：放行并固定 IP
    await guarded.handle_async_request(httpx.Request("GET", "http://rebind.example.com/first"))
    assert captured[-1].url.host == "93.184.216.34"
    # 攻击者把 DNS 重绑定到回环 / 元数据地址：缓存已过期，二次校验必须拦截
    calls.clear()
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _make_getaddrinfo(["127.0.0.1"]))
    with pytest.raises(SSRFBlockedError):
        await guarded.handle_async_request(httpx.Request("GET", "http://rebind.example.com/second"))
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _make_getaddrinfo(["169.254.169.254"]))
    with pytest.raises(SSRFBlockedError):
        await guarded.handle_async_request(httpx.Request("GET", "http://rebind.example.com/third"))
    assert len(captured) == 1
    # TTL 内复用已校验 IP：不再二次解析，也不会被重绑定影响
    monkeypatch.setattr(net_guard, "PIN_TTL_SECONDS", 60.0)
    calls = _fake_getaddrinfo(monkeypatch, ["93.184.216.34"])
    await guarded.handle_async_request(httpx.Request("GET", "http://pinned.example.com/x"))
    assert captured[-1].url.host == "93.184.216.34"
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _make_getaddrinfo(["10.0.0.1"]))
    await guarded.handle_async_request(httpx.Request("GET", "http://pinned.example.com/y"))
    assert captured[-1].url.host == "93.184.216.34"
    assert len(calls) == 1, "TTL 内不应再次解析 DNS"
    guarded.clear_cache()
    with pytest.raises(SSRFBlockedError):
        await guarded.handle_async_request(httpx.Request("GET", "http://pinned.example.com/z"))
    await guarded.aclose()


@pytest.mark.asyncio
async def test_audit010_adapter_revalidates_dns_every_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.core.config import settings
    from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter

    def _ctx(base_url: str) -> EnvContext:
        return EnvContext(
            id=1,
            base_url=base_url,
            health_path="/health",
            api_method="POST",
            api_path="/api/chat",
            headers_template=None,
            body_template=None,
            is_stream=False,
            extractors=None,
            pre_hook=None,
            timeout_seconds=10.0,
            verify_ssl=True,
        )

    import asyncio

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _make_getaddrinfo(["93.184.216.34"]))
    monkeypatch.setattr(settings, "ssrf_allowlist_cidrs", "")
    monkeypatch.setattr(settings, "ssrf_allowlist_hosts", "")
    adapter = TargetApiAdapter(_ctx("http://target.example.com"))
    await adapter.ensure_target_allowed()
    assert adapter._target_checked is True
    # 旧实现此处会因永久缓存直接放行；现在必须重新校验并拦截重绑定
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _make_getaddrinfo(["192.168.1.10"]))
    with pytest.raises(SSRFBlockedError):
        await adapter.ensure_target_allowed()
    client = adapter._client()
    assert isinstance(client._transport, GuardedAsyncTransport)
    await client.aclose()


# --------------------------------------------------------------------------- #
# AUDIT-011 / AUDIT-012
# --------------------------------------------------------------------------- #
async def _publish_flow(resource_type: str, resource_id: int, **payload: Any):
    admin = await _admin()
    dev_info = await _project_info(DEV_CODE)
    svc = ApprovalService()
    rows = await svc.submit(
        kind="ASSET_PUBLISH",
        payload={"resource_type": resource_type, "resource_id": resource_id, **payload},
        user=admin,
        project=dev_info,
    )
    return svc, int(rows[0].id), admin


async def _qa_lead_reviewer() -> CurrentUser:
    """ask-bill 域 QA 负责人：持 domain:asset_write，且不是提单人（可审批 ASSET_PUBLISH）。"""
    return await _current_user(await _user_id("bill_qa_lead"))


async def test_audit011_asset_publish_commits_atomically_with_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    sfx = uuid.uuid4().hex[:8]
    key = f"AUDIT011-CAL-{sfx}"
    async with open_bypass_session() as db:
        dev = await _project(db, DEV_CODE)
        source = Caliber(key=key, name="AUDIT011 口径", definition="v1", project_id=dev.id, domain_id=None)
        db.add(source)
        await db.commit()
        source_id, domain_id = int(source.id), int(dev.domain_id)
    svc = ApprovalService()
    try:
        # 第一次：模拟 handler.execute 之后、落终态前抛异常 → 资产与审批单一同回滚
        _, approval_id, _admin_user = await _publish_flow("caliber", source_id)
        reviewer = await _qa_lead_reviewer()
        original_audit = ApprovalService._audit
        exploded = {"done": False}

        async def exploding_audit(self, session, row, user, action, **kwargs):
            if action == "approval.approved" and not exploded["done"]:
                exploded["done"] = True
                raise RuntimeError("simulated crash before terminal state")
            return await original_audit(self, session, row, user, action, **kwargs)

        monkeypatch.setattr(ApprovalService, "_audit", exploding_audit)
        with pytest.raises(RuntimeError):
            await svc.approve(approval_id, user=reviewer)
        monkeypatch.setattr(ApprovalService, "_audit", original_audit)
        async with open_bypass_session() as db:
            assert (await db.get(ApprovalRequest, approval_id)).status == "PENDING"
            assert (
                await db.scalar(select(Caliber.id).where(Caliber.key == key, Caliber.project_id.is_(None), Caliber.domain_id == domain_id))
            ) is None, "资产不得在审批单终态之前提前持久化"
        # 第二次：正常审批通过 → 资产与审批单在同一事务内一起落库
        result = await svc.approve(approval_id, user=reviewer)
        assert result["status"] == "APPROVED"
        async with open_bypass_session() as db:
            assert (await db.get(ApprovalRequest, approval_id)).status == "APPROVED"
            assert (
                await db.scalar(select(Caliber.id).where(Caliber.key == key, Caliber.project_id.is_(None), Caliber.domain_id == domain_id))
            ) is not None
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.resource_id == source_id))
            await db.execute(delete(Caliber).where(Caliber.key == key))
            await db.commit()


async def test_audit012_credential_patch_whitelist_and_activation() -> None:
    sfx = uuid.uuid4().hex[:8]
    code = f"audit012-model-{sfx}"
    async with open_bypass_session() as db:
        dev = await _project(db, DEV_CODE)
        source = ModelConfig(
            code=code,
            name="源模型",
            role="JUDGE",
            model_name="gpt-4o-mini",
            base_url="https://api.example.com/v1",
            api_key_encrypted=encrypt_value(f"SRC-{sfx}"),
            project_id=dev.id,
            domain_id=None,
        )
        # 目标共享模型：缺密 + 停用
        target = ModelConfig(
            code=code,
            name="目标共享模型",
            role="JUDGE",
            model_name="gpt-4o-mini",
            base_url="https://api.example.com/v1",
            api_key_encrypted=None,
            project_id=None,
            domain_id=dev.domain_id,
            is_active=False,
        )
        db.add_all([source, target])
        await db.commit()
        source_id, target_id = int(source.id), int(target.id)
    svc = ApprovalService()
    try:
        admin = await _admin()
        # schema 层：非凭据字段直接 422
        with pytest.raises(PydanticValidationError):
            ApprovalDecisionRequest(credential_patch={"base_url": "http://127.0.0.1:8000"})
        with pytest.raises(PydanticValidationError):
            ApprovalDecisionRequest(credential_patch={"code": "hijack", "api_key": "x"})
        # service 层：Caliber 不允许任何凭据键
        with pytest.raises(ValidationError):
            _apply_credential_patch({}, CALIBER_SPEC, {"api_key": "x"})
        with pytest.raises(ValidationError):
            _apply_credential_patch({}, MODEL_SPEC, {"base_url": "http://127.0.0.1:8000"})

        _, approval_id, _ = await _publish_flow("model_config", source_id, overwrite_existing=True)
        reviewer = await _qa_lead_reviewer()
        with pytest.raises(ValidationError):
            await svc.approve(
                approval_id,
                user=reviewer,
                action=ReviewAction(overwrite_existing=True, credential_patch={"base_url": "http://127.0.0.1:8000"}),
            )
        async with open_bypass_session() as db:
            row = await db.get(ModelConfig, target_id)
            assert row.base_url == "https://api.example.com/v1" and row.is_active is False
            assert (await db.get(ApprovalRequest, approval_id)).status == "PENDING"
        # 占位符 patch：不覆盖、不激活
        await svc.approve(
            approval_id,
            user=reviewer,
            action=ReviewAction(overwrite_existing=True, credential_patch={"api_key": "***"}),
        )
        async with open_bypass_session() as db:
            row = await db.get(ModelConfig, target_id)
            assert row.is_active is False and not row.api_key_encrypted
            assert (await db.get(ApprovalRequest, approval_id)).status == "APPROVED"
        # 真实补密：仅此时才重新启用，且密文来自 patch
        rows = await svc.submit(
            kind="ASSET_PUBLISH",
            payload={"resource_type": "model_config", "resource_id": source_id, "overwrite_existing": True},
            user=admin,
            project=await _project_info(DEV_CODE),
        )
        await svc.approve(
            int(rows[0].id),
            user=reviewer,
            action=ReviewAction(overwrite_existing=True, credential_patch={"api_key": f"NEW-{sfx}"}),
        )
        async with open_bypass_session() as db:
            row = await db.get(ModelConfig, target_id)
            assert row.is_active is True
            assert decrypt_value(row.api_key_encrypted) == f"NEW-{sfx}"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.resource_id == source_id))
            await db.execute(delete(ModelConfig).where(ModelConfig.code == code))
            await db.commit()


# --------------------------------------------------------------------------- #
# AUDIT-013
# --------------------------------------------------------------------------- #
async def test_audit013_user_registration_rechecks_status_and_direct_update_completes() -> None:
    sfx = uuid.uuid4().hex[:6]
    user_ids: list[int] = []
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            admin_headers = await _admin_headers(client)
            admin = await _admin()
            svc = ApprovalService()
            # 场景 A：直改 ACTIVE 后再点「拒绝」→ 409，账号保持启用，在途单已自动 APPROVED
            uid = await _pending_user(f"audit013a_{sfx}")
            user_ids.append(uid)
            rows = await svc.submit(kind="USER_REGISTRATION", payload={"user_id": uid}, user=admin, project=None)
            approval_id = int(rows[0].id)
            resp = await client.patch(f"/users/{uid}", headers=admin_headers, json={"status": "ACTIVE"})
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(ApprovalRequest, approval_id)).status == "APPROVED"
                assert (await db.get(SysUser, uid)).status == "ACTIVE"
            with pytest.raises(ConflictError):
                await svc.reject(approval_id, user=admin, comment="迟到的拒绝")
            async with open_bypass_session() as db:
                assert (await db.get(SysUser, uid)).status == "ACTIVE"
            # 场景 B：直改 DISABLED 后再点「通过」→ 409，账号保持禁用，在途单已自动 REJECTED
            uid2 = await _pending_user(f"audit013b_{sfx}")
            user_ids.append(uid2)
            rows = await svc.submit(kind="USER_REGISTRATION", payload={"user_id": uid2}, user=admin, project=None)
            approval_id2 = int(rows[0].id)
            async with open_bypass_session() as db:
                await update_user(db, user_id=uid2, display_name=None, email=None, phone=None, status="DISABLED", actor=admin)
            with pytest.raises(ConflictError):
                await svc.approve(approval_id2, user=admin)
            async with open_bypass_session() as db:
                assert (await db.get(SysUser, uid2)).status == "DISABLED"
                row = await db.get(ApprovalRequest, approval_id2)
                assert row.status == "REJECTED" and "自动完结" in (row.review_comment or "")
            # 直接调用 handler 也会复核状态（绕过 service 的调用方同样受保护）
            handler = handler_for("USER_REGISTRATION")
            async with open_bypass_session() as db:
                row = ApprovalRequest(
                    kind="USER_REGISTRATION",
                    category="ACCESS",
                    target_scope="PLATFORM",
                    status="PENDING",
                    title="x",
                    requested_by_id=admin.id,
                    requested_by_name=admin.username,
                    resource_type="sys_user",
                    resource_id=uid2,
                    reviewer_name="",
                )
                db.add(row)
                await db.flush()
                with pytest.raises(ConflictError):
                    await handler.execute(db, row, reviewer=admin, action=ReviewAction())
                with pytest.raises(ConflictError):
                    await handler.on_reject(db, row, reviewer=admin)
                await db.rollback()
    finally:
        await _drop_users(user_ids)


# --------------------------------------------------------------------------- #
# AUDIT-014
# --------------------------------------------------------------------------- #
async def test_audit014_case_stale_is_conditional_and_never_overrides_terminal_state(monkeypatch) -> None:
    from sqlalchemy import update

    svc = ApprovalService()
    admin = await _admin()
    requester = await _qa_lead_reviewer()
    dev_info = await _project_info(DEV_CODE)
    qa_info = await _project_info(QA_CODE)
    async with open_bypass_session() as db:
        rows = []
        # 已处于终态的单据 + 一条 PENDING 单（源用例不存在 → handler.stale() 为 True）
        for index, status in enumerate(("APPROVED", "WITHDRAWN", "REJECTED", "PENDING")):
            row = ApprovalRequest(
                kind="CASE_PROMOTION",
                category="CASE",
                target_scope="PROJECT",
                status=status,
                title=f"AUDIT014 {status}",
                requested_by_id=requester.id,
                requested_by_name=requester.username,
                source_project_id=dev_info.id,
                target_project_id=qa_info.id,
                source_domain_id=dev_info.domain_id,
                target_domain_id=qa_info.domain_id,
                resource_type="test_case",
                resource_id=999999999 + index,
                source_case_id=999999999 + index,
                source_version=1,
                detail_json={"direction": "DEV_TO_QA", "action_type": "PROMOTE"},
            )
            db.add(row)
            rows.append(row)
        await db.commit()
        ids = [int(row.id) for row in rows]
    try:
        handler = handler_for("CASE_PROMOTION")
        # 终态单据：重复决策一律 409，状态不被 STALE 覆盖
        for approval_id in ids[:3]:
            async with open_bypass_session() as db:
                row = await db.get(ApprovalRequest, approval_id)
                assert await handler.stale(db, row) is True
            with pytest.raises(ConflictError):
                await svc.approve(approval_id, user=admin)
            async with open_bypass_session() as db:
                assert (await db.get(ApprovalRequest, approval_id)).status in {"APPROVED", "WITHDRAWN", "REJECTED"}
        # PENDING 单：stale 判定与置 STALE 之间被并发事务推进到 APPROVED → 条件更新 rowcount=0 → 409，不覆盖
        pending_id = ids[3]
        original_mark = ApprovalService._mark_case_stale_atomically

        async def racing_mark(self, session, row):
            async with open_bypass_session() as other:
                await other.execute(
                    update(ApprovalRequest)
                    .where(ApprovalRequest.id == int(row.id))
                    .values(status="APPROVED")
                )
                await other.commit()
            return await original_mark(self, session, row)

        monkeypatch.setattr(ApprovalService, "_mark_case_stale_atomically", racing_mark)
        with pytest.raises(ConflictError) as captured:
            await svc.approve(pending_id, user=admin)
        assert "并发处理" in str(captured.value)
        monkeypatch.setattr(ApprovalService, "_mark_case_stale_atomically", original_mark)
        async with open_bypass_session() as db:
            assert (await db.get(ApprovalRequest, pending_id)).status == "APPROVED"
        # 正常漂移路径：PENDING → 条件更新成功置为 STALE
        async with open_bypass_session() as db:
            row = await db.get(ApprovalRequest, pending_id)
            row.status = "PENDING"
            await db.commit()
        with pytest.raises(ConflictError):
            await svc.approve(pending_id, user=admin)
        async with open_bypass_session() as db:
            assert (await db.get(ApprovalRequest, pending_id)).status == "STALE"
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id.in_(ids)))
            await db.commit()

# --------------------------------------------------------------------------- #
# AUDIT-015
# --------------------------------------------------------------------------- #
async def test_audit015_env_share_fingerprint_includes_owner() -> None:
    sfx = uuid.uuid4().hex[:6]
    a_name, b_name = f"audit015a_{sfx}", f"audit015b_{sfx}"
    env_code = f"AUDIT015-ENV-{sfx}"
    async with open_bypass_session() as db:
        dev = await _project(db, DEV_CODE)
        await _make_user(db, a_name, project_memberships=((DEV_CODE, "PROJECT_RUNNER"),))
        await _make_user(db, b_name, project_memberships=((DEV_CODE, "PROJECT_RUNNER"),))
        await db.commit()
        a_id = await _user_id(a_name)
        b_id = await _user_id(b_name)
        env = Environment(
            code=env_code,
            name="A 的个人环境",
            base_url="http://127.0.0.1:65530",
            visibility="PERSONAL",
            owner_user_id=a_id,
            project_id=dev.id,
        )
        db.add(env)
        await db.commit()
        env_id = int(env.id)
    svc = ApprovalService()
    dev_info = await _project_info(DEV_CODE)
    admin = await _admin()
    handler = handler_for("ENV_SHARE_IN_PROJECT")
    try:
        user_a = await _current_user(a_id)
        rows = await svc.submit(kind="ENV_SHARE_IN_PROJECT", payload={"env_id": env_id}, user=user_a, project=dev_info)
        approval_id = int(rows[0].id)
        async with open_bypass_session() as db:
            row = await db.get(ApprovalRequest, approval_id)
            assert await handler.stale(db, row) is False
            # 环境归属变为 B（B 切回自己的 PERSONAL）
            env_row = await db.get(Environment, env_id)
            env_row.owner_user_id = b_id
            await db.commit()
            assert await handler.stale(db, row) is True
        with pytest.raises(ConflictError):
            await svc.approve(approval_id, user=admin)
        async with open_bypass_session() as db:
            env_row = await db.get(Environment, env_id)
            assert env_row.visibility == "PERSONAL" and int(env_row.owner_user_id) == b_id
            assert (await db.get(ApprovalRequest, approval_id)).status == "STALE"
        # 即使绕过 stale 直接执行，execute 也会拒绝归属不一致
        async with open_bypass_session() as db:
            row = await db.get(ApprovalRequest, approval_id)
            row.status = "PENDING"
            await db.commit()
            with pytest.raises(ConflictError):
                await handler.execute(db, row, reviewer=admin, action=ReviewAction())
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(ApprovalRequest).where(ApprovalRequest.resource_id == env_id))
            await db.execute(delete(Environment).where(Environment.id == env_id))
            await db.commit()
        await _drop_users([a_id, b_id])


# --------------------------------------------------------------------------- #
# AUDIT-017
# --------------------------------------------------------------------------- #
async def test_audit017_env_basic_auth_only_sent_to_same_origin_pre_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_eval.services.adapter.target_api import EnvContext, TargetApiAdapter

    def _ctx() -> EnvContext:
        return EnvContext(
            id=1,
            base_url="http://127.0.0.1:8002",
            health_path="/health",
            api_method="POST",
            api_path="/api/chat",
            headers_template=None,
            body_template=None,
            is_stream=False,
            extractors=None,
            pre_hook=None,
            pre_hooks=[
                {"step_id": "sso", "path": "/token", "base_url": "http://sso.partner.com", "extract": {"t": "$.t"}},
                {"step_id": "sms", "path": "/sms", "base_url": "http://sms-tool.corp.com", "use_env_basic": True, "extract": {"t": "$.t"}},
                {"step_id": "same", "path": "/conversation", "extract": {"t": "$.t"}},
                {"step_id": "same-port", "path": "/conversation2", "base_url": "http://127.0.0.1:8002/", "extract": {"t": "$.t"}},
            ],
            timeout_seconds=10.0,
            verify_ssl=True,
            basic_username="demo",
            basic_password="s3cret",
        )

    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.path] = request.headers.get("authorization")
        return httpx.Response(200, json={"t": "1"})

    async def _allow_all(url: str, *, field: str = "URL") -> None:
        return None

    monkeypatch.setattr("agent_eval.services.adapter.target_api.assert_url_allowed", _allow_all)
    adapter = TargetApiAdapter(_ctx())
    adapter._shared_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        async with adapter._reused_client() as client:
            for index, step in enumerate(adapter.env.pre_hooks):
                await adapter._run_pre_hook_step(client, step, {}, index=index)
    finally:
        await adapter.aclose()
    assert seen["/token"] is None, "跨源步骤不得携带环境 Basic 凭据"
    assert seen["/sms"] is not None and seen["/sms"].startswith("Basic "), "显式 use_env_basic 才携带"
    assert seen["/conversation"] is not None and seen["/conversation"].startswith("Basic ")
    assert seen["/conversation2"] is not None and seen["/conversation2"].startswith("Basic ")


# --------------------------------------------------------------------------- #
# AUDIT-018
# --------------------------------------------------------------------------- #
def _env_with_secret(body_template: dict | None, headers: dict | None = None) -> Environment:
    from datetime import datetime

    stamp = datetime(2026, 12, 8, 0, 0, 0)
    env = Environment(
        id=990001,
        code="AUDIT018",
        name="n",
        base_url="http://127.0.0.1:8002",
        health_path="/health",
        api_method="POST",
        api_path="/api/chat",
        is_stream=False,
        session_mode="SERVER_RETURNED",
        timeout_seconds=10.0,
        verify_ssl=True,
        is_active=True,
        headers_template=headers or {"Authorization": "Bearer {{API_TOKEN}}"},
        body_template=body_template,
    )
    env.created_at = stamp
    env.updated_at = stamp
    return env


def test_audit018_body_template_literals_are_collected_and_masked() -> None:
    from agent_eval.api.v1.serializers import env_to_out

    secret = "sk-audit018-body-secret"
    env = _env_with_secret({"query": "{{query}}", "app_secret": secret, "nested": {"password": "pw-123", "note": "{{note}}"}})
    values = collect_environment_secret_values(env)
    assert secret in values and "pw-123" in values
    assert "{{note}}" not in values
    masked = env_to_out(env, reveal=False)
    assert masked.body_template["app_secret"] == "***"
    assert masked.body_template["nested"]["password"] == "***"
    assert masked.body_template["query"] == "{{query}}"
    assert masked.body_template["nested"]["note"] == "{{note}}"
    revealed = env_to_out(env, reveal=True)
    assert revealed.body_template["app_secret"] == secret


@pytest.mark.asyncio
async def test_audit018_saving_masked_body_template_keeps_original_and_origin_guard_scans_body() -> None:
    sfx = uuid.uuid4().hex[:6]
    secret = f"sk-audit018-{sfx}"
    username = f"audit018_{sfx}"
    async with open_bypass_session() as db:
        dev = await _project(db, DEV_CODE)
        # 无 secret:read 的 RUNNER 创建环境（创建人为 owner，具有写权）
        await _make_user(db, username, project_memberships=((DEV_CODE, "PROJECT_RUNNER"),))
        await db.commit()
        dev_id = dev.id
    transport = httpx.ASGITransport(app=app)
    env_id: int | None = None
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            _, runner = await _login(client, username)
            runner = {**runner, "X-Project-Id": str(dev_id)}
            resp = await client.post(
                "/environments",
                headers=runner,
                json={
                    "code": f"AUDIT018-ENV-{sfx}",
                    "name": "body 含密钥的环境",
                    "base_url": "http://127.0.0.1:8002",
                    "visibility": "PERSONAL",
                    "body_template": {"query": "{{query}}", "app_secret": secret},
                },
            )
            assert resp.status_code == 200, resp.text
            env_id = int(resp.json()["id"])
            # 无 secret:read：读取返回 ***；Trace / 调试脱敏全集包含该字面量
            assert resp.json()["body_template"]["app_secret"] == "***"
            async with open_bypass_session() as db:
                env_row = await db.get(Environment, env_id)
                assert env_row.body_template["app_secret"] == secret
                assert secret in collect_environment_secret_values(env_row)
            # 回传掩码后的 *** 保存：不覆盖真实密文
            resp = await client.put(
                f"/environments/{env_id}",
                headers=runner,
                json={"body_template": {"query": "{{query}}", "app_secret": "***"}},
            )
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                env_row = await db.get(Environment, env_id)
                assert env_row.body_template["app_secret"] == secret
            # 源站变更守卫：body_template 中的敏感字面量会随请求体发往新地址 → 须重新填写
            resp = await client.put(
                f"/environments/{env_id}",
                headers=runner,
                json={"base_url": "http://127.0.0.1:65531", "body_template": {"query": "{{query}}", "app_secret": "***"}},
            )
            assert resp.status_code == 403, resp.text
            async with open_bypass_session() as db:
                env_row = await db.get(Environment, env_id)
                assert env_row.base_url == "http://127.0.0.1:8002"
    finally:
        async with open_bypass_session() as db:
            if env_id is not None:
                await db.execute(delete(Environment).where(Environment.id == env_id))
            await db.commit()
        await _drop_users([await _user_id(username)])


# --------------------------------------------------------------------------- #
# AUDIT-002 补充：错误金额 + 客套话在 partial 语义下同样不放行（与 WP-01 同口径）
# --------------------------------------------------------------------------- #
async def test_audit002_partial_with_wrong_asserted_fact_still_fails() -> None:
    contract = ResponseContract.model_validate(_UNCLEAR_SNAPSHOT["response_contract"])
    envelope = AnswerEnvelope.model_validate(_UNCLEAR_SNAPSHOT["answer_envelope"])
    grading = await _grade("仅查到本期账单总额 1 元，明细暂时无法获取。")
    assert grading.behavior.detected == "partial"
    assert grading.gates["facts"] is False
    assert contract.partial is not None and envelope.must[0].value == 268.5


# --------------------------------------------------------------------------- #
# AUDIT-042：普通只读成员不得枚举全平台账号；LIKE 通配符必须转义
# --------------------------------------------------------------------------- #
async def test_audit042_user_options_scope_and_like_escape() -> None:
    sfx = uuid.uuid4().hex[:6]
    member_name = f"a42_member_{sfx}"
    outsider_name = f"a42_outsider_{sfx}"
    async with open_bypass_session() as db:
        dev = await _project(db, DEV_CODE)
        await _make_user(db, member_name, project_memberships=((DEV_CODE, "PROJECT_VIEWER"),))
        outsider = await _make_user(db, outsider_name)
        admin_id = int(
            (
                await db.execute(
                    select(SysUser.id).where(
                        SysUser.username == settings_admin_username()
                    )
                )
            ).scalar_one()
        )
        dev_id = int(dev.id)
        outsider_id = int(outsider.id)
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            _, member_h = await _login(client, member_name)
            rows = (
                await client.get(
                    f"/workspaces/projects/{dev_id}/user-options", headers=member_h
                )
            ).json()
            ids = {int(item["id"]) for item in rows}
            assert outsider_id not in ids
            assert admin_id not in ids
            # keyword="%" 是字面量，不得变成全表 LIKE 通配
            wildcard = await client.get(
                f"/workspaces/projects/{dev_id}/user-options",
                headers=member_h,
                params={"keyword": "%"},
            )
            assert wildcard.status_code == 200
            assert outsider_id not in {int(item["id"]) for item in wildcard.json()}

            admin_h = await _admin_headers(client)
            expanded = (
                await client.get(
                    f"/workspaces/projects/{dev_id}/user-options",
                    headers=admin_h,
                    params={"keyword": outsider_name},
                )
            ).json()
            assert outsider_id in {int(item["id"]) for item in expanded}
    finally:
        await _drop_users([await _user_id(member_name), outsider_id])


def settings_admin_username() -> str:
    from agent_eval.core.config import settings

    return settings.admin_username


# --------------------------------------------------------------------------- #
# AUDIT-044：签发者被移出项目后邀请码立即失效
# --------------------------------------------------------------------------- #
async def test_audit044_invite_revoked_when_issuer_removed() -> None:
    sfx = uuid.uuid4().hex[:6]
    owner_name = f"a44_owner_{sfx}"
    newcomer_name = f"a44_new_{sfx}"
    invite_id: int | None = None
    async with open_bypass_session() as db:
        dev = await _project(db, DEV_CODE)
        viewer = await _role(db, "PROJECT_VIEWER")
        await _make_user(db, owner_name, project_memberships=((DEV_CODE, "PROJECT_OWNER"),))
        await _make_user(db, newcomer_name)
        dev_id, viewer_id = int(dev.id), int(viewer.id)
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            _, owner_h = await _login(client, owner_name)
            created = await client.post(
                f"/workspaces/projects/{dev_id}/invites",
                headers=owner_h,
                json={"role_id": viewer_id, "max_uses": 5, "expires_in_hours": 24},
            )
            assert created.status_code == 201, created.text
            payload = created.json()
            invite_id = int(payload["id"])
            code = payload["code"]

            admin_h = await _admin_headers(client)
            members = (
                await client.get(
                    f"/workspaces/projects/{dev_id}/members", headers=admin_h
                )
            ).json()["direct_members"]
            owner_member = next(
                item for item in members if item["username"] == owner_name
            )
            removed = await client.delete(
                f"/workspaces/projects/{dev_id}/members/{owner_member['id']}",
                headers=admin_h,
            )
            assert removed.status_code == 200, removed.text

            _, newcomer_h = await _login(client, newcomer_name)
            redeemed = await client.post(
                "/workspaces/invites/redeem",
                headers=newcomer_h,
                json={"code": code},
            )
            assert redeemed.status_code in {403, 410}, redeemed.text
    finally:
        async with open_bypass_session() as db:
            if invite_id is not None:
                await db.execute(delete(ProjectInvite).where(ProjectInvite.id == invite_id))
            await db.commit()
        await _drop_users([await _user_id(owner_name), await _user_id(newcomer_name)])


async def test_audit044_invite_revocation_persists_after_410() -> None:
    """签发者降权触发 410 时，吊销必须已提交，不能随异常事务回滚。"""
    sfx = uuid.uuid4().hex[:6]
    owner_name = f"a44c_owner_{sfx}"
    newcomer_name = f"a44c_new_{sfx}"
    invite_id: int | None = None
    async with open_bypass_session() as db:
        dev = await _project(db, DEV_CODE)
        viewer = await _role(db, "PROJECT_VIEWER")
        owner = await _make_user(
            db,
            owner_name,
            project_memberships=((DEV_CODE, "PROJECT_OWNER"),),
        )
        await _make_user(db, newcomer_name)
        dev_id, viewer_id, owner_id = int(dev.id), int(viewer.id), int(owner.id)
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            _, owner_h = await _login(client, owner_name)
            created = await client.post(
                f"/workspaces/projects/{dev_id}/invites",
                headers=owner_h,
                json={"role_id": viewer_id, "max_uses": 5, "expires_in_hours": 24},
            )
            assert created.status_code == 201, created.text
            payload = created.json()
            invite_id = int(payload["id"])
            code = payload["code"]

            # 仅降权、不移除成员：邀请码不会走 revoke_invites_created_by 提前吊销，
            # 兑换时才会命中签发者无授权分支。
            async with open_bypass_session() as db:
                member = (
                    await db.execute(
                        select(ProjectMember).where(
                            ProjectMember.project_id == dev_id,
                            ProjectMember.user_id == owner_id,
                        )
                    )
                ).scalar_one()
                member.role_id = viewer_id
                await db.commit()

            _, newcomer_h = await _login(client, newcomer_name)
            redeemed = await client.post(
                "/workspaces/invites/redeem",
                headers=newcomer_h,
                json={"code": code},
            )
            assert redeemed.status_code == 410, redeemed.text

        async with open_bypass_session() as db:
            revoked_at = (
                await db.execute(
                    select(ProjectInvite.revoked_at).where(ProjectInvite.id == invite_id)
                )
            ).scalar_one()
            assert revoked_at is not None
    finally:
        async with open_bypass_session() as db:
            if invite_id is not None:
                await db.execute(delete(ProjectInvite).where(ProjectInvite.id == invite_id))
            await db.commit()
        await _drop_users([await _user_id(owner_name), await _user_id(newcomer_name)])
