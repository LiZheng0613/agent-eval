"""Phase 1 真实 PostgreSQL RLS 与跨项目越权硬验收。

全部用例标记 ``postgres_rls``：
- 使用低权限 ``billingqa_app`` 连接；
- 不注入任何默认项目上下文；
- 直接验证 PG 策略、事务级 set_config、API/WS/MCP 越权拒绝。
"""

from __future__ import annotations

import hashlib
import secrets
import uuid

import httpx
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import ProgrammingError

from billing_qa.api.v1.ws import _authenticate_ws, _authorize_ws_project
from billing_qa.core.config import settings
from billing_qa.core.context import project_context
from billing_qa.core.security import create_access_token, hash_password
from billing_qa.db.session import SessionLocal, engine
from billing_qa.main import app
from billing_qa.models.enums import UserStatus
from billing_qa.models.prompt_template import PromptTemplate
from billing_qa.models.task import BatchTask
from billing_qa.models.test_case import TestCase
from billing_qa.models.user import SysRole, SysUser, sys_user_role
from billing_qa.models.workspace import Project, ProjectMember, SysApiToken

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


@pytest.fixture(scope="module")
async def tenant_fixture() -> dict:
    """bypass 建立 A/B 私有资产、项目成员与 PAT。"""
    suffix = uuid.uuid4().hex[:8]
    project_a, project_b = await _project_ids()
    raw_token = f"bqb_pat_{secrets.token_urlsafe(32)}"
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
            db.add(
                SysApiToken(
                    user_id=user.id,
                    project_id=project_a,
                    name="tenant-pat",
                    token_prefix=raw_token[:16],
                    token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
                    scopes=[],
                )
            )
            await db.commit()
            data = {
                "project_a": project_a,
                "project_b": project_b,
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
    """RLS 验收必须真实使用 billingqa_app，且不得存在默认项目回退。"""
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
    assert user == "billingqa_app"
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
    assert await _authorize_ws_project(current, tenant_fixture["project_b"]) == 4403
    assert await _authorize_ws_project(current, tenant_fixture["project_a"]) == 0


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
