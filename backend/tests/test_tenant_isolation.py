"""Phase 1 真实 PostgreSQL RLS 与跨项目越权硬验收。

全部用例标记 ``postgres_rls``：
- 使用低权限 ``agenteval_app`` 连接；
- 不注入任何默认项目上下文；
- 直接验证 PG 策略、事务级 set_config、API/WS/MCP 越权拒绝。
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.api.v1.ws import _authenticate_ws, _authorize_ws_project
from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.core.permissions import PermissionCode
from agent_eval.core.security import create_access_token, hash_password
from agent_eval.db.session import SessionLocal, engine
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.enums import UserStatus
from agent_eval.models.environment import Environment
from agent_eval.models.notification import (
    NotificationDelivery,
    NotificationEvent,
)
from agent_eval.models.prompt_template import PromptTemplate
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysRole, SysUser, sys_user_role
from agent_eval.models.workspace import Project, ProjectMember, SysApiToken

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]

L3_TABLES = (
    "environment",
    "environment_variable",
    "test_case",
    "test_case_revision",
    "gold_query",
    "fact_result",
    "case_candidate",
    "batch_task",
    "case_retry_request",
    "execution_record",
    "turn_trace",
    "judge_result",
    "maintenance_run",
)

PROJECT_A = "ask-bill-dev"
PROJECT_B = "ask-bill-qa"


async def _project_ids() -> tuple[int, int]:
    async with SessionLocal() as db:
        a = await db.scalar(select(Project.id).where(Project.code == PROJECT_A))
        b = await db.scalar(select(Project.id).where(Project.code == PROJECT_B))
    assert a and b
    return int(a), int(b)


@asynccontextmanager
async def _bypass_db() -> AsyncIterator[AsyncSession]:
    """受控 bypass 会话：同步 project_context + 异步 SessionLocal。"""
    stack = AsyncExitStack()
    stack.enter_context(project_context(None, None, True))
    db = await stack.enter_async_context(SessionLocal())
    try:
        yield db
    finally:
        await stack.aclose()


@pytest.fixture(scope="module")
async def tenant_fixture() -> dict:
    """bypass 建立 A/B 私有资产、项目成员与 PAT。"""
    suffix = uuid.uuid4().hex[:8]
    project_a, project_b = await _project_ids()
    raw_token = f"ae_pat_{secrets.token_urlsafe(32)}"
    with project_context(None, None, True):
        async with SessionLocal() as db:
            case_a = TestCase(
                project_id=project_a,
                code=f"TENANT-A-{suffix}",
                name="租户隔离 A 用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
                query="A 项目问题",
            )
            case_b = TestCase(
                project_id=project_b,
                code=f"TENANT-B-{suffix}",
                name="租户隔离 B 用例",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
                query="B 项目问题",
            )
            task_b = BatchTask(
                project_id=project_b,
                code=f"TENANT-B-TASK-{suffix}",
                name="B 项目任务",
                case_ids=[],
                total_cases=0,
            )
            public_template = PromptTemplate(
                code=f"TENANT-PUBLIC-{suffix}",
                name="公共模板",
                template_type="LLM_JUDGE",
                project_id=None,
            )
            private_a = PromptTemplate(
                code=f"TENANT-PRIVATE-A-{suffix}",
                name="A 私有模板",
                template_type="LLM_JUDGE",
                project_id=project_a,
            )
            private_b = PromptTemplate(
                code=f"TENANT-PRIVATE-B-{suffix}",
                name="B 私有模板",
                template_type="LLM_JUDGE",
                project_id=project_b,
            )
            user = SysUser(
                username=f"tenant_{suffix}",
                username_lower=f"tenant_{suffix}",
                display_name="租户测试用户",
                password_hash=hash_password("TenantPass123"),
                status=UserStatus.ACTIVE.value,
                must_change_password=False,
                token_version=1,
            )
            db.add_all(
                [case_a, case_b, task_b, public_template, private_a, private_b, user]
            )
            await db.flush()
            role = (
                await db.execute(select(SysRole).where(SysRole.code == "PROJECT_RUNNER"))
            ).scalar_one()
            await db.execute(
                sys_user_role.insert().values(user_id=user.id, role_id=role.id)
            )
            db.add(ProjectMember(project_id=project_a, user_id=user.id, role_id=role.id))
            owner_role = (
                await db.execute(
                    select(SysRole).where(SysRole.code == "PROJECT_OWNER")
                )
            ).scalar_one()
            admin_user = (
                await db.execute(
                    select(SysUser).where(
                        SysUser.username_lower == settings.admin_username.lower()
                    )
                )
            ).scalar_one_or_none()
            if admin_user is not None:
                admin_member = (
                    await db.execute(
                        select(ProjectMember.id).where(
                            ProjectMember.project_id == project_a,
                            ProjectMember.user_id == admin_user.id,
                        )
                    )
                ).scalar_one_or_none()
                if admin_member is None:
                    db.add(
                        ProjectMember(
                            project_id=project_a,
                            user_id=admin_user.id,
                            role_id=owner_role.id,
                        )
                    )
            db.add(
                SysApiToken(
                    user_id=user.id,
                    project_id=project_a,
                    name="tenant-pat",
                    token_prefix=raw_token[:16],
                    token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
                    scopes=["case:read", "task:read", "execution:read"],
                )
            )
            await db.commit()
            domain_id = await db.scalar(
                select(Project.domain_id).where(Project.id == project_a)
            )
            data = {
                "project_a": project_a,
                "project_b": project_b,
                "domain_id": int(domain_id) if domain_id is not None else None,
                "case_a": case_a.id,
                "case_b": case_b.id,
                "task_b": task_b.id,
                "public_template": public_template.id,
                "private_a": private_a.id,
                "private_b": private_b.id,
                "username": user.username,
                "user_id": user.id,
                "pat": raw_token,
            }
    return data


async def test_runtime_role_is_low_privilege_and_no_default_project() -> None:
    """RLS 验收必须真实使用 agenteval_app，且不得存在默认项目回退。"""
    assert settings.default_project_code == ""
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT current_user, rolsuper, rolbypassrls "
                    "FROM pg_roles WHERE rolname = current_user"
                )
            )
        ).first()
        await conn.rollback()
    assert row is not None
    user, is_super, bypass_rls = row
    from sqlalchemy.engine import make_url

    assert user == make_url(settings.sync_database_url).username
    assert is_super is False
    assert bypass_rls is False


async def test_l3_tables_fail_closed_without_project_context() -> None:
    async with engine.connect() as conn:
        for table in L3_TABLES:
            count = await conn.scalar(text(f"SELECT count(*) FROM {table}"))
            assert int(count or 0) == 0, f"{table} 未设置项目上下文时不应可见任何行"


async def test_l3_insert_without_context_is_rejected(tenant_fixture: dict) -> None:
    async with engine.connect() as conn:
        with pytest.raises(ProgrammingError):
            await conn.execute(
                text(
                    "INSERT INTO case_candidate "
                    "(project_id, source, raw_question, status, created_at, updated_at) "
                    "VALUES (:pid, 'MANUAL', '越权写入', 'NEW', now(), now())"
                ),
                {"pid": tenant_fixture["project_a"]},
            )
            await conn.commit()
        await conn.rollback()


async def test_commit_twice_keeps_rls_context(tenant_fixture: dict) -> None:
    pid = tenant_fixture["project_a"]
    with project_context(pid, "DEV"):
        async with SessionLocal() as db:
            first = await db.scalar(select(func.count()).select_from(TestCase))
            assert int(first or 0) > 0
            await db.commit()
            second = await db.scalar(select(func.count()).select_from(TestCase))
            assert int(second or 0) > 0
            projects = (
                await db.execute(select(TestCase.project_id).distinct())
            ).scalars().all()
            assert set(projects) == {pid}
            await db.commit()


async def test_hybrid_visibility_and_public_write_block(tenant_fixture: dict) -> None:
    pid = tenant_fixture["project_a"]
    with project_context(pid, "DEV"):
        async with SessionLocal() as db:
            codes = set(
                (
                    await db.execute(
                        select(PromptTemplate.code).where(
                            PromptTemplate.code.like("TENANT-%")
                        )
                    )
                ).scalars().all()
            )
            suffix = tenant_fixture["username"].split("_")[-1]
            assert f"TENANT-PUBLIC-{suffix}" in codes
            assert f"TENANT-PRIVATE-A-{suffix}" in codes
            assert f"TENANT-PRIVATE-B-{suffix}" not in codes

            result = await db.execute(
                update(PromptTemplate)
                .where(PromptTemplate.id == tenant_fixture["public_template"])
                .values(name="被普通项目篡改")
            )
            assert result.rowcount == 0
            await db.rollback()


async def test_api_project_header_isolation(tenant_fixture: dict, monkeypatch) -> None:
    monkeypatch.setattr(settings, "default_project_code", "")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1"
        ) as client:
            login = await client.post(
                "/auth/login",
                json={"username": tenant_fixture["username"], "password": "TenantPass123"},
            )
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

            missing = await client.get("/cases", headers=headers)
            assert missing.status_code == 400, missing.text

            cross = await client.get(
                "/cases",
                headers={**headers, "X-Project-Id": str(tenant_fixture["project_b"])},
            )
            assert cross.status_code == 403, cross.text

            own = await client.get(
                "/cases",
                headers={**headers, "X-Project-Id": str(tenant_fixture["project_a"])},
            )
            assert own.status_code == 200, own.text


async def test_ws_project_handshake_rejects_cross_project(
    tenant_fixture: dict, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "default_project_code", "")
    async with SessionLocal() as db:
        user = await db.get(SysUser, tenant_fixture["user_id"])
    token, _ = create_access_token(user.id, user.username, user.token_version)
    payload, code, current = await _authenticate_ws(token)
    assert code == 0 and current is not None
    task_read = (PermissionCode.TASK_READ.value,)
    cross_code, _ = await _authorize_ws_project(
        current, tenant_fixture["project_b"], task_read
    )
    own_code, _ = await _authorize_ws_project(
        current, tenant_fixture["project_a"], task_read
    )
    assert cross_code == 4403
    assert own_code == 0


async def test_mcp_pat_locked_to_project(tenant_fixture: dict, monkeypatch) -> None:
    monkeypatch.setattr(settings, "default_project_code", "")
    pat = tenant_fixture["pat"]
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": "2025-06-18",
        "Authorization": f"Bearer {pat}",
    }
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            init = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "pytest", "version": "1.0"},
                    },
                },
            )
            assert init.status_code == 200, init.text

            cross_read = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "get_case_detail",
                        "arguments": {"case_id": tenant_fixture["case_b"]},
                    },
                },
            )
            assert cross_read.status_code == 200, cross_read.text
            assert cross_read.json()["result"].get("isError") is True

            admin = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "manage_access_and_audit",
                        "arguments": {"action": "list_users"},
                    },
                },
            )
            assert admin.status_code == 200, admin.text
            assert admin.json()["result"].get("isError") is True

            rest_cross = await client.get(
                "/api/v1/cases",
                headers={
                    "Authorization": f"Bearer {pat}",
                    "X-Project-Id": str(tenant_fixture["project_b"]),
                },
            )
            assert rest_cross.status_code == 403, rest_cross.text

            rest_own = await client.get(
                "/api/v1/cases", headers={"Authorization": f"Bearer {pat}"}
            )
            assert rest_own.status_code == 200, rest_own.text


async def _login(client: httpx.AsyncClient, username: str, password: str) -> dict:
    response = await client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _make_project_user(
    username: str, project_id: int, role_code: str
) -> tuple[int, str]:
    async with _bypass_db() as db:
        role = (
            await db.execute(select(SysRole).where(SysRole.code == role_code))
        ).scalar_one()
        user = SysUser(
            username=username,
            username_lower=username,
            display_name=username,
            password_hash=hash_password("TenantPass123"),
            status=UserStatus.ACTIVE.value,
            must_change_password=False,
            token_version=1,
        )
        db.add(user)
        await db.flush()
        db.add(
            ProjectMember(
                project_id=project_id, user_id=user.id, role_id=role.id
            )
        )
        await db.commit()
        return int(user.id), username


async def test_viewer_cannot_create_or_update_cases(tenant_fixture: dict) -> None:
    suffix = uuid.uuid4().hex[:8]
    user_id, username = await _make_project_user(
        f"tenant_viewer_{suffix}", tenant_fixture["project_a"], "PROJECT_VIEWER"
    )
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                headers = {
                    **await _login(client, username, "TenantPass123"),
                    "X-Project-Id": str(tenant_fixture["project_a"]),
                }
                created = await client.post(
                    "/cases",
                    headers=headers,
                    json={
                        "code": f"VIEWER-DENY-{suffix}",
                        "name": "观察者越权新建",
                        "case_type": "SINGLE",
                        "query": "q",
                        "expected_answer": "a",
                    },
                )
                assert created.status_code == 403, created.text
                updated = await client.put(
                    f"/cases/{tenant_fixture['case_a']}",
                    headers=headers,
                    json={"name": "观察者越权修改"},
                )
                assert updated.status_code == 403, updated.text
    finally:
        async with _bypass_db() as db:
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == user_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


async def test_maintainer_cannot_escalate_project_members() -> None:
    suffix = uuid.uuid4().hex[:8]
    project_a, _project_b = await _project_ids()
    user_id, username = await _make_project_user(
        f"tenant_maint_{suffix}", project_a, "PROJECT_MAINTAINER"
    )
    try:
        async with _bypass_db() as db:
            member_id = await db.scalar(
                select(ProjectMember.id).where(
                    ProjectMember.project_id == project_a,
                    ProjectMember.user_id == user_id,
                )
            )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                headers = await _login(client, username, "TenantPass123")
                resp = await client.patch(
                    f"/workspaces/projects/{project_a}/members/{member_id}",
                    headers=headers,
                    json={"role_code": "PROJECT_OWNER"},
                )
                assert resp.status_code == 403, resp.text
    finally:
        async with _bypass_db() as db:
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == user_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


async def test_duplicate_domain_stage_project_rejected() -> None:
    suffix = uuid.uuid4().hex[:8]
    project_a, _project_b = await _project_ids()
    async with _bypass_db() as db:
        domain_id = await db.scalar(
            select(Project.domain_id).where(Project.id == project_a)
        )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1"
        ) as client:
            headers = await _login(
                client, settings.admin_username, settings.admin_password
            )
            resp = await client.post(
                "/workspaces/projects",
                headers=headers,
                json={
                    "domain_id": int(domain_id),
                    "code": f"dup-{suffix}",
                    "name": "重复 DEV",
                    "stage": "DEV",
                },
            )
            assert resp.status_code == 409, resp.text


async def test_pat_scope_validation_and_timezone(tenant_fixture: dict) -> None:
    project_a, _project_b = await _project_ids()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1"
        ) as client:
            headers = await _login(
                client, settings.admin_username, settings.admin_password
            )
            empty = await client.post(
                f"/workspaces/projects/{project_a}/tokens",
                headers=headers,
                json={"name": "空 scopes", "scopes": []},
            )
            assert empty.status_code == 422, empty.text

            created = await client.post(
                f"/workspaces/projects/{project_a}/tokens",
                headers=headers,
                json={
                    "name": "带时区过期",
                    "scopes": ["case:read"],
                    "expires_at": "2027-06-01T00:00:00Z",
                },
            )
            assert created.status_code == 201, created.text
            token_id = created.json()["id"]
            await client.delete(
                f"/workspaces/projects/{project_a}/tokens/{token_id}",
                headers=headers,
            )


async def test_pat_cannot_touch_platform_or_cross_project(tenant_fixture: dict) -> None:
    pat = tenant_fixture["pat"]
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1"
        ) as client:
            auth = {"Authorization": f"Bearer {pat}"}
            cross = await client.get(
                f"/workspaces/projects/{tenant_fixture['project_b']}/members",
                headers=auth,
            )
            assert cross.status_code in {401, 403, 404}, cross.text

            domain = await client.patch(
                "/workspaces/domains/1",
                headers=auth,
                json={"is_active": True},
            )
            assert domain.status_code == 403, domain.text

            platform_asset = await client.put(
                f"/prompts/{tenant_fixture['public_template']}",
                headers={**auth, "X-Project-Id": str(tenant_fixture["project_a"])},
                json={"scope": "STAGE", "name": "PAT 越权"},
            )
            assert platform_asset.status_code in {400, 403}, platform_asset.text


async def test_domain_deactivation_blocks_project_and_pat(
    tenant_fixture: dict,
) -> None:
    project_a, _project_b = await _project_ids()
    async with _bypass_db() as db:
        domain_id = await db.scalar(
            select(Project.domain_id).where(Project.id == project_a)
        )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1"
        ) as client:
            admin = await _login(
                client, settings.admin_username, settings.admin_password
            )
            try:
                disabled = await client.patch(
                    f"/workspaces/domains/{int(domain_id)}",
                    headers=admin,
                    json={"is_active": False},
                )
                assert disabled.status_code == 200, disabled.text

                user_headers = await _login(
                    client, tenant_fixture["username"], "TenantPass123"
                )
                denied = await client.get(
                    "/cases",
                    headers={
                        **user_headers,
                        "X-Project-Id": str(tenant_fixture["project_a"]),
                    },
                )
                assert denied.status_code == 403, denied.text

                pat = await client.get(
                    "/cases",
                    headers={"Authorization": f"Bearer {tenant_fixture['pat']}"},
                )
                assert pat.status_code == 401, pat.text
            finally:
                await client.patch(
                    f"/workspaces/domains/{int(domain_id)}",
                    headers=admin,
                    json={"is_active": True},
                )


async def test_member_removal_revokes_pat(tenant_fixture: dict) -> None:
    """移出成员后其项目 PAT 立即被吊销并返回 401。"""
    project_a, _project_b = await _project_ids()
    suffix = uuid.uuid4().hex[:8]
    owner_id, owner_name = await _make_project_user(
        f"tenant_pat_owner_{suffix}", project_a, "PROJECT_OWNER"
    )
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                owner_headers = await _login(client, owner_name, "TenantPass123")
                minted = await client.post(
                    f"/workspaces/projects/{project_a}/tokens",
                    headers={**owner_headers, "X-Project-Id": str(project_a)},
                    json={"name": "人走失效", "scopes": ["case:read"], "expires_in_days": 30},
                )
                assert minted.status_code == 201, minted.text
                raw = minted.json()["token"]

                admin = await _login(
                    client, settings.admin_username, settings.admin_password
                )
                async with _bypass_db() as db:
                    member_id = await db.scalar(
                        select(ProjectMember.id).where(
                            ProjectMember.project_id == project_a,
                            ProjectMember.user_id == owner_id,
                        )
                    )
                removed = await client.delete(
                    f"/workspaces/projects/{project_a}/members/{member_id}",
                    headers=admin,
                )
                assert removed.status_code == 200, removed.text

                rejected = await client.get(
                    "/cases", headers={"Authorization": f"Bearer {raw}"}
                )
                assert rejected.status_code == 401, rejected.text

                async with _bypass_db() as db:
                    revoked = await db.scalar(
                        select(SysApiToken.revoked_at).where(
                            SysApiToken.user_id == owner_id,
                            SysApiToken.project_id == project_a,
                        )
                    )
                    assert revoked is not None
    finally:
        async with _bypass_db() as db:
            await db.execute(
                delete(SysApiToken).where(SysApiToken.user_id == owner_id)
            )
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == owner_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == owner_id))
            await db.commit()


async def test_personal_environment_idor(tenant_fixture: dict) -> None:
    project_a = tenant_fixture["project_a"]
    suffix = uuid.uuid4().hex[:8]
    other_id, other_name = await _make_project_user(
        f"tenant_env_other_{suffix}", project_a, "PROJECT_VIEWER"
    )
    async with _bypass_db() as db:
        env = Environment(
            project_id=project_a,
            code=f"TENANT-PERSONAL-{suffix}",
            name="他人个人环境",
            base_url="http://127.0.0.1:9",
            visibility="PERSONAL",
            owner_user_id=tenant_fixture["user_id"],
        )
        db.add(env)
        await db.commit()
        env_id = env.id
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                headers = {
                    **await _login(client, other_name, "TenantPass123"),
                    "X-Project-Id": str(project_a),
                }
                for method, path in (
                    ("GET", f"/environments/{env_id}"),
                    ("DELETE", f"/environments/{env_id}"),
                ):
                    response = await client.request(method, path, headers=headers)
                    assert response.status_code == 403, response.text
    finally:
        async with _bypass_db() as db:
            await db.execute(delete(Environment).where(Environment.id == env_id))
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == other_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == other_id))
            await db.commit()


async def test_notifications_hide_platform_admin_events(
    tenant_fixture: dict,
) -> None:
    project_a = tenant_fixture["project_a"]
    suffix = uuid.uuid4().hex[:8]
    platform_resource = f"platform-only-{suffix}"
    project_resource = f"project-only-{suffix}"
    async with _bypass_db() as db:
        platform_event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="admin.user_role_changed",
            category="PLATFORM",
            level="info",
            project_id=None,
            title="平台级账号变更",
            message="仅平台管理员可见",
            resource_type="user",
            resource_id=platform_resource,
            dispatch_status="DISPATCHED",
        )
        project_event = NotificationEvent(
            event_uid=f"evt_{uuid.uuid4().hex}",
            event_type="prompt.publish_domain",
            category="ASSET",
            level="info",
            project_id=project_a,
            title="项目级 Prompt 发布",
            message="当前项目成员可见",
            resource_type="prompt_template",
            resource_id=project_resource,
            dispatch_status="DISPATCHED",
        )
        db.add_all([platform_event, project_event])
        await db.flush()
        db.add(
            NotificationDelivery(
                event_id=project_event.id,
                user_id=tenant_fixture["user_id"],
                delivery_kind="INBOX",
                status="SENT",
            )
        )
        await db.commit()
        event_ids = [platform_event.id, project_event.id]
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                headers = {
                    **await _login(
                        client, tenant_fixture["username"], "TenantPass123"
                    ),
                    "X-Project-Id": str(project_a),
                }
                resp = await client.get(
                    "/notifications", headers=headers, params={"limit": 20}
                )
                assert resp.status_code == 200, resp.text
                rows = resp.json()["items"]
                resource_ids = {row["resource_id"] for row in rows}
                assert platform_resource not in resource_ids
                assert project_resource in resource_ids
    finally:
        async with _bypass_db() as db:
            await db.execute(
                delete(NotificationDelivery).where(
                    NotificationDelivery.event_id.in_(event_ids)
                )
            )
            await db.execute(
                delete(NotificationEvent).where(NotificationEvent.id.in_(event_ids))
            )
            await db.commit()


# --------------------------------------------------------------------------- #
# MCP-01：统一审批链路的令牌项目约束（审计报告 T01 / T02 / T12 / T14）
# --------------------------------------------------------------------------- #


async def _approval_token_world(suffix: str, tenant_fixture: dict) -> dict:
    """用户同时是 A / B 两项目的 PROJECT_OWNER，并持有「锁定 A 的 PROJECT 令牌」与
    「白名单仅含 A 的 USER 令牌」；另建一张由他人发起、目标为 B 的待审批单。"""
    project_a, project_b = await _project_ids()
    raw_project = f"ae_pat_{secrets.token_urlsafe(32)}"
    raw_user = f"ae_pat_{secrets.token_urlsafe(32)}"
    async with _bypass_db() as db:
        owner_role = (
            await db.execute(select(SysRole).where(SysRole.code == "PROJECT_OWNER"))
        ).scalar_one()
        runner_role = (
            await db.execute(select(SysRole).where(SysRole.code == "PROJECT_RUNNER"))
        ).scalar_one()
        owner = SysUser(
            username=f"tenant_appr_owner_{suffix}",
            username_lower=f"tenant_appr_owner_{suffix}",
            display_name="双项目负责人",
            password_hash=hash_password("TenantPass123"),
            status=UserStatus.ACTIVE.value,
            must_change_password=False,
            token_version=1,
        )
        requester = SysUser(
            username=f"tenant_appr_req_{suffix}",
            username_lower=f"tenant_appr_req_{suffix}",
            display_name="审批申请人",
            password_hash=hash_password("TenantPass123"),
            status=UserStatus.ACTIVE.value,
            must_change_password=False,
            token_version=1,
        )
        db.add_all([owner, requester])
        await db.flush()
        db.add_all(
            [
                ProjectMember(project_id=project_a, user_id=owner.id, role_id=owner_role.id),
                ProjectMember(project_id=project_b, user_id=owner.id, role_id=owner_role.id),
                ProjectMember(project_id=project_b, user_id=requester.id, role_id=runner_role.id),
            ]
        )
        db.add_all(
            [
                SysApiToken(
                    user_id=owner.id,
                    project_id=project_a,
                    name="locked-a",
                    token_prefix=raw_project[:16],
                    token_hash=hashlib.sha256(raw_project.encode()).hexdigest(),
                    scopes=["case_flow:promote_approve"],
                ),
                SysApiToken(
                    user_id=owner.id,
                    project_id=None,
                    name="user-a",
                    token_prefix=raw_user[:16],
                    token_hash=hashlib.sha256(raw_user.encode()).hexdigest(),
                    scopes=["case_flow:promote_approve"],
                    scope_type="USER",
                    allowed_project_ids=[project_a],
                ),
            ]
        )
        approval_other = ApprovalRequest(
            kind="CASE_PROMOTION",
            category="CASE",
            status="PENDING",
            target_scope="PROJECT",
            source_project_id=project_a,
            target_project_id=project_b,
            resource_type="test_case",
            resource_id=tenant_fixture["case_a"],
            resource_code="TENANT-A",
            title="A → B 用例晋级（他人发起）",
            requested_by_id=requester.id,
            requested_by_name=requester.username,
            detail_json={},
        )
        approval_own = ApprovalRequest(
            kind="CASE_PROMOTION",
            category="CASE",
            status="PENDING",
            target_scope="PROJECT",
            source_project_id=project_a,
            target_project_id=project_b,
            resource_type="test_case",
            resource_id=tenant_fixture["case_a"],
            resource_code="TENANT-A",
            title="A → B 用例晋级（本人发起）",
            requested_by_id=owner.id,
            requested_by_name=owner.username,
            detail_json={},
        )
        db.add_all([approval_other, approval_own])
        await db.commit()
        return {
            "project_a": project_a,
            "project_b": project_b,
            "user_id": owner.id,
            "requester_id": requester.id,
            "project_pat": raw_project,
            "user_pat": raw_user,
            "approval_other": approval_other.id,
            "approval_own": approval_own.id,
        }


async def _purge_approval_token_world(world: dict) -> None:
    async with _bypass_db() as db:
        await db.execute(
            delete(ApprovalRequest).where(
                ApprovalRequest.id.in_([world["approval_other"], world["approval_own"]])
            )
        )
        await db.execute(
            delete(SysApiToken).where(SysApiToken.user_id == world["user_id"])
        )
        await db.execute(
            delete(ProjectMember).where(
                ProjectMember.user_id.in_([world["user_id"], world["requester_id"]])
            )
        )
        await db.execute(
            delete(SysUser).where(
                SysUser.id.in_([world["user_id"], world["requester_id"]])
            )
        )
        await db.commit()


async def _approval_status(approval_id: int) -> str:
    async with _bypass_db() as db:
        return str(
            await db.scalar(select(ApprovalRequest.status).where(ApprovalRequest.id == approval_id))
        )


async def test_project_token_cannot_approve_other_project_approval(tenant_fixture: dict) -> None:
    """T01（MCP-01）：锁定项目 A 的 PROJECT 令牌经 /mcp 审批「目标为项目 B」的审批单必须被拒。"""
    world = await _approval_token_world(uuid.uuid4().hex[:8], tenant_fixture)
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": "2025-06-18",
        "Authorization": f"Bearer {world['project_pat']}",
    }
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                init = await client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {"name": "pytest", "version": "1.0"},
                        },
                    },
                )
                assert init.status_code == 200, init.text
                attempts = (
                    {"action": "approve", "approval_id": world["approval_other"], "project_id": world["project_a"]},
                    {
                        "action": "approve",
                        "approval_id": world["approval_other"],
                        "project_id": world["project_a"],
                        "confirm_token": "forged",
                    },
                )
                for request_id, arguments in enumerate(attempts, start=2):
                    response = await client.post(
                        "/mcp",
                        headers=headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "method": "tools/call",
                            "params": {"name": "manage_approvals", "arguments": arguments},
                        },
                    )
                    assert response.status_code == 200, response.text
                    result = response.json()["result"]
                    assert result.get("isError") is True, result
                    assert result["structuredContent"]["error"]["code"] == "APPROVAL_PROJECT_LOCKED"
        assert await _approval_status(world["approval_other"]) == "PENDING"
    finally:
        await _purge_approval_token_world(world)


async def test_user_token_whitelist_filters_approvals_and_blocks_other_project(
    tenant_fixture: dict,
) -> None:
    """T02（MCP-01）：白名单仅含 A 的 USER 令牌看不到、也审批不了目标为 B 的审批单。"""
    world = await _approval_token_world(uuid.uuid4().hex[:8], tenant_fixture)
    auth = {"Authorization": f"Bearer {world['user_pat']}"}
    bound = {**auth, "X-Project-Id": str(world["project_a"])}
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                incoming = await client.get("/approvals", params={"box": "incoming"}, headers=bound)
                assert incoming.status_code == 200, incoming.text
                assert world["approval_other"] not in {item["id"] for item in incoming.json()["items"]}

                outgoing = await client.get("/approvals", params={"box": "outgoing"}, headers=bound)
                assert outgoing.status_code == 200, outgoing.text
                # A-05：CASE 流转申请人本人可由源项目（白名单 A）看到自己的出站审批单。
                own_ids = {item["id"] for item in outgoing.json()["items"]}
                assert world["approval_own"] in own_ids
                assert world["approval_other"] not in own_ids

                detail = await client.get(f"/approvals/{world['approval_other']}", headers=bound)
                assert detail.status_code == 403, detail.text

                for headers in (bound, auth):
                    denied = await client.post(
                        f"/approvals/{world['approval_other']}/approve",
                        headers=headers,
                        json={"comment": "越权审批"},
                    )
                    assert denied.status_code == 403, denied.text
        assert await _approval_status(world["approval_other"]) == "PENDING"
    finally:
        await _purge_approval_token_world(world)


async def test_project_token_cannot_withdraw_approval_of_other_project(tenant_fixture: dict) -> None:
    """T14（MCP-01）：锁定项目 A 的令牌不能撤回「本人发起、目标为项目 B」的审批单。"""
    world = await _approval_token_world(uuid.uuid4().hex[:8], tenant_fixture)
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                denied = await client.post(
                    f"/approvals/{world['approval_other']}/withdraw",
                    headers={"Authorization": f"Bearer {world['project_pat']}"},
                )
                assert denied.status_code == 403, denied.text
                # A-05：申请人本人的跨项目 CASE 流转单同时认可 source_project_id，
                # 项目 A 锁定的令牌可以撤回自己从 A 提交、目标为 B 的申请。
                allowed = await client.post(
                    f"/approvals/{world['approval_own']}/withdraw",
                    headers={"Authorization": f"Bearer {world['project_pat']}"},
                )
                assert allowed.status_code == 200, allowed.text
                assert allowed.json()["status"] == "WITHDRAWN"
        assert await _approval_status(world["approval_other"]) == "PENDING"
        assert await _approval_status(world["approval_own"]) == "WITHDRAWN"
    finally:
        await _purge_approval_token_world(world)


async def test_compute_project_permissions_respects_token_project_scope(
    tenant_fixture: dict,
) -> None:
    """T12（MCP-01）：绕过 resolve_project_for_user 直接算权时，令牌范围外的项目不获得任何权限。"""
    from agent_eval.core.context import CurrentUser
    from agent_eval.core.project_scope import (
        assert_token_project_access,
        compute_project_permissions,
        is_token_project_allowed,
    )

    world = await _approval_token_world(uuid.uuid4().hex[:8], tenant_fixture)
    project_a, project_b = world["project_a"], world["project_b"]
    base = dict(
        id=world["user_id"],
        username="token-scope-user",
        display_name="token-scope-user",
        roles=frozenset(),
        permissions=frozenset(),
        is_admin=False,
        token_scopes=frozenset({"case_flow:promote_approve"}),
        is_pat=True,
    )
    locked = CurrentUser(project_id=project_a, **base)
    whitelisted = CurrentUser(
        project_id=None, allowed_project_ids=frozenset({project_a}), **base
    )
    try:
        async with _bypass_db() as db:
            row_a = await db.get(Project, project_a)
            row_b = await db.get(Project, project_b)
            perms_a, _ = await compute_project_permissions(db, locked, row_a)
            perms_b, can_write_b = await compute_project_permissions(db, locked, row_b)
            # 未加约束前，持有人在项目 B 同样持有审批权限；约束后必须为空集
            perms_whitelisted_b, _ = await compute_project_permissions(db, whitelisted, row_b)
    finally:
        await _purge_approval_token_world(world)
    assert "case_flow:promote_approve" in perms_a
    assert perms_b == frozenset()
    assert can_write_b is False
    assert perms_whitelisted_b == frozenset()

    assert is_token_project_allowed(locked, project_a)
    assert not is_token_project_allowed(locked, project_b)
    assert is_token_project_allowed(whitelisted, project_a)
    assert not is_token_project_allowed(whitelisted, project_b)
    # 平台级对象（project_id=None）不构成越界
    assert is_token_project_allowed(whitelisted, None)
    with pytest.raises(HTTPException) as exc:
        assert_token_project_access(whitelisted, project_b)
    assert exc.value.status_code == 403
    assert_token_project_access(whitelisted, project_a)
    assert_token_project_access(whitelisted, None)
