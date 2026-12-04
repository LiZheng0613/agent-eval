"""ARCH-001 审计修复回归（FIX-01 / FIX-02）：迁移可逆性、入项唯一索引、令牌 / 审计 / 权限边界。

覆盖审计缺陷：P0-04（受限 ``bqb_adm_`` 越权建超管）、P0-07（MCP 令牌写审计 anonymous）、
P0-08a（迁移 downgrade 必炸 / 删历史列）、P0-08b（同域多项目入项 500）与 FIX-02 的
P1-1 ~ P1-10（PAT 鉴权边界、通配符展开、域角色授予防线、token_version 同步、原子限流）。
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, select

from billing_qa.core.exceptions import ValidationError as Ve
from billing_qa.core.permissions import ALL_PERMISSION_CODES, DOMAIN_ROLE_PERMISSIONS, PROJECT_ROLE_PERMISSIONS
from billing_qa.db.migrations import BACKEND_ROOT
from billing_qa.db.session import open_bypass_session
from billing_qa.main import app
from billing_qa.models.environment import Environment
from billing_qa.models.user import SysAuditLog, SysPermission, SysRole, SysUser, sys_role_permission, sys_user_role
from billing_qa.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectJoinRequest,
    ProjectMember,
    SysApiToken,
)
from test_rbac_and_onboarding import PASSWORD, _admin_headers, _domain, _get_role_id, _login, _make_user, _project, _role, rbac_world  # noqa: F401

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
async def test_fix01_same_domain_two_projects_pending_201_and_duplicate_409(rbac_world: dict) -> None:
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
                "/workspaces/join-requests",
                headers=h,
                json={"target_type": "PROJECT", "requested_role_id": runner_role.id, "project_id": bill_dev.id, "reason": "加入 DEV"},
            )
            assert resp.status_code == 201, resp.text
            # 目录：仅 ask-bill-dev 标记 pending；ask-bill-qa 与整个 ask-bill 域不得被标记
            directory = (await client.get("/workspaces/directory", headers=h)).json()
            assert next(p for p in directory["projects"] if p["id"] == bill_dev.id)["pending"] is True
            assert next(p for p in directory["projects"] if p["id"] == bill_qa.id)["pending"] is False
            assert next(d for d in directory["domains"] if d["id"] == bill_dev.domain_id)["pending"] is False
            # 同域第 2 个项目（QA）仍可提交 —— 旧的部分唯一索引会在此处 500
            resp = await client.post(
                "/workspaces/join-requests",
                headers=h,
                json={"target_type": "PROJECT", "requested_role_id": runner_role.id, "project_id": bill_qa.id, "reason": "加入 QA"},
            )
            assert resp.status_code == 201, resp.text
            assert resp.json()["created"][0]["domain_id"] == bill_dev.domain_id
            # 重复申请同一项目 → 409（而非 500）
            resp = await client.post(
                "/workspaces/join-requests",
                headers=h,
                json={"target_type": "PROJECT", "requested_role_id": runner_role.id, "project_id": bill_dev.id},
            )
            assert resp.status_code == 409, resp.text
            resp = await client.get("/workspaces/join-requests/my", headers=h)
            pending = [r for r in resp.json() if r["status"] == "PENDING"]
            assert {r["project_id"] for r in pending} == {bill_dev.id, bill_qa.id}
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(ProjectJoinRequest).where(ProjectJoinRequest.user_id == uid))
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
    """sys_role_permission 为空时同时回退 PROJECT_ROLE_PERMISSIONS / DOMAIN_ROLE_PERMISSIONS。"""
    assert "domain:asset_write" in DOMAIN_ROLE_PERMISSIONS["DOMAIN_OWNER"]
    assert "case:read" in PROJECT_ROLE_PERMISSIONS["PROJECT_VIEWER"]
    for rel in ("billing_qa/core/project_scope.py", "billing_qa/core/asset_scope.py"):
        assert "DOMAIN_ROLE_PERMISSIONS.get(role_code" in (BACKEND_ROOT / rel).read_text(encoding="utf-8")


async def test_fix01_real_migration_roundtrip_with_user_and_global_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """P0-08a：临时数据库中真实执行 upgrade → 写入 USER / GLOBAL / PROJECT 令牌 → downgrade → upgrade。

    downgrade 后 ``prompt_template.forked_from_id``（旧迁移创建）必须保留；重新 upgrade 后
    部分唯一索引谓词为新定义；``sys_api_token.project_id`` 恢复 NOT NULL。
    """
    import psycopg

    admin_url = os.environ.get("MIGRATION_DATABASE_URL") or ""
    if not admin_url:
        pytest.fail("需要 MIGRATION_DATABASE_URL 执行真实迁移往返验证")
    from alembic import command

    from billing_qa.core.config import settings
    from billing_qa.db.migrations import alembic_config

    match = re.match(r"^(postgresql(?:\+psycopg)?://[^/]+/)([^?]+)(.*)$", admin_url)
    assert match is not None, admin_url
    prefix, _base_db, suffix = match.groups()
    tmp_db = f"batch_test_mig_{uuid.uuid4().hex[:8]}"
    admin_db_url = f"{prefix}postgres{suffix}"
    tmp_url = f"{prefix}{tmp_db}{suffix}"
    psycopg_prefix = prefix.replace('+psycopg', '')
    with psycopg.connect(admin_db_url.replace("+psycopg", ""), autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{tmp_db}"')
    monkeypatch.setattr(settings, "migration_database_url", tmp_url)
    try:
        cfg = alembic_config()
        command.upgrade(cfg, "head")
        with psycopg.connect(f"{psycopg_prefix}{tmp_db}{suffix}") as conn:
            # 迁移链只建结构不灌种子：按最小列集写入内置超管角色 / 业务域 / 项目 / 持有人
            conn.execute(
                "INSERT INTO sys_role (code, name, data_scope, is_system, status, scope, created_at, updated_at) "
                "VALUES ('SYSTEM_ADMIN', '系统管理员', 'ALL', true, 'ACTIVE', 'PLATFORM', now(), now()) RETURNING id"
            )
            admin_role = conn.execute("SELECT id FROM sys_role WHERE code = 'SYSTEM_ADMIN'").fetchone()
            assert admin_role is not None
            conn.execute(
                "INSERT INTO agent_domain (code, name, is_active, created_at, updated_at) VALUES ('mig-dom', '迁移域', true, now(), now()) RETURNING id"
            )
            dom_id = conn.execute("SELECT id FROM agent_domain WHERE code = 'mig-dom'").fetchone()[0]
            conn.execute(
                "INSERT INTO project (domain_id, code, name, stage, is_active, created_at, updated_at) VALUES (%s, 'mig-dom-dev', '迁移开发', 'DEV', true, now(), now()) RETURNING id",
                (dom_id,),
            )
            proj_id = conn.execute("SELECT id FROM project WHERE code = 'mig-dom-dev'").fetchone()[0]
            conn.execute(
                "INSERT INTO sys_user (username, username_lower, display_name, password_hash, status, must_change_password, token_version, failed_login_count, created_at, updated_at) "
                "VALUES ('mig_admin', 'mig_admin', 'mig', 'x', 'ACTIVE', false, 1, 0, now(), now()) RETURNING id"
            )
            user_id = conn.execute("SELECT id FROM sys_user WHERE username = 'mig_admin'").fetchone()[0]
            conn.execute("INSERT INTO sys_user_role (user_id, role_id, created_at) VALUES (%s, %s, now())", (user_id, admin_role[0]))
            for scope_type, project_value in (("USER", None), ("GLOBAL", None), ("PROJECT", proj_id)):
                conn.execute(
                    "INSERT INTO sys_api_token (user_id, project_id, name, token_prefix, token_hash, scopes, scope_type, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, now())",
                    (user_id, project_value, f"mig-{scope_type}", f"bqb_xx_{scope_type[:4]}", f"h{scope_type}", '["case:read"]', scope_type),
                )
            fk = conn.execute(
                "SELECT 1 FROM information_schema.table_constraints WHERE constraint_name = 'fk_prompt_template_forked_from_id_prompt_template'"
            ).fetchone()
            assert fk is not None
        command.downgrade(cfg, "c3f7a9e1d5b2")
        with psycopg.connect(f"{psycopg_prefix}{tmp_db}{suffix}") as conn:
            cols = {row[0] for row in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'prompt_template'")}
            assert "forked_from_id" in cols, "downgrade 不得删除旧迁移创建的 forked_from_id"
            assert {"forked_from_version", "deprecated_at"}.isdisjoint(cols)
            # 存量 USER / GLOBAL 令牌（project_id 为空）在恢复 NOT NULL 前被清理；PROJECT 令牌保留
            assert conn.execute("SELECT COUNT(*) FROM sys_api_token WHERE project_id IS NULL").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM sys_api_token").fetchone()[0] == 1
            nullable = conn.execute(
                "SELECT is_nullable FROM information_schema.columns WHERE table_name = 'sys_api_token' AND column_name = 'project_id'"
            ).fetchone()[0]
            assert nullable == "NO"
        command.upgrade(cfg, "head")
        with psycopg.connect(f"{psycopg_prefix}{tmp_db}{suffix}") as conn:
            preds = dict(
                conn.execute(
                    "SELECT indexname, indexdef FROM pg_indexes WHERE indexname IN ('uq_join_request_pending_domain', 'uq_join_request_pending_project', 'ix_domain_registration_applicant', 'ix_join_request_project_status', 'ix_join_request_domain_status')"
                ).fetchall()
            )
            assert "= 'DOMAIN'::text" in preds["uq_join_request_pending_domain"]
            assert "= 'PROJECT'::text" not in preds["uq_join_request_pending_domain"]
            assert "= 'PROJECT'::text" in preds["uq_join_request_pending_project"]
            assert {"ix_domain_registration_applicant", "ix_join_request_project_status", "ix_join_request_domain_status"} <= set(preds)
            assert conn.execute("SELECT COUNT(*) FROM sys_api_token WHERE project_id IS NOT NULL").fetchone()[0] == 1
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "e5f7a9c3b1d2"
    finally:
        with psycopg.connect(admin_db_url.replace("+psycopg", ""), autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{tmp_db}"')


