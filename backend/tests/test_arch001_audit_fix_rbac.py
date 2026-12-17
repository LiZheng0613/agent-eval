"""ARCH-001 审计修复回归（FIX-01 / FIX-02）：迁移可逆性、入项唯一索引、令牌 / 审计 / 权限边界。

覆盖审计缺陷：P0-04（受限 ``ae_adm_`` 越权建超管）、P0-07（MCP 令牌写审计 anonymous）、
P0-08a（迁移 downgrade 必炸 / 删历史列）、P0-08b（同域多项目入项 500）与 FIX-02 的
P1-1 ~ P1-10（PAT 鉴权边界、通配符展开、域角色授予防线、token_version 同步、原子限流）。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, select
from test_rbac_and_onboarding import (  # noqa: F401
    PASSWORD,
    _admin_headers,
    _domain,
    _get_role_id,
    _login,
    _make_user,
    _project,
    _role,
    rbac_world,
)

from agent_eval.core.exceptions import ValidationError as Ve
from agent_eval.core.permissions import (
    ALL_PERMISSION_CODES,
    DOMAIN_ROLE_PERMISSIONS,
    PROJECT_ROLE_PERMISSIONS,
)
from agent_eval.db.migrations import BACKEND_ROOT
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest as DomainRegistrationRequest
from agent_eval.models.environment import Environment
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

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]


async def _project_in(client: httpx.AsyncClient, headers: dict, code: str) -> int:
    resp = await client.get("/workspaces/my", headers=headers)
    for d in resp.json()["domains"]:
        for p in d["projects"]:
            if p["code"] == code:
                return int(p["id"])
    raise AssertionError(code)


async def _domain_id(client: httpx.AsyncClient, headers: dict, code: str) -> int:
    resp = await client.get("/workspaces/directory", headers=headers)
    return int(next(d["id"] for d in resp.json()["domains"] if d["code"] == code))


async def _purge_users(ids: list[int]) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(ids)))
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(ids)))
        await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(ids)))
        await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id.in_(ids)))
        await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(ids)))
        await db.execute(delete(SysUser).where(SysUser.id.in_(ids)))
        await db.commit()


# =========================================================================== #
# FIX-01
# =========================================================================== #
async def test_fix01_same_domain_two_projects_pending_201_and_duplicate_409(rbac_world: dict) -> None:  # noqa: F811
    """P0-08b：同一用户可同时向同域 DEV 与 QA 提交 PENDING 入项申请，重复申请同一项目 409。"""
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        await _make_user(db, f"fix01_joiner_{sfx}")
        uid = (await db.execute(select(SysUser.id).where(SysUser.username == f"fix01_joiner_{sfx}"))).scalar_one()
        bill_dev = await _project(db, "ask-bill-dev")
        bill_qa = await _project(db, "ask-bill-qa")
        runner_role = await _role(db, "PROJECT_RUNNER")
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            _, h = await _login(client, f"fix01_joiner_{sfx}")
            resp = await client.post(
                "/approvals",
                headers=h,
                json={"kind": "JOIN_PROJECT", "requested_role_id": runner_role.id, "project_id": bill_dev.id, "note": "加入 DEV"},
            )
            assert resp.status_code == 200, resp.text
            # 目录：仅 ask-bill-dev 标记 pending；ask-bill-qa 与整个 ask-bill 域不得被标记
            directory = (await client.get("/workspaces/directory", headers=h)).json()
            assert next(p for p in directory["projects"] if p["id"] == bill_dev.id)["pending"] is True
            assert next(p for p in directory["projects"] if p["id"] == bill_qa.id)["pending"] is False
            assert next(d for d in directory["domains"] if d["id"] == bill_dev.domain_id)["pending"] is False
            # 同域第 2 个项目（QA）仍可提交 —— 旧的部分唯一索引会在此处 500
            resp = await client.post(
                "/approvals",
                headers=h,
                json={"kind": "JOIN_PROJECT", "requested_role_id": runner_role.id, "project_id": bill_qa.id, "note": "加入 QA"},
            )
            assert resp.status_code == 200, resp.text
            second = resp.json()["created"][0]
            detail = await client.get(f"/approvals/{second['id']}", headers=h)
            assert detail.status_code == 200, detail.text
            assert detail.json()["target_domain_id"] == bill_dev.domain_id
            # 重复申请同一项目 → 409（而非 500）
            resp = await client.post(
                "/approvals",
                headers=h,
                json={"kind": "JOIN_PROJECT", "requested_role_id": runner_role.id, "project_id": bill_dev.id},
            )
            assert resp.status_code == 409, resp.text
            resp = await client.get("/approvals", headers=h, params={"box": "outgoing", "category": "ACCESS"})
            assert resp.status_code == 200, resp.text
            pending = [r for r in resp.json()["items"] if r["status"] == "PENDING"]
            assert {r["target_project_id"] for r in pending} == {bill_dev.id, bill_qa.id}
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(DomainRegistrationRequest).where(DomainRegistrationRequest.requested_by_id == uid))
                await db.commit()
            await _purge_users([uid])


def test_fix01_partial_unique_index_predicates_in_migration_source() -> None:
    """迁移源码中的部分唯一索引谓词必须限定 target_type；downgrade 必须保护 forked_from_id 并先清理再改列。"""
    source = (BACKEND_ROOT / "migrations" / "versions" / "e5f7a9c3b1d2_arch001_three_layer_rbac_onboarding.py").read_text(encoding="utf-8")
    assert "status = 'PENDING' AND target_type = 'DOMAIN' AND domain_id IS NOT NULL" in source
    assert "status = 'PENDING' AND target_type = 'PROJECT' AND project_id IS NOT NULL" in source
    downgrade_body = source.split("def downgrade() -> None:", 1)[1]
    assert 'DELETE FROM sys_api_token WHERE project_id IS NULL' in downgrade_body
    assert downgrade_body.index("DELETE FROM sys_api_token WHERE project_id IS NULL") < downgrade_body.index('op.alter_column(\n        "sys_api_token",\n        "project_id"')
    assert "ix_domain_registration_applicant" in source


def test_fix01_role_permission_fallback_covers_domain_roles() -> None:
    """AUDIT-007：运行时算权不再按角色编码回退代码默认权限（fail-closed）。

    默认权限常量仅用于种子（``sync_auth_seed``）写入 ``sys_role_permission``；
    ``project_scope`` / ``asset_scope`` 读取时必须严格以库中权限行为准。
    """
    assert "domain:asset_write" in DOMAIN_ROLE_PERMISSIONS["DOMAIN_OWNER"]
    assert "case:read" in PROJECT_ROLE_PERMISSIONS["PROJECT_VIEWER"]
    for rel in ("agent_eval/core/project_scope.py", "agent_eval/core/asset_scope.py"):
        source = (BACKEND_ROOT / rel).read_text(encoding="utf-8")
        assert "DOMAIN_ROLE_PERMISSIONS.get(role_code" not in source, rel
        assert "PROJECT_ROLE_PERMISSIONS.get(role_code" not in source, rel


async def test_fix01_real_migration_roundtrip_with_user_and_global_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """ARCH-009：真实迁移 upgrade → downgrade → upgrade，校验单表归一与旧表裁撤。"""
    import psycopg

    from agent_eval.core.config import settings

    # 优先取进程环境变量；未导出时回退仓库 backend/.env 的 MIGRATION_DATABASE_URL
    # （Batch B 门禁要求以 .env 的低权限配置运行全量验证，不应因未 export 而失败）。
    admin_url = os.environ.get("MIGRATION_DATABASE_URL") or settings.migration_database_url
    if not admin_url:
        pytest.fail("需要 MIGRATION_DATABASE_URL 执行真实迁移往返验证")
    from alembic import command

    from agent_eval.db.migrations import alembic_config

    match = re.match(r"^(postgresql(?:\+psycopg)?://[^/]+/)([^?]+)(.*)$", admin_url)
    assert match is not None, admin_url
    prefix, _base_db, suffix = match.groups()
    tmp_db = f"agent_eval_mig_{uuid.uuid4().hex[:8]}"
    admin_db_url = f"{prefix}postgres{suffix}"
    tmp_url = f"{prefix}{tmp_db}{suffix}"
    psycopg_prefix = prefix.replace("+psycopg", "")
    with psycopg.connect(admin_db_url.replace("+psycopg", ""), autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{tmp_db}"')
    monkeypatch.setattr(settings, "migration_database_url", tmp_url)
    try:
        cfg = alembic_config()
        command.upgrade(cfg, "head")
        with psycopg.connect(f"{psycopg_prefix}{tmp_db}{suffix}") as conn:
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
            # AUDIT-037：与迁移脚本目录的唯一线性 head 动态对齐
            from alembic.script import ScriptDirectory

            heads = ScriptDirectory.from_config(cfg).get_heads()
            assert len(heads) == 1 and version == heads[0]
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
                )
            }
            assert "approval_request" in tables
            assert {"case_promotion", "project_join_request", "domain_registration_request"}.isdisjoint(tables)
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT indexname FROM pg_indexes WHERE tablename='approval_request'"
                )
            }
            assert {
                "ux_approval_pending_dedupe",
                "ix_approval_target_project",
                "ix_approval_target_domain",
                "ix_approval_target_scope",
                "ix_approval_requester",
                "ix_approval_resource",
                "ix_approval_expires",
            } <= indexes
            role_exists = conn.execute(
                "SELECT 1 FROM pg_roles WHERE rolname='billingqa_app'"
            ).fetchone()
            if role_exists:
                granted = conn.execute(
                    "SELECT has_sequence_privilege('billingqa_app', 'approval_request_id_seq', 'USAGE')"
                ).fetchone()[0]
                assert granted is True
            # P2-07：恢复 USER / GLOBAL / PROJECT 令牌迁移往返断言。
            conn.execute(
                "INSERT INTO sys_role (code, name, data_scope, is_system, status, scope, created_at, updated_at) "
                "VALUES ('SYSTEM_ADMIN', '系统管理员', 'ALL', true, 'ACTIVE', 'PLATFORM', now(), now()) RETURNING id"
            )
            admin_role = conn.execute(
                "SELECT id FROM sys_role WHERE code = 'SYSTEM_ADMIN'"
            ).fetchone()
            assert admin_role is not None
            conn.execute(
                "INSERT INTO agent_domain (code, name, is_active, created_at, updated_at) "
                "VALUES ('mig-dom', '迁移域', true, now(), now())"
            )
            dom_id = conn.execute(
                "SELECT id FROM agent_domain WHERE code = 'mig-dom'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO project (domain_id, code, name, stage, is_active, created_at, updated_at) "
                "VALUES (%s, 'mig-dom-dev', '迁移开发', 'DEV', true, now(), now())",
                (dom_id,),
            )
            proj_id = conn.execute(
                "SELECT id FROM project WHERE code = 'mig-dom-dev'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO sys_user (username, username_lower, display_name, password_hash, status, "
                "must_change_password, token_version, failed_login_count, created_at, updated_at) "
                "VALUES ('mig_admin', 'mig_admin', 'mig', 'x', 'ACTIVE', false, 1, 0, now(), now())"
            )
            user_id = conn.execute(
                "SELECT id FROM sys_user WHERE username = 'mig_admin'"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO sys_user_role (user_id, role_id, created_at) VALUES (%s, %s, now())",
                (user_id, admin_role[0]),
            )
            for scope_type, project_value in (
                ("USER", None),
                ("GLOBAL", None),
                ("PROJECT", proj_id),
            ):
                conn.execute(
                    "INSERT INTO sys_api_token (user_id, project_id, name, token_prefix, token_hash, "
                    "scopes, scope_type, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, now())",
                    (
                        user_id,
                        project_value,
                        f"mig-{scope_type}",
                        f"ae_xx_{scope_type[:4]}",
                        f"h{scope_type}",
                        '["case:read"]',
                        scope_type,
                    ),
                )
        command.downgrade(cfg, "c3f7a9e1d5b2")
        with psycopg.connect(f"{psycopg_prefix}{tmp_db}{suffix}") as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
                )
            }
            assert "approval_request" not in tables
            assert "case_promotion" in tables
            assert {
                "project_join_request",
                "domain_registration_request",
            }.isdisjoint(tables)
            # 存量 USER / GLOBAL 令牌（project_id 为空）在恢复 NOT NULL 前被清理；PROJECT 令牌保留。
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM sys_api_token WHERE project_id IS NULL"
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute("SELECT COUNT(*) FROM sys_api_token").fetchone()[0] == 1
            )
            nullable = conn.execute(
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_name = 'sys_api_token' AND column_name = 'project_id'"
            ).fetchone()[0]
            assert nullable == "NO"
        command.upgrade(cfg, "head")
        with psycopg.connect(f"{psycopg_prefix}{tmp_db}{suffix}") as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema='public'"
                )
            }
            assert "approval_request" in tables
            assert {
                "case_promotion",
                "project_join_request",
                "domain_registration_request",
            }.isdisjoint(tables)
            # PROJECT 令牌在往返后保留，project_id 恢复可空。
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM sys_api_token WHERE project_id IS NOT NULL"
                ).fetchone()[0]
                == 1
            )
            nullable = conn.execute(
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_name = 'sys_api_token' AND column_name = 'project_id'"
            ).fetchone()[0]
            assert nullable == "YES"
            from alembic.script import ScriptDirectory

            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == ScriptDirectory.from_config(cfg).get_heads()[0]
    finally:
        with psycopg.connect(admin_db_url.replace("+psycopg", ""), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{tmp_db}"')


# =========================================================================== #
# FIX-02
# =========================================================================== #
async def test_fix02_restricted_global_token_cannot_create_system_admin() -> None:
    """P0-04：仅持 user:read / user:write 的 ae_adm_ 令牌不得创建 SYSTEM_ADMIN 账号或分配超管角色。"""
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        await _make_user(db, f"fix02_adm_{sfx}", platform_roles=("SYSTEM_ADMIN",))
        adm_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"fix02_adm_{sfx}"))).scalar_one()
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        created_ids: list[int] = []
        try:
            _, adm = await _login(client, f"fix02_adm_{sfx}")
            sys_role = await _get_role_id(client, adm, "SYSTEM_ADMIN")
            member_role = await _get_role_id(client, adm, "PLATFORM_MEMBER")
            resp = await client.post("/auth/tokens", headers=adm, json={"name": "restricted", "scopes": ["user:read", "user:write"], "scope_type": "GLOBAL", "expires_in_days": 1})
            assert resp.status_code == 201, resp.text
            tok_id, raw = resp.json()["id"], resp.json()["token"]
            h = {"Authorization": f"Bearer {raw}"}
            # /auth/me 不得泄漏持有人超管全量权限 / 管理员身份（仅按 scopes 收敛）
            me = (await client.get("/auth/me", headers=h)).json()
            assert me["permissions"] == ["user:read", "user:write"] and me["role"] != "SYSTEM_ADMIN"
            assert (await client.get("/users", headers=h)).status_code == 200
            # 攻击 1：用受限令牌创建带 SYSTEM_ADMIN 角色的账号 → 403
            resp = await client.post("/users", headers=h, json={"username": f"fix02_pwn_{sfx}", "display_name": "pwn", "password": PASSWORD, "role_ids": [sys_role]})
            assert resp.status_code == 403, resp.text
            # 合法：不带角色创建账号（服务端强绑 PLATFORM_MEMBER）→ 201
            resp = await client.post("/users", headers=h, json={"username": f"fix02_ok_{sfx}", "display_name": "ok", "password": PASSWORD})
            assert resp.status_code == 201, resp.text
            created_id = int(resp.json()["id"])
            created_ids.append(created_id)
            assert [r["code"] for r in resp.json()["roles"]] == ["PLATFORM_MEMBER"]
            # 攻击 2：受限令牌（无 role:assign）分配任何角色 → 403
            resp = await client.put(f"/users/{created_id}/roles", headers=h, json={"role_ids": [sys_role]})
            assert resp.status_code == 403, resp.text
            assert (await client.put(f"/users/{created_id}/roles", headers=h, json={"role_ids": [member_role]})).status_code == 403
            # 攻击 3：即便补上 role:assign，仍不得分配 SYSTEM_ADMIN（超出 token.scopes 的权限子集）→ 403
            resp = await client.post("/auth/tokens", headers=adm, json={"name": "assigner", "scopes": ["user:read", "user:write", "role:assign"], "scope_type": "GLOBAL", "expires_in_days": 1})
            assert resp.status_code == 201, resp.text
            assigner_id, assigner_raw = int(resp.json()["id"]), resp.json()["token"]
            ah = {"Authorization": f"Bearer {assigner_raw}"}
            assert (await client.put(f"/users/{created_id}/roles", headers=ah, json={"role_ids": [sys_role]})).status_code == 403
            assert (await client.put(f"/users/{created_id}/roles", headers=ah, json={"role_ids": [member_role]})).status_code == 200
            async with open_bypass_session() as db:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == assigner_id))
                await db.commit()
            # 受限令牌不得触碰令牌管理接口（不得自举）
            assert (await client.get("/auth/tokens", headers=h)).status_code == 403
            assert (await client.delete(f"/auth/tokens/{tok_id}", headers=h)).status_code == 403
            async with open_bypass_session() as db:
                created = (await db.execute(select(SysUser).where(SysUser.username == f"fix02_pwn_{sfx}"))).scalar_one_or_none()
                assert created is None, "越权创建的 SYSTEM_ADMIN 账号不得落库"
        finally:
            await _purge_users([adm_id, *created_ids])


async def test_fix02_token_write_audit_records_real_actor_and_token_id(rbac_world: dict) -> None:  # noqa: F811
    """P0-07：PAT / MCP 令牌发起的写操作审计必须记录真实 actor_id / actor_username / token_id（绝非 anonymous）。"""
    from agent_eval.core.audit import match_mutation_rule

    sfx = uuid.uuid4().hex[:6]
    runner_id = int(rbac_world["ids"]["runner"])
    async with open_bypass_session() as db:
        bill_dev = (await _project(db, "ask-bill-dev")).id
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        _, runner = await _login(client, rbac_world["runner"])
        resp = await client.post("/auth/tokens", headers=runner, json={"name": "audit-probe", "scopes": ["environment:write", "environment:read"], "scope_type": "PROJECT", "project_id": bill_dev, "expires_in_days": 30})
        assert resp.status_code == 201, resp.text
        tok_id, raw = int(resp.json()["id"]), resp.json()["token"]
        h = {"Authorization": f"Bearer {raw}", "X-Project-Id": str(bill_dev)}
        try:
            resp = await client.post("/environments", headers=h, json={"code": f"FIX02-AUDIT-{sfx}", "name": "audit probe", "base_url": "http://127.0.0.1:9", "visibility": "PERSONAL"})
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                rows = (
                    await db.execute(
                        select(SysAuditLog).where(SysAuditLog.action == "environment.create").order_by(SysAuditLog.id.desc()).limit(10)
                    )
                ).scalars().all()
            row = next(r for r in rows if (r.detail or {}).get("token_id") == tok_id)
            assert row.actor_id == runner_id and row.actor_username == rbac_world["runner"]
            assert row.actor_username != "anonymous" and row.detail["token_id"] == tok_id
            assert row.project_id == bill_dev and row.success is True
            # write_audit(user=令牌用户) 同样自动附带 token_id；add_audit 亦然
            from agent_eval.core.audit import write_audit
            from agent_eval.core.context import CurrentUser

            async with open_bypass_session() as db:
                write_audit(db, project_id=bill_dev, user=CurrentUser(id=runner_id, username="probe", display_name="p", roles=frozenset(), permissions=frozenset(), is_admin=False, is_pat=True, token_id=424242), action="probe.token", resource="probe", resource_id=1)
                await db.flush()
                probe = (await db.execute(select(SysAuditLog).where(SysAuditLog.action == "probe.token"))).scalar_one()
                assert probe.detail["token_id"] == 424242 and probe.actor_username == "probe"
                await db.rollback()
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == tok_id))
                await db.execute(delete(Environment).where(Environment.code == f"FIX02-AUDIT-{sfx}"))
                await db.commit()
    # /ops 清理路由与审计规则严格匹配
    assert match_mutation_rule("POST", "/ops/maintenance/cleanup/run") == ("maintenance_run", "-", "ops.cleanup")
    assert match_mutation_rule("POST", "/maintenance/cleanup/run") == ("maintenance_run", "-", "maintenance.cleanup")


async def test_fix02_pat_rejected_from_identity_sensitive_apis(rbac_world: dict) -> None:  # noqa: F811
    """P1-3：ae_pat_ 直调目录 / 申请 / 邀请码 / 新域注册 / 令牌接口一律 403。"""
    async with open_bypass_session() as db:
        bill_qa = (await _project(db, "ask-bill-qa")).id
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        _, lead = await _login(client, rbac_world["qa_lead"])
        resp = await client.post("/auth/tokens", headers=lead, json={"name": "pat-probe", "scopes": ["case:read"], "scope_type": "USER", "allowed_project_ids": [bill_qa], "expires_in_days": 30})
        assert resp.status_code == 201, resp.text
        tok_id, raw = int(resp.json()["id"]), resp.json()["token"]
        h = {"Authorization": f"Bearer {raw}", "X-Project-Id": str(bill_qa)}
        try:
            assert (await client.get("/workspaces/directory", headers=h)).status_code == 403
            assert (await client.post("/workspaces/invites/redeem", headers=h, json={"code": "ABCDEFGHIJ"})).status_code == 403
            assert (await client.post(f"/workspaces/projects/{bill_qa}/tokens", headers=h, json={"name": "x", "scopes": ["case:read"]})).status_code == 403
            assert (await client.get(f"/workspaces/projects/{bill_qa}/tokens", headers=h)).status_code == 403
            assert (await client.get("/auth/tokens", headers=h)).status_code == 403
            assert (await client.delete(f"/auth/tokens/{tok_id}", headers=h)).status_code == 403
            assert (await client.post("/auth/tokens", headers=h, json={"name": "x", "scopes": ["case:read"], "scope_type": "PROJECT", "project_id": bill_qa})).status_code == 403
            # ARCH-009 P2-17：PAT 不得审批 ACCESS 类申请。
            async with open_bypass_session() as db:
                approval = DomainRegistrationRequest(
                    kind="JOIN_PROJECT",
                    category="ACCESS",
                    status="PENDING",
                    target_scope="PROJECT",
                    target_project_id=int(bill_qa),
                    resource_type="project_member",
                    requested_by_id=int(rbac_world["ids"]["runner"]),
                    requested_by_name=rbac_world["runner"],
                    title="PAT 审批边界",
                    dedupe_key=f"PAT-ACCESS:{uuid.uuid4().hex}",
                )
                db.add(approval)
                await db.commit()
                pat_approval_id = int(approval.id)
            try:
                assert (
                    await client.post(
                        f"/approvals/{pat_approval_id}/approve",
                        headers=h,
                        json={"comment": "pat should fail"},
                    )
                ).status_code == 403
            finally:
                async with open_bypass_session() as db:
                    await db.execute(
                        delete(DomainRegistrationRequest).where(
                            DomainRegistrationRequest.id == pat_approval_id
                        )
                    )
                    await db.commit()
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == tok_id))
                await db.commit()


def test_fix02_validate_scopes_rejects_forbidden_wildcards() -> None:
    """P1-2：通配符展开后命中 PAT_FORBIDDEN_PERMISSIONS 一律 422；project:tokens:self 也被禁止。"""
    from agent_eval.core.permissions import PAT_FORBIDDEN_PERMISSIONS
    from agent_eval.services.auth.tokens import expand_scopes, validate_scopes

    assert "project:tokens:self" in PAT_FORBIDDEN_PERMISSIONS
    for bad in (["user:*"], ["ops:*"], ["role:*"], ["domain:*"], ["audit:*"], ["grader:*"], ["project:*"], ["case:read", "project:tokens:self"], ["case:*", "user:read"]):
        with pytest.raises(Ve):
            validate_scopes(bad, scope_type="USER")
        with pytest.raises(Ve):
            validate_scopes(bad, scope_type="PROJECT")
    assert validate_scopes(["case:*", "task:read"], scope_type="USER") == ["case:*", "task:read"]
    assert expand_scopes(["case:*"]) == {c for c in ALL_PERMISSION_CODES if c.startswith("case:")}
    # GLOBAL 超管令牌允许平台权限通配符（运行时仍按 scopes 收敛）
    assert validate_scopes(["user:*", "ops:*"], scope_type="GLOBAL") == ["ops:*", "user:*"]


async def test_fix02_project_viewer_cannot_issue_or_use_user_pat(rbac_world: dict) -> None:  # noqa: F811
    """P1-1：PROJECT_VIEWER 禁签 USER PAT；运行时 USER PAT 进入仅持 VIEWER 的项目 403。"""
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        await _make_user(db, f"fix02_viewer_{sfx}", project_memberships=(("ask-plan-dev", "PROJECT_VIEWER"),))
        await _make_user(db, f"fix02_mixed_{sfx}", project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"), ("ask-bill-qa", "PROJECT_VIEWER")))
        viewer_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"fix02_viewer_{sfx}"))).scalar_one()
        mixed_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"fix02_mixed_{sfx}"))).scalar_one()
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            _, viewer = await _login(client, f"fix02_viewer_{sfx}")
            plan_dev = await _project_in(client, viewer, "ask-plan-dev")
            resp = await client.post("/auth/tokens", headers=viewer, json={"name": "v", "scopes": ["case:read"], "scope_type": "USER"})
            assert resp.status_code == 403, resp.text
            resp = await client.post("/auth/tokens", headers=viewer, json={"name": "v", "scopes": ["case:read"], "scope_type": "USER", "allowed_project_ids": [plan_dev]})
            assert resp.status_code == 403, resp.text
            resp = await client.post("/auth/tokens", headers=viewer, json={"name": "v", "scopes": ["case:read"], "scope_type": "PROJECT", "project_id": plan_dev})
            assert resp.status_code == 403, resp.text
            _, mixed = await _login(client, f"fix02_mixed_{sfx}")
            dev_id = await _project_in(client, mixed, "ask-bill-dev")
            resp = await client.post("/auth/tokens", headers=mixed, json={"name": "m", "scopes": ["case:read"], "scope_type": "USER", "allowed_project_ids": [dev_id], "expires_in_days": 30})
            assert resp.status_code == 201, resp.text
            tok_id, raw = int(resp.json()["id"]), resp.json()["token"]
            h = {"Authorization": f"Bearer {raw}"}
            qa_id = await _project_in(client, mixed, "ask-bill-qa")
            assert (await client.get("/cases", headers={**h, "X-Project-Id": str(dev_id)})).status_code == 200
            assert (await client.get("/cases", headers={**h, "X-Project-Id": str(qa_id)})).status_code == 403
            # 白名单仅指向 VIEWER 项目 → 签发 403
            resp = await client.post("/auth/tokens", headers=mixed, json={"name": "m2", "scopes": ["case:read"], "scope_type": "USER", "allowed_project_ids": [qa_id]})
            assert resp.status_code == 403, resp.text
            # 未绑定项目时 /auth/me 不泄漏持有人平台权限
            me = (await client.get("/auth/me", headers=h)).json()
            assert me["permissions"] == []
            async with open_bypass_session() as db:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == tok_id))
                await db.commit()
        finally:
            await _purge_users([viewer_id, mixed_id])


async def test_fix02_project_token_wildcard_overreach_and_expires_at(rbac_world: dict) -> None:  # noqa: F811
    """P1-4 / P1-5：通配符展开后超范围 422；expires_at 透传落库；不存在项目 404（而非 500）。"""
    async with open_bypass_session() as db:
        bill_dev = (await _project(db, "ask-bill-dev")).id
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        _, runner = await _login(client, rbac_world["runner"])
        # RUNNER 缺少 case:review / case:freeze / task:delete，通配符展开后超范围 → 422
        for wildcard in ("case:*", "task:*"):
            resp = await client.post("/auth/tokens", headers=runner, json={"name": "w", "scopes": [wildcard], "scope_type": "PROJECT", "project_id": bill_dev})
            assert resp.status_code == 422, (wildcard, resp.text)
        expires = (datetime.now() + timedelta(days=7)).replace(microsecond=0)
        resp = await client.post(f"/workspaces/projects/{bill_dev}/tokens", headers=runner, json={"name": "with-exp", "scopes": ["case:read"], "expires_at": expires.isoformat()})
        assert resp.status_code == 201, resp.text
        tok_id = int(resp.json()["id"])
        assert resp.json()["expires_at"] is not None
        assert datetime.fromisoformat(resp.json()["expires_at"]).replace(tzinfo=None) == expires
        resp = await client.post(f"/workspaces/projects/{bill_dev}/tokens", headers=runner, json={"name": "past", "scopes": ["case:read"], "expires_at": (datetime.now() - timedelta(days=1)).isoformat()})
        assert resp.status_code in {400, 422}, resp.text
        resp = await client.post("/workspaces/projects/999999999/tokens", headers=runner, json={"name": "x", "scopes": ["case:read"]})
        assert resp.status_code == 404, resp.text
        assert (await client.get("/workspaces/projects/999999999/tokens", headers=runner)).status_code == 404
        async with open_bypass_session() as db:
            await db.execute(delete(SysApiToken).where(SysApiToken.id == tok_id))
            await db.commit()


async def test_change_password_revokes_personal_tokens() -> None:
    """T34（MCP-16）：用户自行改密后，此前签发的 PROJECT / USER 令牌全部立即失效。"""
    sfx = uuid.uuid4().hex[:6]
    username = f"fix16_user_{sfx}"
    new_password = "Another-Str0ng-Passw0rd!"
    async with open_bypass_session() as db:
        user = await _make_user(db, username, project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),))
        user_id = int(user.id)
        bill_dev = (await _project(db, "ask-bill-dev")).id
        await db.commit()
    token_ids: list[int] = []
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
            _, headers = await _login(client, username)
            minted_project = await client.post(
                "/auth/tokens",
                headers=headers,
                json={"name": "p", "scopes": ["case:read"], "scope_type": "PROJECT", "project_id": bill_dev, "expires_in_days": 30},
            )
            minted_user = await client.post(
                "/auth/tokens",
                headers=headers,
                json={
                    "name": "u",
                    "scopes": ["case:read"],
                    "scope_type": "USER",
                    "allowed_project_ids": [bill_dev],
                    "expires_in_days": 30,
                },
            )
            assert minted_project.status_code == 201, minted_project.text
            assert minted_user.status_code == 201, minted_user.text
            raw_tokens = [minted_project.json()["token"], minted_user.json()["token"]]
            token_ids = [int(minted_project.json()["id"]), int(minted_user.json()["id"])]
            # 改密前两枚令牌均可用
            for raw in raw_tokens:
                usable = await client.get("/auth/me", headers={"Authorization": f"Bearer {raw}"})
                assert usable.status_code == 200, usable.text

            changed = await client.post(
                "/auth/change-password",
                headers=headers,
                json={"old_password": PASSWORD, "new_password": new_password},
            )
            assert changed.status_code == 200, changed.text

            # 改密后：REST 与 /mcp 均立即 401
            for raw in raw_tokens:
                rejected = await client.get("/auth/me", headers={"Authorization": f"Bearer {raw}"})
                assert rejected.status_code == 401, rejected.text
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=transport, base_url="http://t") as mcp_client,
            ):
                for raw in raw_tokens:
                    mcp = await mcp_client.post(
                        "/mcp",
                        headers={
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                            "MCP-Protocol-Version": "2025-06-18",
                            "Authorization": f"Bearer {raw}",
                        },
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
                    assert mcp.status_code == 401, mcp.text
                    assert mcp.json()["code"] == "MCP_PAT_INVALID"

            # 登录态本身不受影响：新密码可登录，旧密码失效
            relogin = await client.post(
                "/auth/login", json={"username": username, "password": new_password}
            )
            assert relogin.status_code == 200, relogin.text
            stale = await client.post(
                "/auth/login", json={"username": username, "password": PASSWORD}
            )
            assert stale.status_code in {400, 401, 403}, stale.text

        async with open_bypass_session() as db:
            revoked_at = (
                await db.execute(
                    select(SysApiToken.revoked_at).where(SysApiToken.id.in_(token_ids))
                )
            ).scalars().all()
            assert len(revoked_at) == 2
            assert all(revoked_at), revoked_at
    finally:
        async with open_bypass_session() as db:
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            await db.commit()
        await _purge_users([user_id])


async def test_personal_token_requires_expiry_and_user_token_requires_whitelist() -> None:
    """T10（MCP-09）：新签发的 PROJECT / USER 令牌必须带有效期；USER 令牌必须带非空白名单。"""
    sfx = uuid.uuid4().hex[:6]
    username = f"fix09_runner_{sfx}"
    token_ids: list[int] = []
    async with open_bypass_session() as db:
        await _make_user(db, username, project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"),))
        user_id = int(
            (await db.execute(select(SysUser.id).where(SysUser.username == username))).scalar_one()
        )
        bill_dev = (await _project(db, "ask-bill-dev")).id
        await db.commit()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
            _, runner = await _login(client, username)
            rejected = [
                # 个人令牌不带有效期
                {"name": "no-expiry-project", "scopes": ["case:read"], "scope_type": "PROJECT", "project_id": bill_dev},
                # 多项目令牌不带白名单（空列表 = 全部项目，不再允许）
                {"name": "empty-whitelist", "scopes": ["case:read"], "scope_type": "USER", "expires_in_days": 30, "allowed_project_ids": []},
                # 多项目令牌不带有效期
                {"name": "no-expiry-user", "scopes": ["case:read"], "scope_type": "USER", "allowed_project_ids": [bill_dev]},
                # 有效期超过上限
                {"name": "too-long", "scopes": ["case:read"], "scope_type": "PROJECT", "project_id": bill_dev, "expires_at": (datetime.now() + timedelta(days=400)).isoformat()},
            ]
            for body in rejected:
                resp = await client.post("/auth/tokens", headers=runner, json=body)
                assert resp.status_code == 422, (body["name"], resp.text)

            minted = await client.post(
                "/auth/tokens",
                headers=runner,
                json={
                    "name": "valid-project",
                    "scopes": ["case:read"],
                    "scope_type": "PROJECT",
                    "project_id": bill_dev,
                    "expires_in_days": 30,
                },
            )
            assert minted.status_code == 201, minted.text
            assert minted.json()["expires_at"] is not None
            token_ids.append(int(minted.json()["id"]))

            # 项目令牌签发端点同样必须带有效期（支持按天数声明）
            missing = await client.post(
                f"/workspaces/projects/{bill_dev}/tokens", headers=runner, json={"name": "x", "scopes": ["case:read"]}
            )
            assert missing.status_code == 422, missing.text
            project_minted = await client.post(
                f"/workspaces/projects/{bill_dev}/tokens",
                headers=runner,
                json={"name": "with-expiry", "scopes": ["case:read"], "expires_in_days": 7},
            )
            assert project_minted.status_code == 201, project_minted.text
            assert project_minted.json()["expires_at"] is not None
            token_ids.append(int(project_minted.json()["id"]))
    finally:
        async with open_bypass_session() as db:
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            await db.commit()
        await _purge_users([user_id])


async def test_legacy_user_token_without_whitelist_or_expiry_still_resolves() -> None:
    """T11（MCP-09）：存量「空白名单 + 无有效期」的 USER 令牌保持解析兼容，不断服。"""
    sfx = uuid.uuid4().hex[:6]
    username = f"fix09_legacy_{sfx}"
    raw = f"ae_pat_{uuid.uuid4().hex}{uuid.uuid4().hex[:32]}"
    async with open_bypass_session() as db:
        await _make_user(
            db,
            username,
            project_memberships=(("ask-bill-dev", "PROJECT_RUNNER"), ("ask-bill-qa", "PROJECT_RUNNER")),
        )
        user_id = int(
            (await db.execute(select(SysUser.id).where(SysUser.username == username))).scalar_one()
        )
        bill_dev = (await _project(db, "ask-bill-dev")).id
        bill_qa = (await _project(db, "ask-bill-qa")).id
        token = SysApiToken(
            user_id=user_id,
            project_id=None,
            name="legacy-user-token",
            token_prefix=raw[:16],
            token_hash=hashlib.sha256(raw.encode()).hexdigest(),
            scopes=["case:read"],
            scope_type="USER",
            allowed_project_ids=None,
            expires_at=None,
        )
        db.add(token)
        await db.commit()
        token_id = int(token.id)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
            headers = {"Authorization": f"Bearer {raw}"}
            # 存量令牌未声明白名单：仍跟随本人全部有权项目
            for project_id in (bill_dev, bill_qa):
                resp = await client.get("/cases", headers={**headers, "X-Project-Id": str(project_id)})
                assert resp.status_code == 200, resp.text
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            await db.commit()
        await _purge_users([user_id])


async def test_fix02_domain_manage_role_and_auditor_without_platform_admin() -> None:
    """P1-6 / P1-7：带 domain:manage 的自定义平台角色可建域改域；PLATFORM_AUDITOR 无需 X-Project-Id 查审计。"""
    sfx = uuid.uuid4().hex[:6]
    code = f"DOMAIN_MGR_{sfx.upper()}"
    domain_code = f"fix02-{sfx}"
    async with open_bypass_session() as db:
        role = SysRole(code=code, name="域管理员", is_system=False, status="ACTIVE", scope="PLATFORM")
        db.add(role)
        await db.flush()
        for perm_code in ("domain:manage", "user:read", "audit:read"):
            perm = (await db.execute(select(SysPermission).where(SysPermission.code == perm_code))).scalar_one()
            await db.execute(sys_role_permission.insert().values(role_id=role.id, permission_id=perm.id))
        await db.commit()
        await _make_user(db, f"fix02_dmgr_{sfx}", platform_roles=(code,))
        await _make_user(db, f"fix02_auditor_{sfx}", platform_roles=("PLATFORM_AUDITOR",))
        mgr_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"fix02_dmgr_{sfx}"))).scalar_one()
        auditor_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"fix02_auditor_{sfx}"))).scalar_one()
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            _, mgr = await _login(client, f"fix02_dmgr_{sfx}")
            resp = await client.post("/workspaces/domains", headers=mgr, json={"code": domain_code, "name": "修复验证域"})
            assert resp.status_code == 201, resp.text
            did = resp.json()["domain"]["id"]
            resp = await client.patch(f"/workspaces/domains/{did}", headers=mgr, json={"description": "updated"})
            assert resp.status_code == 200 and resp.json()["description"] == "updated"
            _, auditor = await _login(client, f"fix02_auditor_{sfx}")
            assert (await client.post("/workspaces/domains", headers=auditor, json={"code": f"no-{sfx}", "name": "x"})).status_code == 403
            assert (await client.get("/audit-logs", headers=auditor)).status_code == 200
            assert (await client.get("/audit-logs", headers=auditor, params={"scope": "all"})).status_code == 200
        finally:
            await _purge_users([mgr_id, auditor_id])
            async with open_bypass_session() as db:
                dom = (await db.execute(select(AgentDomain).where(AgentDomain.code == domain_code))).scalar_one_or_none()
                if dom is not None:
                    await db.execute(delete(ProjectMember).where(ProjectMember.project_id.in_(select(Project.id).where(Project.domain_id == dom.id))))
                    await db.execute(delete(Project).where(Project.domain_id == dom.id))
                    await db.execute(delete(DomainMember).where(DomainMember.domain_id == dom.id))
                    await db.delete(dom)
                role = (await db.execute(select(SysRole).where(SysRole.code == code))).scalar_one_or_none()
                if role is not None:
                    await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == role.id))
                    await db.delete(role)
                await db.commit()


async def test_fix02_domain_role_grant_cannot_exceed_actor_permissions() -> None:
    """P1-8：域成员增改 / 域邀请码签发不得授予超出操作者自身权限（含派生 DEV/QA 权限）的领域角色。"""
    sfx = uuid.uuid4().hex[:6]
    code = f"DOMAIN_LIMITED_{sfx.upper()}"
    async with open_bypass_session() as db:
        viewer_role = await _role(db, "PROJECT_VIEWER")
        limited = SysRole(code=code, name="受限域管理员", is_system=False, status="ACTIVE", scope="DOMAIN", dev_role_id=viewer_role.id, qa_role_id=viewer_role.id)
        db.add(limited)
        await db.flush()
        for perm_code in ("domain:read", "domain:members:manage"):
            perm = (await db.execute(select(SysPermission).where(SysPermission.code == perm_code))).scalar_one()
            await db.execute(sys_role_permission.insert().values(role_id=limited.id, permission_id=perm.id))
        await db.commit()
        await _make_user(db, f"fix02_limited_{sfx}", domain_memberships=(("ask-plan", code),))
        await _make_user(db, f"fix02_target_{sfx}")
        limited_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"fix02_limited_{sfx}"))).scalar_one()
        target_id = (await db.execute(select(SysUser.id).where(SysUser.username == f"fix02_target_{sfx}"))).scalar_one()
        plan = await _domain(db, "ask-plan")
        owner_role = await _role(db, "DOMAIN_OWNER")
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        try:
            _, limited_h = await _login(client, f"fix02_limited_{sfx}")
            resp = await client.post(f"/workspaces/domains/{plan.id}/members", headers=limited_h, json={"user_id": target_id, "role_id": owner_role.id})
            assert resp.status_code == 403, resp.text
            resp = await client.post(f"/workspaces/domains/{plan.id}/invites", headers=limited_h, json={"role_id": owner_role.id})
            assert resp.status_code == 403, resp.text
            # 授予与自身等价的角色 → 201
            resp = await client.post(f"/workspaces/domains/{plan.id}/members", headers=limited_h, json={"user_id": target_id, "role_id": limited.id})
            assert resp.status_code == 201, resp.text
            resp = await client.post(f"/workspaces/domains/{plan.id}/invites", headers=limited_h, json={"role_id": limited.id})
            assert resp.status_code == 201, resp.text
        finally:
            await _purge_users([limited_id, target_id])
            async with open_bypass_session() as db:
                await db.execute(delete(ProjectInvite).where(ProjectInvite.domain_id == plan.id))
                await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == limited.id))
                await db.execute(delete(SysRole).where(SysRole.id == limited.id))
                await db.commit()


async def test_fix02_domain_role_change_bumps_token_version_and_tokens() -> None:
    """P1-9：派生关系变更与域角色变更均递增 token_version 并同步吊销失去资格的 PAT。"""
    sfx = uuid.uuid4().hex[:6]
    code = f"DOMAIN_DERIVED_{sfx.upper()}"
    async with open_bypass_session() as db:
        owner_role = await _role(db, "PROJECT_OWNER")
        viewer_role = await _role(db, "PROJECT_VIEWER")
        role = SysRole(code=code, name="可派生域角色", is_system=False, status="ACTIVE", scope="DOMAIN", dev_role_id=owner_role.id, qa_role_id=owner_role.id)
        db.add(role)
        await db.flush()
        perm = (await db.execute(select(SysPermission).where(SysPermission.code == "domain:read"))).scalar_one()
        await db.execute(sys_role_permission.insert().values(role_id=role.id, permission_id=perm.id))
        await db.commit()
        await _make_user(db, f"fix02_dmember_{sfx}", domain_memberships=(("ask-bill", code),))
        uid = (await db.execute(select(SysUser.id).where(SysUser.username == f"fix02_dmember_{sfx}"))).scalar_one()
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        admin = await _admin_headers(client)
        try:
            _, member = await _login(client, f"fix02_dmember_{sfx}")
            bill_dev = await _project_in(client, member, "ask-bill-dev")
            resp = await client.post("/auth/tokens", headers=member, json={"name": "p", "scopes": ["case:read"], "scope_type": "PROJECT", "project_id": bill_dev, "expires_in_days": 30})
            assert resp.status_code == 201, resp.text
            tok_id = int(resp.json()["id"])
            # 修改派生关系：PROJECT_OWNER → PROJECT_VIEWER（失去 tokens:self）→ token_version 递增 + PAT 吊销
            resp = await client.patch(f"/roles/{role.id}", headers=admin, json={"dev_role_id": viewer_role.id, "qa_role_id": viewer_role.id, "update_derived_roles": True})
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(SysUser, uid)).token_version == 2
                assert (await db.get(SysApiToken, tok_id)).revoked_at is not None
            assert (await client.get("/auth/me", headers=member)).status_code == 401
            _, member = await _login(client, f"fix02_dmember_{sfx}")
            # R2-A07：等价权限集合的域角色切换（自定义域角色已派生 PROJECT_VIEWER 且同样只读，
            # 与 DOMAIN_VIEWER 权限快照一致）不构成降权，不递增 token_version、不踢出会话。
            viewer_dom = await _get_role_id(client, admin, "DOMAIN_VIEWER")
            bill_domain = await _domain_id(client, admin, "ask-bill")
            resp = await client.put(f"/users/{uid}/domain-roles", headers=admin, json={"assignments": [{"domain_id": bill_domain, "role_id": viewer_dom}]})
            assert resp.status_code == 200, resp.text
            async with open_bypass_session() as db:
                assert (await db.get(SysUser, uid)).token_version == 2
            assert (await client.get("/auth/me", headers=member)).status_code == 200
        finally:
            await _purge_users([uid])
            async with open_bypass_session() as db:
                await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id == role.id))
                await db.execute(delete(SysRole).where(SysRole.id == role.id))
                await db.commit()


async def test_fix02_rate_limit_consume_is_atomic() -> None:
    """P1-10：consume_rate_limit 单次原子占用，并发 5 次仅 limit 次放行（无 check-then-hit 竞态）。"""
    from agent_eval.core.control_store import control_store

    identity = f"pytest-{uuid.uuid4().hex}"
    results = await asyncio.gather(*(control_store.consume_rate_limit("pytest_atomic", identity, limit=2, window_seconds=60) for _ in range(5)))
    assert sum(1 for r in results if r) == 2
    assert await control_store.consume_rate_limit("pytest_atomic", None, limit=2, window_seconds=60) is True
    assert await control_store.consume_rate_limit("pytest_atomic", "other", limit=0, window_seconds=60) is True


# =========================================================================== #
# FIX-07（审计尾项）：单次 PUT「PERSONAL -> SHARED 且 allow_dev_debug=true」不得被误拦
# =========================================================================== #
async def test_fix07_single_put_personal_to_shared_with_allow_dev_debug(rbac_world: dict) -> None:  # noqa: F811
    """QA 维护者（持 env:manage_shared）把本人 PERSONAL 环境在一次 PUT 内切为 SHARED 并开启 allow_dev_debug 应 200。

    回归点：``_assert_cross_stage_flags`` 曾先于 ``_assert_visibility_transition`` 执行并按 *旧* 可见性
    （PERSONAL）判定，导致合法的组合更新被 403 误拦；无 env:manage_shared 与 DEV 阶段仍必须 403。
    """
    sfx = uuid.uuid4().hex[:6]
    maint_name, runner_name, dev_maint_name = f"fix07_qa_maint_{sfx}", f"fix07_qa_runner_{sfx}", f"fix07_dev_maint_{sfx}"
    async with open_bypass_session() as db:
        await _make_user(db, maint_name, project_memberships=(("ask-bill-qa", "PROJECT_MAINTAINER"),))
        await _make_user(db, runner_name, project_memberships=(("ask-bill-qa", "PROJECT_RUNNER"),))
        await _make_user(db, dev_maint_name, project_memberships=(("ask-bill-dev", "PROJECT_MAINTAINER"),))
        ids = [
            int((await db.execute(select(SysUser.id).where(SysUser.username == name))).scalar_one())
            for name in (maint_name, runner_name, dev_maint_name)
        ]
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        _, maint = await _login(client, maint_name)
        _, runner = await _login(client, runner_name)
        _, dev_maint = await _login(client, dev_maint_name)
        maint = {**maint, "X-Project-Id": str(await _project_in(client, maint, "ask-bill-qa"))}
        runner = {**runner, "X-Project-Id": maint["X-Project-Id"]}
        dev_maint = {**dev_maint, "X-Project-Id": str(await _project_in(client, dev_maint, "ask-bill-dev"))}
        created: list[int] = []
        try:
            base = {"code": f"FIX07-QA-{sfx}", "name": "fix07 personal", "base_url": "http://127.0.0.1:65531", "visibility": "PERSONAL"}
            resp = await client.post("/environments", headers=maint, json=base)
            assert resp.status_code == 200, resp.text
            created.append(resp.json()["id"])
            assert resp.json()["visibility"] == "PERSONAL" and resp.json()["allow_dev_debug"] is False

            # 单次 PUT：PERSONAL -> SHARED 且同时开启 allow_dev_debug（维护者，QA 阶段）
            resp = await client.put(f"/environments/{created[0]}", headers=maint, json={"visibility": "SHARED", "allow_dev_debug": True})
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["visibility"] == "SHARED" and body["allow_dev_debug"] is True
            async with open_bypass_session() as db:
                row = await db.get(Environment, created[0])
                assert row.visibility == "SHARED" and row.allow_dev_debug is True and row.owner_user_id is None

            # 反向：单次 PUT SHARED -> PERSONAL 时 allow_dev_debug 被强制关闭而不是 403
            resp = await client.put(f"/environments/{created[0]}", headers=maint, json={"visibility": "PERSONAL"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["visibility"] == "PERSONAL" and resp.json()["allow_dev_debug"] is False

            # 无 env:manage_shared 的执行者：同样的组合更新仍被 403，且状态未变
            resp = await client.post("/environments", headers=runner, json={**base, "code": f"FIX07-QA-R-{sfx}", "name": "fix07 runner"})
            assert resp.status_code == 200, resp.text
            created.append(resp.json()["id"])
            resp = await client.put(f"/environments/{created[1]}", headers=runner, json={"visibility": "SHARED", "allow_dev_debug": True})
            assert resp.status_code == 403, resp.text
            async with open_bypass_session() as db:
                row = await db.get(Environment, created[1])
                assert row.visibility == "PERSONAL" and row.allow_dev_debug is False

            # DEV 阶段：维护者即便切 SHARED 也不允许开启 allow_dev_debug
            resp = await client.post("/environments", headers=dev_maint, json={**base, "code": f"FIX07-DEV-{sfx}", "name": "fix07 dev"})
            assert resp.status_code == 200, resp.text
            created.append(resp.json()["id"])
            resp = await client.put(f"/environments/{created[2]}", headers=dev_maint, json={"visibility": "SHARED", "allow_dev_debug": True})
            assert resp.status_code == 403, resp.text
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(Environment).where(Environment.id.in_(created)))
                await db.commit()
            await _purge_users(ids)
