"""L2 业务域级三级共享资产（PLATFORM / DOMAIN / STAGE）真实 RLS 验收。"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from billing_qa.core.config import settings
from billing_qa.core.context import project_context
from billing_qa.core.security import hash_password
from billing_qa.db.session import SessionLocal, open_bypass_session
from billing_qa.main import app
from billing_qa.models.candidate import Caliber
from billing_qa.models.enums import UserStatus
from billing_qa.models.user import SysRole, SysUser
from billing_qa.models.workspace import Project, ProjectMember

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


async def test_domain_asset_writable_from_any_stage_in_same_domain(
    scoped_assets: dict,
) -> None:
    key = scoped_assets["keys"]["domain"]
    with project_context(
        scoped_assets["qa_id"], "QA", domain_id=scoped_assets["domain_id"]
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
                assert domain_resp.status_code == 200, domain_resp.text
                assert domain_resp.json()["scope_type"] == "DOMAIN"
                assert domain_resp.json()["domain_id"] == scoped_assets["domain_id"]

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
