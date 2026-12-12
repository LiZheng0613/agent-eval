"""全平台预制数据（角色权限、Seed 幂等与内置 Prompt 模板）重构回归测试。"""

from __future__ import annotations

import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete, func, select
from test_rbac_and_onboarding import _domain, _login, _make_user, _project, _role

from agent_eval.core.permissions import (
    ALL_PERMISSION_CODES,
    BUILTIN_ROLES,
    PermissionCode,
)
from agent_eval.db.seed import (
    CASE_AUTHOR_DEFAULT_CONTENT,
    JUDGE_DEFAULT_CONTENT,
    SELF_CHECK_DEFAULT_CONTENT,
    SIM_DEFAULT_CONTENT,
    extract_variables,
    seed_builtin_prompts,
)
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.enums import CaseType, InputType
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysRole, SysUser, sys_role_permission, sys_user_role
from agent_eval.models.workspace import AgentDomain, DomainMember, Project, ProjectMember
from agent_eval.services.auth.seed import sync_auth_seed


def test_builtin_roles_and_catalog_aligned_with_plan_a() -> None:
    """内置角色名称按 Plan A（DOMAIN=项目、PROJECT=团队）统一，且无未落地的幽灵权限码。"""
    role_map = {spec.code: spec for spec in BUILTIN_ROLES}
    assert role_map["DOMAIN_OWNER"].name == "项目负责人"
    assert role_map["DOMAIN_VIEWER"].name == "项目访客"
    assert role_map["PROJECT_OWNER"].name == "团队负责人"
    assert role_map["PROJECT_MAINTAINER"].name == "团队专家"
    assert role_map["PROJECT_RUNNER"].name == "团队成员"
    assert role_map["PROJECT_VIEWER"].name == "团队访客"

    assert PermissionCode.NOTIFICATION_SUBSCRIBE_SELF.value in role_map["PLATFORM_AUDITOR"].permissions
    assert PermissionCode.NOTIFICATION_READ.value in role_map["PLATFORM_AUDITOR"].permissions

    assert all(not code.startswith("telemetry_provider:") for code in ALL_PERMISSION_CODES)
    assert len(ALL_PERMISSION_CODES) == 71
    assert PermissionCode.TASK_TRIAGE.value in role_map["PROJECT_RUNNER"].permissions


def test_builtin_prompt_variables_and_author_contract() -> None:
    """4 套预制平台 Prompt 变量均真实存在，且编写助手覆盖 3 类用例与 8 类输入类型。"""
    sim_allowed = {
        "persona_description",
        "user_goal",
        "hidden_context",
        "current_turn",
        "max_turns",
        "remaining_turns",
        "is_first_turn",
        "is_last_turn",
        "chat_history",
        "last_assistant_reply",
        "initial_query",
        "case_name",
        "case_tags",
    }
    judge_allowed = {
        "case_type",
        "case_name",
        "case_code",
        "case_tags",
        "first_query",
        "final_answer",
        "user_goal",
        "persona_description",
        "request_variables",
        "chat_history",
        "raw_db_data",
        "expected_answer",
        "actual_turns",
        "max_turns",
        "termination_status",
    }
    self_check_allowed = {
        "case_name",
        "case_code",
        "case_type",
        "judge_total_score",
        "pass_threshold",
        "termination_status",
        "actual_turns",
        "max_turns",
        "judge_error_tags",
        "judge_reasons",
        "rule_failures",
        "expected_answer",
        "first_query",
        "chat_history",
        "final_answer",
    }
    author_allowed = {"user_request", "mode", "count", "calibers", "similar_cases"}

    assert set(extract_variables(SIM_DEFAULT_CONTENT)) <= sim_allowed
    assert set(extract_variables(JUDGE_DEFAULT_CONTENT)) <= judge_allowed
    assert set(extract_variables(SELF_CHECK_DEFAULT_CONTENT)) <= self_check_allowed
    assert set(extract_variables(CASE_AUTHOR_DEFAULT_CONTENT)) == author_allowed

    for case_type in (CaseType.SINGLE, CaseType.STATIC_MULTI, CaseType.DYNAMIC_MULTI):
        assert case_type.value in CASE_AUTHOR_DEFAULT_CONTENT
    for input_type in InputType:
        assert input_type.value in CASE_AUTHOR_DEFAULT_CONTENT
    assert "暂不支持" not in CASE_AUTHOR_DEFAULT_CONTENT


@pytest.mark.asyncio
@pytest.mark.postgres_rls
async def test_sync_auth_seed_preserves_custom_edits_on_editable_builtin_roles() -> None:
    """sync_auth_seed 默认保留管理员对内置角色的派生与权限改配；force_reset 可恢复基线。"""
    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        await db.commit()

        qa_lead = await _role(db, "DOMAIN_QA_LEAD")
        runner = await _role(db, "PROJECT_RUNNER")
        orig_qa_dev_role_id = qa_lead.dev_role_id
        orig_qa_qa_role_id = qa_lead.qa_role_id
        orig_runner_perm_ids = set(
            (
                await db.execute(
                    select(sys_role_permission.c.permission_id).where(
                        sys_role_permission.c.role_id == runner.id
                    )
                )
            ).scalars().all()
        )
        # 模拟管理员改动 DOMAIN_QA_LEAD 的 DEV 派生角色，以及删除 PROJECT_RUNNER 的一条权限
        qa_lead.dev_role_id = runner.id
        removed_perm_id = next(iter(orig_runner_perm_ids))
        await db.execute(
            delete(sys_role_permission).where(
                sys_role_permission.c.role_id == runner.id,
                sys_role_permission.c.permission_id == removed_perm_id,
            )
        )
        await db.commit()

        try:
            await sync_auth_seed(db)
            await db.commit()

            await db.refresh(qa_lead)
            assert qa_lead.dev_role_id == runner.id, "不应在启动 sync 时覆盖管理员自定义的派生角色"
            after_runner_perm_ids = set(
                (
                    await db.execute(
                        select(sys_role_permission.c.permission_id).where(
                            sys_role_permission.c.role_id == runner.id
                        )
                    )
                ).scalars().all()
            )
            assert removed_perm_id not in after_runner_perm_ids, "不应强制恢复管理员已取消的权限"
        finally:
            qa_lead.dev_role_id = orig_qa_dev_role_id
            qa_lead.qa_role_id = orig_qa_qa_role_id
            await sync_auth_seed(db, force_reset_builtin_roles=True)
            await db.commit()


@pytest.mark.asyncio
@pytest.mark.postgres_rls
async def test_domain_projects_manage_and_execution_export_enforced() -> None:
    """domain:projects:manage 可调整子团队配置；execution:export 可单独放行执行记录导出。"""
    sfx = uuid.uuid4().hex[:6]
    dom_mgr_name = f"dom_pmgr_{sfx}"
    exporter_name = f"exec_exp_{sfx}"
    dom_role_code = f"DOM_PMGR_{sfx.upper()}"
    proj_role_code = f"EXEC_EXP_{sfx.upper()}"

    created_user_ids: list[int] = []
    created_role_ids: list[int] = []
    case_id: int | None = None

    async with open_bypass_session() as db:
        await sync_auth_seed(db)
        viewer_role = await _role(db, "PROJECT_VIEWER")
        await _domain(db, "ask-bill")
        dev_proj = await _project(db, "ask-bill-dev")
        qa_proj = await _project(db, "ask-bill-qa")

        perm_rows = (
            await db.execute(select(SysRole))  # just flush sync first
        )
        _ = perm_rows
        from agent_eval.models.user import SysPermission

        perms = {
            row.code: row.id
            for row in (await db.execute(select(SysPermission))).scalars().all()
        }

        # 仅持 domain:read + domain:projects:manage 的自定义项目角色（团队派生为只读 PROJECT_VIEWER）
        dom_role = SysRole(
            code=dom_role_code,
            name=dom_role_code,
            scope="DOMAIN",
            status="ACTIVE",
            data_scope="ALL",
            dev_role_id=viewer_role.id,
            qa_role_id=viewer_role.id,
        )
        db.add(dom_role)
        # 仅持 case:read + execution:read + execution:export 的自定义团队角色（无 case:export）
        exp_role = SysRole(
            code=proj_role_code,
            name=proj_role_code,
            scope="PROJECT",
            status="ACTIVE",
            data_scope="ALL",
        )
        db.add(exp_role)
        await db.flush()
        created_role_ids.extend([dom_role.id, exp_role.id])

        from sqlalchemy import insert

        for code in ("domain:read", "domain:projects:manage"):
            await db.execute(
                insert(sys_role_permission).values(role_id=dom_role.id, permission_id=perms[code])
            )
        for code in ("case:read", "execution:read", "execution:export"):
            await db.execute(
                insert(sys_role_permission).values(role_id=exp_role.id, permission_id=perms[code])
            )

        await _make_user(db, dom_mgr_name, domain_memberships=(("ask-bill", dom_role_code),))
        await _make_user(db, exporter_name, project_memberships=(("ask-bill-dev", proj_role_code),))
        for uname in (dom_mgr_name, exporter_name):
            uid = (
                await db.execute(select(SysUser.id).where(SysUser.username == uname))
            ).scalar_one()
            created_user_ids.append(int(uid))

        case = TestCase(
            project_id=dev_proj.id,
            code=f"EXP-TEST-{sfx}",
            name="执行导出鉴权回归用例",
            case_type="SINGLE",
            priority="P2",
            query="查询余额",
            expected_answer="100",
        )
        db.add(case)
        await db.flush()
        case_id = int(case.id)
        orig_retention = dev_proj.task_retention_days
        await db.commit()

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t/api/v1"
        ) as client:
            _, mgr_headers = await _login(client, dom_mgr_name)
            _, exp_headers = await _login(client, exporter_name)

            # domain:projects:manage 可调整同项目 DEV/QA 团队配置
            patch_resp = await client.patch(
                f"/workspaces/projects/{dev_proj.id}",
                headers=mgr_headers,
                json={"task_retention_days": orig_retention},
            )
            assert patch_resp.status_code == 200, patch_resp.text

            # execution:export（无 domain:projects:manage）不可修改团队配置
            deny_patch = await client.patch(
                f"/workspaces/projects/{qa_proj.id}",
                headers={**exp_headers, "X-Project-Id": str(dev_proj.id)},
                json={"task_retention_days": 30},
            )
            assert deny_patch.status_code == 403

            # execution:export 可通过执行历史导出鉴权（无执行记录返回 422 业务校验而非 403）
            exp_resp = await client.get(
                f"/cases/{case_id}/export/executions",
                headers={**exp_headers, "X-Project-Id": str(dev_proj.id)},
                params={"format": "jsonl"},
            )
            assert exp_resp.status_code == 422, exp_resp.text
            assert "暂无可导出的执行记录" in exp_resp.text
            # 只有 domain:projects:manage + PROJECT_VIEWER（无 execution:export / case:export）仍应 403
            deny_exec_exp = await client.get(
                f"/cases/{case_id}/export/executions",
                headers={**mgr_headers, "X-Project-Id": str(dev_proj.id)},
                params={"format": "jsonl"},
            )
            assert deny_exec_exp.status_code == 403
            # 但不可导出用例 Excel（仍需 case:export）
            deny_case_exp = await client.get(
                "/cases/export",
                headers={**exp_headers, "X-Project-Id": str(dev_proj.id)},
            )
            assert deny_case_exp.status_code == 403
    finally:
        async with open_bypass_session() as db:
            if case_id is not None:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(created_user_ids)))
            await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(created_user_ids)))
            await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id.in_(created_user_ids)))
            await db.execute(delete(SysUser).where(SysUser.id.in_(created_user_ids)))
            await db.execute(delete(sys_role_permission).where(sys_role_permission.c.role_id.in_(created_role_ids)))
            await db.execute(delete(SysRole).where(SysRole.id.in_(created_role_ids)))
            await db.commit()


@pytest.mark.asyncio
@pytest.mark.postgres_rls
async def test_seed_builtin_prompts_upgrades_unmodified_v1_and_preserves_custom_v2() -> None:
    """seed_builtin_prompts 可升级未改动的系统 v1，同时保留管理员发布的活跃版本。"""
    async with open_bypass_session() as db:
        await seed_builtin_prompts(db)
        sim = (
            await db.execute(
                select(PromptTemplate).where(
                    PromptTemplate.code == "SIM_DEFAULT_USER",
                    PromptTemplate.project_id.is_(None),
                    PromptTemplate.domain_id.is_(None),
                )
            )
        ).scalar_one()
        v1 = (
            await db.execute(
                select(PromptTemplateVersion).where(
                    PromptTemplateVersion.template_id == sim.id,
                    PromptTemplateVersion.version == 1,
                )
            )
        ).scalar_one()
        assert v1.content == SIM_DEFAULT_CONTENT

        # 模拟旧版系统 v1 内容 -> 调用 seed_builtin_prompts 后应升级为新基线，且不破坏当前活跃版本号
        orig_sim_ver = sim.current_version
        v1.content = "旧版模拟模板 {{user_goal}}"
        await db.commit()

        await seed_builtin_prompts(db)
        await db.refresh(sim)
        await db.refresh(v1)
        assert v1.content == SIM_DEFAULT_CONTENT
        assert sim.current_version == orig_sim_ver
        assert "remaining_turns" in (v1.variables or [])

        # 若管理员通过手工创建/发布自定义 v1（created_by != 'system'），则不被系统覆盖
        judge = (
            await db.execute(
                select(PromptTemplate).where(
                    PromptTemplate.code == "JUDGE_DEFAULT_ZERO_TOLERANCE",
                    PromptTemplate.project_id.is_(None),
                    PromptTemplate.domain_id.is_(None),
                )
            )
        ).scalar_one()
        judge_v1 = (
            await db.execute(
                select(PromptTemplateVersion).where(
                    PromptTemplateVersion.template_id == judge.id,
                    PromptTemplateVersion.version == 1,
                )
            )
        ).scalar_one()
        orig_content = judge_v1.content
        orig_creator = judge_v1.created_by
        judge_v1.content = "自定义锁定 v1"
        judge_v1.created_by = "admin"
        await db.commit()
        try:
            await seed_builtin_prompts(db)
            await db.refresh(judge_v1)
            assert judge_v1.content == "自定义锁定 v1"
        finally:
            judge_v1.content = orig_content
            judge_v1.created_by = orig_creator
            await db.commit()


def test_workspace_migration_has_no_factory_domain_or_project_seed() -> None:
    """出厂建库迁移不得写入 ask-bill / ask-plan / ask-cause 等预制项目。"""
    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "b7d1f4a2c9e8_multitenant_workspace_rls.py"
    )
    source = migration.read_text(encoding="utf-8")
    assert "INSERT INTO agent_domain" not in source
    assert "INSERT INTO project" not in source


@pytest.mark.asyncio
@pytest.mark.postgres_rls
async def test_factory_init_does_not_seed_business_workspaces() -> None:
    """出厂初始化只写 Prompt/权限/角色，绝不预制业务域、团队或演示数据。"""
    from agent_eval.db.init_db import init_database

    async def counts() -> tuple[int, int]:
        async with open_bypass_session() as db:
            domains = (await db.execute(select(func.count(AgentDomain.id)))).scalar_one()
            projects = (await db.execute(select(func.count(Project.id)))).scalar_one()
            return int(domains), int(projects)

    before = await counts()
    await init_database(with_demo=False)
    after = await counts()

    assert after == before, "init_db（不带 --demo）不应创建业务域或团队"
    async with open_bypass_session() as db:
        codes = set(
            (
                await db.execute(
                    select(PromptTemplate.code).where(
                        PromptTemplate.project_id.is_(None),
                        PromptTemplate.domain_id.is_(None),
                        PromptTemplate.is_builtin.is_(True),
                    )
                )
            ).scalars().all()
        )
    assert {
        "SIM_DEFAULT_USER",
        "JUDGE_DEFAULT_ZERO_TOLERANCE",
        "CASE_AUTHOR_DEFAULT",
        "SELF_CHECK_DEFAULT",
    } <= codes
