"""L2 业务域级三级共享资产（PLATFORM / DOMAIN / STAGE）真实 RLS 验收。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from agent_eval.core.asset_scope import (
    resolve_default_prompt_by_type,
    resolve_l2_by_code,
    resolve_l2_map_by_codes,
)
from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.core.security import hash_password
from agent_eval.db.session import (
    SessionLocal,
    apply_rls_context,
    open_bypass_session,
    temporary_bypass_rls,
)
from agent_eval.main import app
from agent_eval.models.candidate import Caliber
from agent_eval.models.enums import TemplateType, UserStatus
from agent_eval.models.prompt_template import PromptTemplate
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysAuditLog, SysRole, SysUser
from agent_eval.models.workspace import Project, ProjectMember
from agent_eval.services.capability.placeholders import (
    REDACTED,
    redact_secrets,
    render_env_placeholders,
)
from agent_eval.services.io.excel import export_cases_xlsx

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]

DEV_CODE = "ask-bill-dev"
QA_CODE = "ask-bill-qa"
PLAN_CODE = "ask-plan-dev"


async def _projects() -> dict[str, Project]:
    async with open_bypass_session() as db:
        rows = (
            await db.execute(
                select(Project).where(Project.code.in_([DEV_CODE, QA_CODE, PLAN_CODE]))
            )
        ).scalars().all()
        mapping = {row.code: row for row in rows}
    assert set(mapping) == {DEV_CODE, QA_CODE, PLAN_CODE}
    return mapping


@pytest.fixture(scope="module")
async def scoped_assets() -> dict:
    suffix = uuid.uuid4().hex[:8]
    projects = await _projects()
    dev, qa, plan = projects[DEV_CODE], projects[QA_CODE], projects[PLAN_CODE]
    keys = {
        "platform": f"SCOPE-PLATFORM-{suffix}",
        "domain": f"SCOPE-DOMAIN-{suffix}",
        "stage_dev": f"SCOPE-STAGE-DEV-{suffix}",
        "stage_qa": f"SCOPE-STAGE-QA-{suffix}",
    }
    async with open_bypass_session() as db:
        db.add_all(
            [
                Caliber(
                    key=keys["platform"],
                    name="平台共享",
                    project_id=None,
                    domain_id=None,
                ),
                Caliber(
                    key=keys["domain"],
                    name="业务域共享",
                    project_id=None,
                    domain_id=dev.domain_id,
                ),
                Caliber(
                    key=keys["stage_dev"],
                    name="DEV 阶段私有",
                    project_id=dev.id,
                    domain_id=None,
                ),
                Caliber(
                    key=keys["stage_qa"],
                    name="QA 阶段私有",
                    project_id=qa.id,
                    domain_id=None,
                ),
            ]
        )
        await db.commit()
    yield {
        "suffix": suffix,
        "keys": keys,
        "dev_id": dev.id,
        "qa_id": qa.id,
        "plan_id": plan.id,
        "domain_id": dev.domain_id,
        "plan_domain_id": plan.domain_id,
    }
    async with open_bypass_session() as db:
        await db.execute(delete(Caliber).where(Caliber.key.like(f"SCOPE-%-{suffix}")))
        await db.commit()


async def _visible_keys(project_id: int, domain_id: int, suffix: str) -> set[str]:
    with project_context(project_id, "DEV", domain_id=domain_id):
        async with SessionLocal() as db:
            return set(
                (
                    await db.execute(
                        select(Caliber.key).where(Caliber.key.like(f"SCOPE-%-{suffix}"))
                    )
                ).scalars().all()
            )


async def test_visibility_matrix(scoped_assets: dict) -> None:
    k = scoped_assets["keys"]
    suffix = scoped_assets["suffix"]
    dev = await _visible_keys(scoped_assets["dev_id"], scoped_assets["domain_id"], suffix)
    qa = await _visible_keys(scoped_assets["qa_id"], scoped_assets["domain_id"], suffix)
    plan = await _visible_keys(
        scoped_assets["plan_id"], scoped_assets["plan_domain_id"], suffix
    )

    assert dev == {k["platform"], k["domain"], k["stage_dev"]}
    assert qa == {k["platform"], k["domain"], k["stage_qa"]}
    assert plan == {k["platform"]}


async def test_domain_asset_write_requires_can_write_domain(
    scoped_assets: dict,
) -> None:
    key = scoped_assets["keys"]["domain"]
    # 未开启 can_write_domain（如 DEV 阶段普通上下文）时，PG RLS 内核直接拦截。
    with project_context(
        scoped_assets["qa_id"],
        "QA",
        domain_id=scoped_assets["domain_id"],
        can_write_domain=False,
    ):
        async with SessionLocal() as db:
            result = await db.execute(
                update(Caliber).where(Caliber.key == key).values(name="越权业务域写")
            )
            assert result.rowcount == 0
            await db.rollback()
    # 获得业务域写权（QA OWNER/MAINTAINER）后才允许写入。
    with project_context(
        scoped_assets["qa_id"],
        "QA",
        domain_id=scoped_assets["domain_id"],
        can_write_domain=True,
    ):
        async with SessionLocal() as db:
            result = await db.execute(
                update(Caliber).where(Caliber.key == key).values(name="QA 可写业务域")
            )
            assert result.rowcount == 1
            await db.commit()
    async with open_bypass_session() as db:
        row = await db.scalar(select(Caliber).where(Caliber.key == key))
        assert row is not None and row.name == "QA 可写业务域"
        row.name = "业务域共享"
        await db.commit()


async def test_stage_asset_isolated_between_stages(scoped_assets: dict) -> None:
    key = scoped_assets["keys"]["stage_dev"]
    with project_context(
        scoped_assets["qa_id"], "QA", domain_id=scoped_assets["domain_id"]
    ):
        async with SessionLocal() as db:
            result = await db.execute(
                update(Caliber).where(Caliber.key == key).values(name="跨阶段篡改")
            )
            assert result.rowcount == 0
            await db.rollback()


async def test_other_domain_cannot_write_domain_asset(scoped_assets: dict) -> None:
    key = scoped_assets["keys"]["domain"]
    with project_context(
        scoped_assets["plan_id"], "DEV", domain_id=scoped_assets["plan_domain_id"]
    ):
        async with SessionLocal() as db:
            result = await db.execute(
                update(Caliber).where(Caliber.key == key).values(name="跨域篡改")
            )
            assert result.rowcount == 0
            await db.rollback()


async def test_platform_asset_requires_bypass(scoped_assets: dict) -> None:
    key = scoped_assets["keys"]["platform"]
    with project_context(
        scoped_assets["dev_id"], "DEV", domain_id=scoped_assets["domain_id"]
    ):
        async with SessionLocal() as db:
            result = await db.execute(
                update(Caliber).where(Caliber.key == key).values(name="项目篡改平台")
            )
            assert result.rowcount == 0
            await db.rollback()


async def test_put_cannot_change_asset_scope(scoped_assets: dict) -> None:
    """DEV 成员对 DOMAIN 资产 PUT 改 scope 必须返回 400 SCOPE_IMMUTABLE。"""
    suffix = uuid.uuid4().hex[:8]
    projects = await _projects()
    dev = projects[DEV_CODE]
    dev_user_id, dev_username = await _make_project_user(
        f"scope_immutable_{suffix}", dev.id, "PROJECT_OWNER"
    )
    key = scoped_assets["keys"]["domain"]
    async with open_bypass_session() as db:
        caliber_id = await db.scalar(select(Caliber.id).where(Caliber.key == key))
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login",
                    json={"username": dev_username, "password": "Phase5Pass123"},
                )
                assert login.status_code == 200, login.text
                resp = await client.put(
                    f"/calibers/{caliber_id}",
                    headers={
                        "Authorization": f"Bearer {login.json()['access_token']}",
                        "X-Project-Id": str(dev.id),
                    },
                    json={"name": "试图劫持为 DEV 私有", "scope": "STAGE"},
                )
                assert resp.status_code == 400, resp.text
                assert resp.json()["code"] == "SCOPE_IMMUTABLE"
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == dev_user_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == dev_user_id))
            await db.commit()


async def test_temporary_bypass_resets_for_next_query(scoped_assets: dict) -> None:
    """PLATFORM 短作用域 bypass 退出后，下一条无条件查询仍受项目 RLS 约束。"""
    key = f"SCOPE-TMPBYPASS-{scoped_assets['suffix']}"
    with project_context(
        scoped_assets["dev_id"], "DEV", domain_id=scoped_assets["domain_id"]
    ):
        async with SessionLocal() as db:
            await apply_rls_context(
                db,
                scoped_assets["dev_id"],
                bypass_rls=False,
                domain_id=scoped_assets["domain_id"],
            )
            async with temporary_bypass_rls(db):
                db.add(Caliber(key=key, name="平台共享临时写入", project_id=None, domain_id=None))
                await db.commit()
            # 退出短作用域后，普通项目上下文写平台行必须被拒绝。
            result = await db.execute(
                update(Caliber).where(Caliber.key == key).values(name="退出后篡改")
            )
            assert result.rowcount == 0
            await db.rollback()
    async with open_bypass_session() as db:
        row = await db.scalar(select(Caliber).where(Caliber.key == key))
        assert row is not None and row.name == "平台共享临时写入"
        await db.delete(row)
        await db.commit()


async def test_unique_key_is_scoped(scoped_assets: dict) -> None:
    key = f"SCOPE-DUP-{scoped_assets['suffix']}"
    async with open_bypass_session() as db:
        db.add_all(
            [
                Caliber(key=key, name="平台重复键", project_id=None, domain_id=None),
                Caliber(
                    key=key,
                    name="业务域重复键",
                    project_id=None,
                    domain_id=scoped_assets["domain_id"],
                ),
                Caliber(
                    key=key,
                    name="阶段重复键",
                    project_id=scoped_assets["dev_id"],
                    domain_id=None,
                ),
            ]
        )
        await db.commit()

    async with open_bypass_session() as db:
        with pytest.raises(IntegrityError):
            db.add(
                Caliber(
                    key=key,
                    name="同阶段重复键",
                    project_id=scoped_assets["dev_id"],
                    domain_id=None,
                )
            )
            await db.commit()
        await db.rollback()
        await db.execute(delete(Caliber).where(Caliber.key == key))
        await db.commit()


async def test_api_scope_permissions(scoped_assets: dict) -> None:
    suffix = uuid.uuid4().hex[:8]
    username = f"scope_owner_{suffix}"
    async with open_bypass_session() as db:
        role = (
            await db.execute(select(SysRole).where(SysRole.code == "PROJECT_OWNER"))
        ).scalar_one()
        user = SysUser(
            username=username,
            username_lower=username,
            display_name="业务域 Owner",
            password_hash=hash_password("ScopePass123"),
            status=UserStatus.ACTIVE.value,
            must_change_password=False,
            token_version=1,
        )
        db.add(user)
        await db.flush()
        db.add(
            ProjectMember(
                project_id=scoped_assets["dev_id"], user_id=user.id, role_id=role.id
            )
        )
        await db.commit()
        user_id = user.id

    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login",
                    json={"username": username, "password": "ScopePass123"},
                )
                assert login.status_code == 200, login.text
                client.headers["Authorization"] = (
                    f"Bearer {login.json()['access_token']}"
                )
                headers = {"X-Project-Id": str(scoped_assets["dev_id"])}

                domain_resp = await client.post(
                    "/calibers",
                    headers=headers,
                    json={
                        "key": f"API-DOMAIN-{suffix}",
                        "name": "Owner 建业务域口径",
                        "scope": "DOMAIN",
                    },
                )
                assert domain_resp.status_code == 403, domain_resp.text

                stage_resp = await client.post(
                    "/calibers",
                    headers=headers,
                    json={
                        "key": f"API-STAGE-{suffix}",
                        "name": "Owner 建阶段口径",
                        "scope": "STAGE",
                    },
                )
                assert stage_resp.status_code == 200, stage_resp.text
                assert stage_resp.json()["scope_type"] == "STAGE"

                platform_resp = await client.post(
                    "/calibers",
                    headers=headers,
                    json={
                        "key": f"API-PLATFORM-{suffix}",
                        "name": "越权建平台口径",
                        "scope": "PLATFORM",
                    },
                )
                assert platform_resp.status_code == 403, platform_resp.text
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(Caliber).where(Caliber.key.like(f"API-%-{suffix}")))
            await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
            await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


async def test_api_domain_asset_visible_across_stages(scoped_assets: dict) -> None:
    """管理员在 DEV 建的业务域口径，QA 可见、其它业务域不可见。"""
    suffix = uuid.uuid4().hex[:8]
    key = f"API-XDOMAIN-{suffix}"
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1"
        ) as client:
            login = await client.post(
                "/auth/login",
                json={
                    "username": settings.admin_username,
                    "password": settings.admin_password,
                },
            )
            assert login.status_code == 200, login.text
            client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"

            created = await client.post(
                "/calibers",
                headers={"X-Project-Id": str(scoped_assets["dev_id"])},
                json={"key": key, "name": "跨阶段可见", "scope": "DOMAIN"},
            )
            assert created.status_code == 200, created.text

            async def list_keys(project_id: int) -> list[str]:
                resp = await client.get(
                    "/calibers",
                    headers={"X-Project-Id": str(project_id)},
                    params={"keyword": suffix, "page_size": 50},
                )
                assert resp.status_code == 200, resp.text
                return sorted(item["key"] for item in resp.json()["items"])

            assert key in await list_keys(scoped_assets["dev_id"])
            assert key in await list_keys(scoped_assets["qa_id"])
            assert key not in await list_keys(scoped_assets["plan_id"])

    async with open_bypass_session() as db:
        await db.execute(delete(Caliber).where(Caliber.key == key))
        await db.commit()


async def test_prompt_fork_isolation_and_override() -> None:
    """DOMAIN Prompt 在 DEV 派生为 STAGE 私有副本，不影响 QA 共享版。"""
    suffix = uuid.uuid4().hex[:8]
    domain_code = f"FORK-DOMAIN-{suffix}"
    new_code = f"FORK-EXP-{suffix}"
    projects = await _projects()
    dev, qa = projects[DEV_CODE], projects[QA_CODE]

    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login",
                    json={
                        "username": settings.admin_username,
                        "password": settings.admin_password,
                    },
                )
                assert login.status_code == 200, login.text
                client.headers["Authorization"] = (
                    f"Bearer {login.json()['access_token']}"
                )
                dev_headers = {"X-Project-Id": str(dev.id)}
                qa_headers = {"X-Project-Id": str(qa.id)}

                created = await client.post(
                    "/prompts",
                    headers=dev_headers,
                    json={
                        "code": domain_code,
                        "name": "业务域裁判模板",
                        "template_type": "LLM_JUDGE",
                        "content": "DOMAIN original judge content",
                        "scope": "DOMAIN",
                    },
                )
                assert created.status_code == 200, created.text
                source = created.json()
                assert source["scope_type"] == "DOMAIN"

                forked = await client.post(
                    f"/prompts/{source['id']}/fork",
                    headers=dev_headers,
                    json={},
                )
                assert forked.status_code == 201, forked.text
                fork = forked.json()
                assert fork["scope_type"] == "STAGE"
                assert fork["code"] == domain_code
                assert fork["project_id"] == dev.id
                assert fork["domain_id"] is None
                assert fork["versions"][0]["content"] == "DOMAIN original judge content"

                changed = await client.post(
                    f"/prompts/{fork['id']}/versions",
                    headers=dev_headers,
                    json={
                        "content": "STAGE private changed judge content",
                        "changelog": "仅本阶段调优",
                    },
                )
                assert changed.status_code == 200, changed.text
                assert (
                    changed.json()["versions"][0]["content"]
                    == "STAGE private changed judge content"
                )

                qa_domain = await client.get(
                    f"/prompts/{source['id']}", headers=qa_headers
                )
                assert qa_domain.status_code == 200, qa_domain.text
                qa_current = next(
                    item
                    for item in qa_domain.json()["versions"]
                    if item["version"] == qa_domain.json()["current_version"]
                )
                assert qa_current["content"] == "DOMAIN original judge content"

                qa_stage = await client.get(
                    f"/prompts/{fork['id']}", headers=qa_headers
                )
                assert qa_stage.status_code == 404, qa_stage.text

                qa_list = await client.get(
                    "/prompts",
                    headers=qa_headers,
                    params={"keyword": domain_code, "page_size": 50},
                )
                assert qa_list.status_code == 200, qa_list.text
                assert [item["code"] for item in qa_list.json()["items"]] == [
                    domain_code
                ]

                duplicate = await client.post(
                    f"/prompts/{source['id']}/fork",
                    headers=dev_headers,
                    json={},
                )
                assert duplicate.status_code == 409, duplicate.text

                fork_of_stage = await client.post(
                    f"/prompts/{fork['id']}/fork",
                    headers=dev_headers,
                    json={},
                )
                assert fork_of_stage.status_code == 400, fork_of_stage.text

                renamed = await client.post(
                    f"/prompts/{source['id']}/fork",
                    headers=dev_headers,
                    json={"code": new_code},
                )
                assert renamed.status_code == 201, renamed.text
                assert renamed.json()["code"] == new_code
                assert renamed.json()["scope_type"] == "STAGE"
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(PromptTemplate).where(
                    PromptTemplate.code.in_([domain_code, new_code])
                )
            )
            await db.commit()


async def test_l2_priority_resolution_and_case_import() -> None:
    """STAGE > DOMAIN > PLATFORM：直接解析与用例 Excel 导入均命中就近层级。"""
    suffix = uuid.uuid4().hex[:8]
    code = f"SHARED-JUDGE-{suffix}"
    projects = await _projects()
    dev, qa, plan = projects[DEV_CODE], projects[QA_CODE], projects[PLAN_CODE]
    ids: dict[str, int] = {}

    async with open_bypass_session() as db:
        rows = [
            PromptTemplate(
                code=code,
                name="平台裁判",
                template_type="LLM_JUDGE",
                project_id=None,
                domain_id=None,
            ),
            PromptTemplate(
                code=code,
                name="业务域裁判",
                template_type="LLM_JUDGE",
                project_id=None,
                domain_id=dev.domain_id,
            ),
            PromptTemplate(
                code=code,
                name="DEV 阶段裁判",
                template_type="LLM_JUDGE",
                project_id=dev.id,
                domain_id=None,
            ),
        ]
        db.add_all(rows)
        await db.commit()
        ids = {
            "PLATFORM": rows[0].id,
            "DOMAIN": rows[1].id,
            "STAGE": rows[2].id,
        }

    try:
        with project_context(dev.id, "DEV", domain_id=dev.domain_id):
            async with SessionLocal() as db:
                single = await resolve_l2_by_code(
                    db,
                    PromptTemplate,
                    PromptTemplate.code,
                    code,
                    project_id=dev.id,
                    domain_id=dev.domain_id,
                )
                mapping = await resolve_l2_map_by_codes(
                    db,
                    PromptTemplate,
                    PromptTemplate.code,
                    [code],
                    project_id=dev.id,
                    domain_id=dev.domain_id,
                )
                assert single is not None and single.id == ids["STAGE"]
                assert mapping[code].id == ids["STAGE"]

        with project_context(qa.id, "QA", domain_id=qa.domain_id):
            async with SessionLocal() as db:
                single = await resolve_l2_by_code(
                    db,
                    PromptTemplate,
                    PromptTemplate.code,
                    code,
                    project_id=qa.id,
                    domain_id=qa.domain_id,
                )
                assert single is not None and single.id == ids["DOMAIN"]

        with project_context(plan.id, "DEV", domain_id=plan.domain_id):
            async with SessionLocal() as db:
                single = await resolve_l2_by_code(
                    db,
                    PromptTemplate,
                    PromptTemplate.code,
                    code,
                    project_id=plan.id,
                    domain_id=plan.domain_id,
                )
                assert single is not None and single.id == ids["PLATFORM"]

        case_codes = [f"PRIO-DEV-{suffix}", f"PRIO-QA-{suffix}", f"PRIO-PLAN-{suffix}"]
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                login = await client.post(
                    "/auth/login",
                    json={
                        "username": settings.admin_username,
                        "password": settings.admin_password,
                    },
                )
                assert login.status_code == 200, login.text
                client.headers["Authorization"] = (
                    f"Bearer {login.json()['access_token']}"
                )

                expectations = (
                    (dev, case_codes[0], ids["STAGE"]),
                    (qa, case_codes[1], ids["DOMAIN"]),
                    (plan, case_codes[2], ids["PLATFORM"]),
                )
                for project, case_code, expected_template_id in expectations:
                    payload = [
                        {
                            "code": case_code,
                            "name": "优先级导入用例",
                            "case_type": "SINGLE",
                            "query": "本月账单总额是多少？",
                            "expected_answer": "100.00",
                            "judge_template_code": code,
                        }
                    ]
                    imported = await client.post(
                        "/cases/import",
                        headers={"X-Project-Id": str(project.id)},
                        files={
                            "file": (
                                "cases.xlsx",
                                export_cases_xlsx(payload),
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            )
                        },
                    )
                    assert imported.status_code == 200, imported.text
                    assert imported.json()["failed"] == 0, imported.json()

                    listed = await client.get(
                        "/cases",
                        headers={"X-Project-Id": str(project.id)},
                        params={"keyword": case_code},
                    )
                    assert listed.status_code == 200, listed.text
                    items = listed.json()["items"]
                    assert items, listed.text
                    assert items[0]["judge_template_id"] == expected_template_id
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(TestCase).where(TestCase.code.in_(case_codes)))
            await db.execute(delete(PromptTemplate).where(PromptTemplate.code == code))
            await db.commit()


async def _make_project_user(
    username: str, project_id: int, role_code: str
) -> tuple[int, str]:
    async with open_bypass_session() as db:
        role = (
            await db.execute(select(SysRole).where(SysRole.code == role_code))
        ).scalar_one()
        user = SysUser(
            username=username,
            username_lower=username,
            display_name=username,
            password_hash=hash_password("Phase5Pass123"),
            status=UserStatus.ACTIVE.value,
            must_change_password=False,
            token_version=1,
        )
        db.add(user)
        await db.flush()
        db.add(
            ProjectMember(project_id=project_id, user_id=user.id, role_id=role.id)
        )
        await db.commit()
        return user.id, username


async def test_domain_governance_requires_qa_maintainer_and_audits_domain_id() -> None:
    suffix = uuid.uuid4().hex[:8]
    projects = await _projects()
    dev, qa = projects[DEV_CODE], projects[QA_CODE]
    qa_user_id, qa_username = await _make_project_user(
        f"p5_qa_owner_{suffix}", qa.id, "PROJECT_OWNER"
    )
    dev_user_id, dev_username = await _make_project_user(
        f"p5_dev_owner_{suffix}", dev.id, "PROJECT_OWNER"
    )
    domain_prompt_id = None
    stage_prompt_id = None
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                qa_login = await client.post(
                    "/auth/login",
                    json={"username": qa_username, "password": "Phase5Pass123"},
                )
                assert qa_login.status_code == 200, qa_login.text
                qa_headers = {
                    "Authorization": f"Bearer {qa_login.json()['access_token']}",
                    "X-Project-Id": str(qa.id),
                }
                created = await client.post(
                    "/calibers",
                    headers=qa_headers,
                    json={
                        "key": f"P5-ASSET-{suffix}",
                        "name": "QA 维护的业务域口径",
                        "scope": "DOMAIN",
                    },
                )
                assert created.status_code == 200, created.text
                assert created.json()["scope_type"] == "DOMAIN"

                prompt = await client.post(
                    "/prompts",
                    headers=qa_headers,
                    json={
                        "code": f"P5-DOMAIN-PROMPT-{suffix}",
                        "name": "业务域裁判标准",
                        "template_type": "LLM_JUDGE",
                        "content": "DOMAIN shared judge content ",
                        "scope": "DOMAIN",
                    },
                )
                assert prompt.status_code == 200, prompt.text
                domain_prompt_id = prompt.json()["id"]

                version = await client.post(
                    f"/prompts/{domain_prompt_id}/versions",
                    headers=qa_headers,
                    json={
                        "content": "DOMAIN shared judge content v2 ",
                        "changelog": "业务域共享标准升级",
                    },
                )
                assert version.status_code == 200, version.text

                stage_prompt = await client.post(
                    "/prompts",
                    headers=qa_headers,
                    json={
                        "code": f"P5-STAGE-PROMPT-{suffix}",
                        "name": "QA 私有调优稿",
                        "template_type": "LLM_JUDGE",
                        "content": "QA stage private content ",
                        "scope": "STAGE",
                    },
                )
                assert stage_prompt.status_code == 200, stage_prompt.text
                stage_prompt_id = stage_prompt.json()["id"]

                published = await client.post(
                    f"/prompts/{stage_prompt_id}/publish-to-domain",
                    headers=qa_headers,
                    json={"overwrite_existing": True},
                )
                assert published.status_code == 200, published.text
                assert published.json()["scope_type"] == "DOMAIN"

                dev_login = await client.post(
                    "/auth/login",
                    json={"username": dev_username, "password": "Phase5Pass123"},
                )
                assert dev_login.status_code == 200, dev_login.text
                dev_headers = {
                    "Authorization": f"Bearer {dev_login.json()['access_token']}",
                    "X-Project-Id": str(dev.id),
                }
                denied = await client.put(
                    f"/prompts/{domain_prompt_id}",
                    headers=dev_headers,
                    json={"description": "DEV owner 越权修改"},
                )
                assert denied.status_code == 403, denied.text

                forked = await client.post(
                    f"/prompts/{domain_prompt_id}/fork",
                    headers=dev_headers,
                    json={},
                )
                assert forked.status_code == 201, forked.text
                assert forked.json()["scope_type"] == "STAGE"
                assert forked.json()["domain_id"] is None

        async with open_bypass_session() as db:
            audit = (
                await db.execute(
                    select(SysAuditLog)
                    .where(
                        SysAuditLog.domain_id == dev.domain_id,
                        SysAuditLog.action.in_(
                            [
                                "asset:domain_created",
                                "prompt:publish_domain",
                                "prompt:version_created",
                            ]
                        ),
                    )
                    .order_by(SysAuditLog.id.desc())
                    .limit(10)
                )
            ).scalars().all()
            actions = {item.action for item in audit}
            assert "asset:domain_created" in actions
            assert "prompt:publish_domain" in actions
            assert "prompt:version_created" in actions
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(PromptTemplate).where(
                    PromptTemplate.code.like(f"P5-%-{suffix}")
                )
            )
            await db.execute(
                delete(Caliber).where(Caliber.key == f"P5-ASSET-{suffix}")
            )
            await db.execute(
                delete(ProjectMember).where(
                    ProjectMember.user_id.in_([qa_user_id, dev_user_id])
                )
            )
            await db.execute(
                delete(SysUser).where(SysUser.id.in_([qa_user_id, dev_user_id]))
            )
            await db.execute(
                delete(SysAuditLog).where(
                    SysAuditLog.domain_id == dev.domain_id,
                    SysAuditLog.resource.in_(["caliber", "prompt_template"]),
                    SysAuditLog.created_at >= datetime.now() - timedelta(hours=1),
                )
            )
            await db.commit()


async def test_env_placeholders_render_and_redact() -> None:
    payload = {
        "url": "{{EVIDENCE_URL}}/query",
        "headers": {"Authorization": "Bearer {{SECRET_KEY}}"},
        "items": ["{{EVIDENCE_URL}}/a", "{{MISSING}}"],
    }
    rendered = render_env_placeholders(
        payload,
        {"EVIDENCE_URL": "http://dev-evidence", "SECRET_KEY": "dev-secret"},
    )
    assert rendered["url"] == "http://dev-evidence/query"
    assert rendered["headers"]["Authorization"] == "Bearer dev-secret"
    assert rendered["items"][0] == "http://dev-evidence/a"
    assert rendered["items"][1] == "{{MISSING}}"

    redacted = redact_secrets(rendered, {"dev-secret"})
    assert redacted["headers"]["Authorization"] == f"Bearer {REDACTED}"
    assert "dev-secret" not in str(redacted)


async def test_all_four_prompt_types_use_stage_domain_platform_priority() -> None:
    """SIMULATOR / JUDGE / SELF_CHECK / CASE_AUTHOR 四类 Prompt 共用就近解析。"""
    suffix = uuid.uuid4().hex[:8]
    projects = await _projects()
    dev, qa, plan = projects[DEV_CODE], projects[QA_CODE], projects[PLAN_CODE]
    try:
        async with open_bypass_session() as db:
            for template_type in (
                TemplateType.USER_SIMULATOR,
                TemplateType.LLM_JUDGE,
                TemplateType.SELF_CHECK,
                TemplateType.CASE_AUTHOR,
            ):
                code = f"P5-{template_type.value}-{suffix}"
                rows = [
                    PromptTemplate(
                        code=code,
                        name=f"{template_type.value} platform",
                        template_type=template_type.value,
                        project_id=None,
                        domain_id=None,
                    ),
                    PromptTemplate(
                        code=code,
                        name=f"{template_type.value} domain",
                        template_type=template_type.value,
                        project_id=None,
                        domain_id=dev.domain_id,
                    ),
                    PromptTemplate(
                        code=code,
                        name=f"{template_type.value} dev",
                        template_type=template_type.value,
                        project_id=dev.id,
                        domain_id=None,
                    ),
                    PromptTemplate(
                        code=code,
                        name=f"{template_type.value} qa",
                        template_type=template_type.value,
                        project_id=qa.id,
                        domain_id=None,
                    ),
                ]
                db.add_all(rows)
            await db.commit()

        async with open_bypass_session() as db:
            for template_type in (
                TemplateType.USER_SIMULATOR,
                TemplateType.LLM_JUDGE,
                TemplateType.SELF_CHECK,
                TemplateType.CASE_AUTHOR,
            ):
                code = f"P5-{template_type.value}-{suffix}"
                dev_hit = await resolve_default_prompt_by_type(
                    db,
                    template_type,
                    project_id=dev.id,
                    domain_id=dev.domain_id,
                )
                qa_hit = await resolve_default_prompt_by_type(
                    db,
                    template_type,
                    project_id=qa.id,
                    domain_id=qa.domain_id,
                )
                plan_hit = await resolve_default_prompt_by_type(
                    db,
                    template_type,
                    project_id=plan.id,
                    domain_id=plan.domain_id,
                )
                assert dev_hit is not None and dev_hit.code == code
                assert dev_hit.project_id == dev.id
                assert qa_hit is not None and qa_hit.code == code
                assert qa_hit.project_id == qa.id
                assert plan_hit is not None and plan_hit.code == code
                assert plan_hit.project_id is None and plan_hit.domain_id is None

            # 删除 QA 独有副本后回落 DOMAIN
            qa_stage = (
                await db.execute(
                    select(PromptTemplate).where(
                        PromptTemplate.project_id == qa.id,
                        PromptTemplate.template_type == TemplateType.LLM_JUDGE.value,
                        PromptTemplate.code.like(f"P5-%-{suffix}"),
                    )
                )
            ).scalars().all()
            assert qa_stage, "expected QA stage prompts to delete"
            for row in qa_stage:
                await db.delete(row)
            await db.commit()
        async with open_bypass_session() as db:
            fallback = await resolve_l2_by_code(
                db,
                PromptTemplate,
                PromptTemplate.code,
                f"P5-{TemplateType.LLM_JUDGE.value}-{suffix}",
                project_id=qa.id,
                domain_id=qa.domain_id,
            )
            assert fallback is not None
            assert fallback.project_id is None
            assert fallback.domain_id == qa.domain_id
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(PromptTemplate).where(
                    PromptTemplate.code.like(f"P5-%-{suffix}")
                )
            )
            await db.commit()

async def test_qa_owner_can_adopt_dev_stage_prompt_to_domain() -> None:
    """P0-1：QA 负责人可直接采纳同域 DEV 调优稿，DEV 自己仍不能写 DOMAIN。"""
    suffix = uuid.uuid4().hex[:8]
    projects = await _projects()
    dev, qa = projects[DEV_CODE], projects[QA_CODE]
    code = f"P5-ADOPT-{suffix}"
    qa_user_id, qa_username = await _make_project_user(
        f"p5_adopt_qa_{suffix}", qa.id, "PROJECT_OWNER"
    )
    dev_user_id, dev_username = await _make_project_user(
        f"p5_adopt_dev_{suffix}", dev.id, "PROJECT_OWNER"
    )
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                dev_login = await client.post(
                    "/auth/login",
                    json={"username": dev_username, "password": "Phase5Pass123"},
                )
                assert dev_login.status_code == 200, dev_login.text
                dev_headers = {
                    "Authorization": f"Bearer {dev_login.json()['access_token']}",
                    "X-Project-Id": str(dev.id),
                }
                qa_login = await client.post(
                    "/auth/login",
                    json={"username": qa_username, "password": "Phase5Pass123"},
                )
                assert qa_login.status_code == 200, qa_login.text
                qa_headers = {
                    "Authorization": f"Bearer {qa_login.json()['access_token']}",
                    "X-Project-Id": str(qa.id),
                }

                created = await client.post(
                    "/prompts",
                    headers=dev_headers,
                    json={
                        "code": code,
                        "name": "DEV 调优稿",
                        "template_type": "LLM_JUDGE",
                        "content": "DEV stage tuned judge content ",
                        "scope": "STAGE",
                    },
                )
                assert created.status_code == 200, created.text
                stage_prompt_id = created.json()["id"]

                # DEV 负责人仍不能直接写 DOMAIN，避免非对称治理被绕过。
                denied = await client.post(
                    f"/prompts/{stage_prompt_id}/publish-to-domain",
                    headers=dev_headers,
                    json={"overwrite_existing": True},
                )
                assert denied.status_code == 403, denied.text

                candidates = await client.get(
                    "/prompts/domain-candidates", headers=qa_headers
                )
                assert candidates.status_code == 200, candidates.text
                candidate = next(
                    (row for row in candidates.json() if row["id"] == stage_prompt_id),
                    None,
                )
                assert candidate is not None
                assert candidate["project_stage"] == "DEV"
                assert candidate["project_code"] == dev.code

                adopted = await client.post(
                    f"/prompts/{stage_prompt_id}/publish-to-domain",
                    headers=qa_headers,
                    json={"overwrite_existing": True},
                )
                assert adopted.status_code == 200, adopted.text
                body = adopted.json()
                assert body["scope_type"] == "DOMAIN"
                assert body["code"] == code
                assert body["forked_from_id"] == stage_prompt_id

                # 域级审计必须在同域 DEV 的审计页可见（P0-4）。
                admin_login = await client.post(
                    "/auth/login",
                    json={
                        "username": settings.admin_username,
                        "password": settings.admin_password,
                    },
                )
                assert admin_login.status_code == 200, admin_login.text
                admin_headers = {
                    "Authorization": f"Bearer {admin_login.json()['access_token']}",
                    "X-Project-Id": str(dev.id),
                }
                audit_api = await client.get(
                    "/audit-logs",
                    headers=admin_headers,
                    params={
                        "action": "prompt:publish_domain",
                        "resource": "prompt_template",
                        "page_size": 100,
                    },
                )
                assert audit_api.status_code == 200, audit_api.text
                assert any(
                    str(row["resource_id"]) == str(body["id"])
                    for row in audit_api.json()["items"]
                )

        async with open_bypass_session() as db:
            audit = (
                await db.execute(
                    select(SysAuditLog)
                    .where(
                        SysAuditLog.action == "prompt:publish_domain",
                        SysAuditLog.resource_id == str(body["id"]),
                    )
                    .order_by(SysAuditLog.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            assert audit is not None
            assert audit.domain_id == dev.domain_id
            assert (audit.detail or {}).get("source_project_id") == dev.id
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(PromptTemplate).where(PromptTemplate.code == code)
            )
            await db.execute(
                delete(ProjectMember).where(
                    ProjectMember.user_id.in_([qa_user_id, dev_user_id])
                )
            )
            await db.execute(
                delete(SysUser).where(SysUser.id.in_([qa_user_id, dev_user_id]))
            )
            await db.execute(
                delete(SysAuditLog).where(
                    SysAuditLog.domain_id == dev.domain_id,
                    SysAuditLog.resource == "prompt_template",
                    SysAuditLog.created_at >= datetime.now() - timedelta(hours=1),
                )
            )
            await db.commit()

async def test_notifications_do_not_leak_cross_domain_events() -> None:
    """P0-1：ask-bill 通知列表不能看到 ask-plan 的 DOMAIN 级事件。"""
    from agent_eval.services.notifications import list_notifications

    suffix = uuid.uuid4().hex[:8]
    projects = await _projects()
    bill = projects[DEV_CODE]
    plan = projects[PLAN_CODE]
    bill_action = "asset:domain_created"
    plan_resource = f"plan-only-{suffix}"
    bill_resource = f"bill-only-{suffix}"
    try:
        async with open_bypass_session() as db:
            db.add_all(
                [
                    SysAuditLog(
                        project_id=None,
                        domain_id=plan.domain_id,
                        actor_username="plan_admin",
                        action=bill_action,
                        resource="caliber",
                        resource_id=plan_resource,
                        detail={"key": plan_resource},
                    ),
                    SysAuditLog(
                        project_id=None,
                        domain_id=bill.domain_id,
                        actor_username="bill_admin",
                        action=bill_action,
                        resource="caliber",
                        resource_id=bill_resource,
                        detail={"key": bill_resource},
                    ),
                ]
            )
            await db.commit()

        async with open_bypass_session() as db:
            items = await list_notifications(
                db, limit=50, project_id=bill.id, domain_id=bill.domain_id
            )
        resource_ids = {item.resource_id for item in items}
        assert bill_resource in resource_ids
        assert plan_resource not in resource_ids
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(SysAuditLog).where(
                    SysAuditLog.resource_id.in_([plan_resource, bill_resource])
                )
            )
            await db.commit()

async def test_audit_logs_admin_global_scope_and_member_restriction() -> None:
    """管理员可看全平台审计；非管理员不得使用 scope=all。"""
    suffix = uuid.uuid4().hex[:8]
    projects = await _projects()
    qa = projects[QA_CODE]
    qa_user_id, qa_username = await _make_project_user(
        f"audit_member_{suffix}", qa.id, "PROJECT_OWNER"
    )
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test/api/v1"
            ) as client:
                admin_login = await client.post(
                    "/auth/login",
                    json={
                        "username": settings.admin_username,
                        "password": settings.admin_password,
                    },
                )
                assert admin_login.status_code == 200, admin_login.text
                admin = await client.get(
                    "/audit-logs",
                    headers={
                        "Authorization": f"Bearer {admin_login.json()['access_token']}"
                    },
                    params={"scope": "all", "page_size": 5},
                )
                assert admin.status_code == 200, admin.text

                member_login = await client.post(
                    "/auth/login",
                    json={"username": qa_username, "password": "Phase5Pass123"},
                )
                assert member_login.status_code == 200, member_login.text
                denied = await client.get(
                    "/audit-logs",
                    headers={
                        "Authorization": f"Bearer {member_login.json()['access_token']}",
                        "X-Project-Id": str(qa.id),
                    },
                    params={"scope": "all"},
                )
                assert denied.status_code == 403, denied.text
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ProjectMember).where(ProjectMember.user_id == qa_user_id)
            )
            await db.execute(delete(SysUser).where(SysUser.id == qa_user_id))
            await db.commit()
