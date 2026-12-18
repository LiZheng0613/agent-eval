"""ARCH-001 Phase 2 自动化验收：环境跨阶段双通道 & 全 L2 资产统一协作与边界治理。

- ``allow_dev_debug`` 4 条安全铁律（严禁批量借用 / 不可见配置与密钥 / 记录归属 DEV / 一键关停）；
- ``DEV ↔ QA`` 双向脱敏协议模板克隆（强制清空 base_url 与全部密钥）与保留 IP / 密钥的协议同步；
- 全 L2 资产脱敏 Fork（密钥绝不随 Fork 复制）、Publish / Request-Publish、遮蔽告警、影响面预检、
  软废弃防误删与 ``Capability`` 按 ``DataSource.code`` 分阶段路由。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import delete, select

from agent_eval.core.config import settings
from agent_eval.core.crypto import encrypt_value
from agent_eval.core.security import hash_password
from agent_eval.db.session import open_bypass_session
from agent_eval.main import app
from agent_eval.models.candidate import Caliber
from agent_eval.models.capability import Capability, DataSource
from agent_eval.models.environment import Environment, EnvironmentVariable
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import SysAuditLog, SysRole, SysUser, sys_user_role
from agent_eval.models.workspace import Project, ProjectMember
from agent_eval.services.capability.service import resolve_capability_source
from agent_eval.services.revision.snapshot import build_snapshot

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]
PASSWORD = "Str0ng-Passw0rd!"
BASE = "http://t/api/v1"


async def _role(db, code: str) -> SysRole:
    return (await db.execute(select(SysRole).where(SysRole.code == code))).scalar_one()


async def _project(db, code: str) -> Project:
    return (await db.execute(select(Project).where(Project.code == code))).scalar_one()


async def _make_user(db, username: str, memberships: tuple[tuple[str, str], ...]) -> int:
    user = SysUser(
        username=username,
        username_lower=username.lower(),
        display_name=username,
        password_hash=hash_password(PASSWORD),
        status="ACTIVE",
        must_change_password=False,
        token_version=1,
    )
    db.add(user)
    await db.flush()
    member_role = await _role(db, "PLATFORM_MEMBER")
    from agent_eval.models.user import sys_user_role

    await db.execute(sys_user_role.insert().values(user_id=user.id, role_id=member_role.id))
    for project_code, role_code in memberships:
        db.add(ProjectMember(project_id=(await _project(db, project_code)).id, user_id=user.id, role_id=(await _role(db, role_code)).id))
    await db.flush()
    return int(user.id)


async def _login(client: httpx.AsyncClient, username: str) -> dict:
    password = settings.admin_password if username == settings.admin_username else PASSWORD
    resp = await client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture(scope="module")
async def world() -> AsyncIterator[dict]:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        dev = await _project(db, "ask-bill-dev")
        qa = await _project(db, "ask-bill-qa")
        ids = {
            "dev_maint": await _make_user(db, f"ac_dev_maint_{sfx}", (("ask-bill-dev", "PROJECT_MAINTAINER"),)),
            "qa_maint": await _make_user(db, f"ac_qa_maint_{sfx}", (("ask-bill-qa", "PROJECT_MAINTAINER"),)),
            "dev_runner": await _make_user(db, f"ac_dev_runner_{sfx}", (("ask-bill-dev", "PROJECT_RUNNER"),)),
        }
        # QA 共享环境：开启 allow_dev_debug，带密钥变量 / BasicAuth
        qa_env = Environment(
            code=f"AC-QA-{sfx}",
            name="QA 可调试共享环境",
            base_url="http://127.0.0.1:65500",
            visibility="SHARED",
            project_id=qa.id,
            allow_dev_debug=True,
            basic_auth={"username": "qa", "password_encrypted": encrypt_value("qa-basic-secret-123")},
            api_path="/api/chat",
            headers_template={"Authorization": "Bearer {{API_TOKEN}}"},
        )
        qa_env.variables.append(EnvironmentVariable(project_id=qa.id, key="API_TOKEN", value_encrypted=encrypt_value("qa-token-secret-value"), is_secret=True))
        qa_env.variables.append(EnvironmentVariable(project_id=qa.id, key="REGION", value_encrypted=encrypt_value("cn-north"), is_secret=False))
        db.add(qa_env)
        await db.flush()
        # QA 个人环境：显式共享为域模板
        qa_personal = Environment(
            code=f"AC-QA-P-{sfx}",
            name="QA 个人模板",
            base_url="http://127.0.0.1:65501",
            visibility="PERSONAL",
            owner_user_id=ids["qa_maint"],
            project_id=qa.id,
            share_template_in_domain=True,
            api_path="/personal",
        )
        db.add(qa_personal)
        # DEV 个人环境：用于 sync-protocol
        dev_env = Environment(
            code=f"AC-DEV-{sfx}",
            name="DEV 待同步环境",
            base_url="http://127.0.0.1:65502",
            visibility="PERSONAL",
            owner_user_id=ids["dev_maint"],
            project_id=dev.id,
            api_path="/old",
            basic_auth={"username": "dev", "password_encrypted": encrypt_value("dev-basic-secret-456")},
        )
        dev_env.variables.append(EnvironmentVariable(project_id=dev.id, key="DEV_TOKEN", value_encrypted=encrypt_value("dev-token-secret-789"), is_secret=True))
        db.add(dev_env)
        # 平台模型 / 域模型 / 平台数据源 / 域口径
        bill_domain = (await db.execute(select(Project).where(Project.code == "ask-bill-dev"))).scalar_one().domain_id
        platform_model = ModelConfig(code=f"AC-M-PLAT-{sfx}", name="平台模型", role="JUDGE", base_url="http://127.0.0.1:8001/v1", model_name="j", api_key_encrypted=encrypt_value("sk-platform-fork-secret"), project_id=None, domain_id=None)
        domain_model = ModelConfig(code=f"AC-M-DOM-{sfx}", name="域模型", role="JUDGE", base_url="http://127.0.0.1:8001/v1", model_name="j", api_key_encrypted=encrypt_value("sk-domain-fork-secret"), project_id=None, domain_id=bill_domain, version=1)
        platform_ds = DataSource(code=f"AC-DS-PLAT-{sfx}", name="平台数据源", kind="HTTP_API", endpoint_url="http://10.0.0.1/db", auth_config=encrypt_value('{"token":"plat-ds"}'), project_id=None, domain_id=None)
        domain_caliber = Caliber(key=f"AC-CAL-DOM-{sfx}", name="域口径", definition="口径定义 v1", project_id=None, domain_id=bill_domain, version=1)
        # 逻辑编码路由：DEV 阶段库与 DOMAIN 库同名 code
        dev_ds = DataSource(code=f"BILLING_DB_{sfx}", name="DEV 开发库", kind="HTTP_API", endpoint_url="http://10.1.0.1/dev", project_id=dev.id, domain_id=None)
        domain_ds = DataSource(code=f"BILLING_DB_{sfx}", name="域共享测试库", kind="HTTP_API", endpoint_url="http://10.1.0.2/domain", project_id=None, domain_id=bill_domain)
        db.add_all([platform_model, domain_model, platform_ds, domain_caliber, dev_ds, domain_ds])
        await db.flush()
        capability = Capability(key=f"AC-CAP-{sfx}", name="取数能力", kind="API", source_id=domain_ds.id, source_code=f"BILLING_DB_{sfx}", query_text="SELECT 1", project_id=None, domain_id=bill_domain, status="CERTIFIED")
        db.add(capability)
        await db.flush()
        # 引用域口径的 DEV 活跃用例（影响面预检 / 防误删）
        case = TestCase(project_id=dev.id, code=f"AC-CASE-{sfx}", name="引用域口径", case_type="SINGLE", status="ACTIVE", priority="P1", tags=["arch001"], query="q", expected_answer="a", expected_rules={"must_contain": [f"AC-CAL-DOM-{sfx}"]}, grading_mode="LEGACY", input_type="CLEAR", current_version=1, created_by="ac", updated_by="ac", lineage_key=uuid.uuid4().hex, case_tier="DEV_WORKING", origin_type="MANUAL")
        db.add(case)
        await db.flush()
        db.add(TestCaseRevision(case_id=case.id, project_id=dev.id, version=1, change_type="CREATE", operator="ac", summary="ac", snapshot=build_snapshot(case)))
        await db.commit()
        data = {
            "sfx": sfx,
            "ids": ids,
            "names": {k: f"ac_{k}_{sfx}" for k in ("dev_maint", "qa_maint", "dev_runner")},
            "dev_id": dev.id,
            "qa_id": qa.id,
            "qa_env": qa_env.id,
            "qa_personal": qa_personal.id,
            "dev_env": dev_env.id,
            "platform_model": platform_model.id,
            "domain_model": domain_model.id,
            "platform_ds": platform_ds.id,
            "domain_caliber": domain_caliber.id,
            "capability": capability.id,
            "dev_ds": dev_ds.id,
            "domain_ds": domain_ds.id,
            "case": case.id,
            "domain_id": bill_domain,
        }
    yield data
    async with open_bypass_session() as db:
        ids = list(data["ids"].values())
        await db.execute(delete(TestCaseRevision).where(TestCaseRevision.case_id == data["case"]))
        await db.execute(delete(TestCase).where(TestCase.code == f"AC-CASE-{data['sfx']}"))
        await db.execute(delete(Capability).where(Capability.key == f"AC-CAP-{data['sfx']}"))
        await db.execute(delete(DataSource).where(DataSource.code.like(f"%{data['sfx']}")))
        await db.execute(delete(ModelConfig).where(ModelConfig.code.like(f"AC-M-%{data['sfx']}")))
        await db.execute(delete(Caliber).where(Caliber.key.like(f"%{data['sfx']}")))
        await db.execute(delete(Environment).where(Environment.code.like(f"AC-%{data['sfx']}")))
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(ids)))
        await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(ids)))
        await db.execute(delete(SysUser).where(SysUser.id.in_(ids)))
        await db.commit()


# --------------------------------------------------------------------------- #
# 通道 A：allow_dev_debug 4 条铁律
# --------------------------------------------------------------------------- #
async def test_allow_dev_debug_four_rules(world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        dev_maint = {**await _login(client, world["names"]["dev_maint"]), "X-Project-Id": str(world["dev_id"])}
        qa_maint = {**await _login(client, world["names"]["qa_maint"]), "X-Project-Id": str(world["qa_id"])}
        # 铁律 2：DEV 侧看不到 QA 环境配置 / 密钥（RLS 404），只能看到脱敏摘要
        resp = await client.get(f"/environments/{world['qa_env']}", headers=dev_maint)
        assert resp.status_code == 404
        resp = await client.get("/environments/domain-debug-targets", headers=dev_maint)
        assert resp.status_code == 200, resp.text
        targets = [item for item in resp.json() if item["id"] == world["qa_env"]]
        assert targets and targets[0]["allow_dev_debug"] is True
        body = str(resp.json())
        for secret in ("qa-token-secret-value", "qa-basic-secret-123", "65500", "base_url", "password"):
            assert secret not in body, secret
        # QA 侧不可见调试目标（仅 DEV 空间）
        assert (await client.get("/environments/domain-debug-targets", headers=qa_maint)).status_code == 403
        # 单条代理调试：服务端受控代发，响应脱敏，不落 QA 统计
        resp = await client.post(f"/environments/domain-debug/{world['qa_env']}/debug-chat", headers=dev_maint, json={"case_id": world["case"], "query": "你好"})
        assert resp.status_code == 200, resp.text
        text = resp.text
        assert "qa-token-secret-value" not in text and "qa-basic-secret-123" not in text and "65500" not in text
        assert resp.json()["persisted"] is False
        async with open_bypass_session() as db:
            audit = (
                await db.execute(
                    select(SysAuditLog).where(
                        SysAuditLog.action == "environment.domain_debug_proxy",
                        SysAuditLog.actor_id == world["ids"]["dev_maint"],
                    )
                )
            ).scalars().first()
            assert audit is not None and audit.project_id == world["dev_id"]
            assert (audit.detail or {}).get("source") == "SANDBOX" and (audit.detail or {}).get("stage") == "DEV"
            assert (await db.execute(select(Environment).where(Environment.id == world["qa_env"]))).scalar_one().project_id == world["qa_id"]
        # 铁律 1：批量任务严禁引用（DEV 任务引用 QA 调试环境 → 403）
        resp = await client.post(
            "/tasks",
            headers=dev_maint,
            json={"name": "bad", "environment_id": world["qa_env"], "case_ids": [world["case"]], "concurrency": 1},
        )
        assert resp.status_code == 403, resp.text
        assert "禁止被批量任务引用" in resp.json()["message"]
        # 铁律 4：封窗期一键关停后，DEV 侧目标立即消失、代理 404
        resp = await client.put(f"/environments/{world['qa_env']}", headers=qa_maint, json={"allow_dev_debug": False})
        assert resp.status_code == 200, resp.text
        resp = await client.get("/environments/domain-debug-targets", headers=dev_maint)
        assert all(item["id"] != world["qa_env"] for item in resp.json())
        resp = await client.post(f"/environments/domain-debug/{world['qa_env']}/debug-chat", headers=dev_maint, json={"case_id": world["case"], "query": "你好"})
        assert resp.status_code == 404
        # 非 QA 共享环境 / 无 env:manage_shared 不能开启
        resp = await client.put(f"/environments/{world['dev_env']}", headers=dev_maint, json={"allow_dev_debug": True})
        assert resp.status_code == 403
        resp = await client.put(f"/environments/{world['qa_env']}", headers=qa_maint, json={"allow_dev_debug": True})
        assert resp.status_code == 200


# --------------------------------------------------------------------------- #
# 通道 B：双向脱敏模板克隆与协议同步
# --------------------------------------------------------------------------- #
async def test_clone_template_strips_and_sync_protocol_preserves(world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        dev_maint = {**await _login(client, world["names"]["dev_maint"]), "X-Project-Id": str(world["dev_id"])}
        resp = await client.get("/environments/domain-templates", headers=dev_maint)
        assert resp.status_code == 200, resp.text
        rows = {row["id"]: row for row in resp.json()}
        assert world["qa_env"] in rows and world["qa_personal"] in rows
        template = rows[world["qa_env"]]
        assert template["api_path"] == "/api/chat" and template["variable_keys"] == ["API_TOKEN", "REGION"]
        assert template["secret_variable_keys"] == ["API_TOKEN"]
        text = str(resp.json())
        for secret in ("qa-token-secret-value", "qa-basic-secret-123", "65500", "password"):
            assert secret not in text, secret
        # 新建克隆：协议字段复制，base_url / BasicAuth / mTLS / 密钥变量全部清空
        resp = await client.post(
            "/environments/clone-template",
            headers=dev_maint,
            json={"template_id": world["qa_env"], "code": f"AC-CLONE-{world['sfx']}", "name": "DEV 克隆环境", "base_url": "http://127.0.0.1:65503"},
        )
        assert resp.status_code == 201, resp.text
        clone = resp.json()
        assert clone["api_path"] == "/api/chat" and clone["base_url"] == "http://127.0.0.1:65503"
        assert clone["basic_auth"] is None and clone["mtls"] is None
        assert {v["key"] for v in clone["variables"]} == {"API_TOKEN", "REGION"}
        assert all(v["value_plain"] in (None, "") for v in clone["variables"])
        async with open_bypass_session() as db:
            row = (await db.execute(select(Environment).where(Environment.code == f"AC-CLONE-{world['sfx']}"))).scalar_one()
            assert row.basic_auth is None and row.mtls is None and row.project_id == world["dev_id"]
            assert all(not (v.value_encrypted or "") for v in row.variables)
        # 协议同步：覆写协议字段，完整保留本环境 base_url 与全部认证密钥
        resp = await client.post(
            f"/environments/{world['dev_env']}/sync-protocol",
            headers=dev_maint,
            json={"template_id": world["qa_env"]},
        )
        assert resp.status_code == 200, resp.text
        synced = resp.json()
        assert synced["api_path"] == "/api/chat"
        assert synced["base_url"] == "http://127.0.0.1:65502"
        assert synced["basic_auth"]["username"] == "dev" and synced["basic_auth"]["password"] == "dev-basic-secret-456"
        assert synced["variables"][0]["key"] == "DEV_TOKEN" and synced["variables"][0]["value_plain"] == "dev-token-secret-789"
        # 跨域 / 不存在的模板不可用
        resp = await client.post(f"/environments/{world['dev_env']}/sync-protocol", headers=dev_maint, json={"template_id": 999999999})
        assert resp.status_code == 404


# --------------------------------------------------------------------------- #
# 全 L2 资产统一协作
# --------------------------------------------------------------------------- #
async def test_fork_and_overwrite_publish_preserve_inactive_security_state(
    world: dict,
) -> None:
    """P2-01 / P2-06：停用资产 Fork 后必须保持停用；覆盖发布无补密也不得自动启用。"""
    from agent_eval.models.telemetry_provider import TelemetryProvider

    sfx = world["sfx"]
    created_models: list[int] = []
    created_telemetry: list[int] = []
    async with open_bypass_session() as db:
        inactive_model = ModelConfig(
            code=f"AC-M-OFF-{sfx}",
            name="停用域模型",
            role="JUDGE",
            base_url="http://127.0.0.1:8001/v1",
            model_name="j",
            api_key_encrypted=None,
            is_active=False,
            project_id=None,
            domain_id=world["domain_id"],
            version=1,
        )
        inactive_telemetry = TelemetryProvider(
            code=f"AC-T-OFF-{sfx}",
            name="停用域底座",
            base_url="http://127.0.0.1:8003",
            is_active=False,
            project_id=None,
            domain_id=world["domain_id"],
            version=1,
        )
        db.add_all([inactive_model, inactive_telemetry])
        await db.commit()
        created_models.append(int(inactive_model.id))
        created_telemetry.append(int(inactive_telemetry.id))

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            dev_maint = {
                **await _login(client, world["names"]["dev_maint"]),
                "X-Project-Id": str(world["dev_id"]),
            }
            qa_maint = {
                **await _login(client, world["names"]["qa_maint"]),
                "X-Project-Id": str(world["qa_id"]),
            }
            # 停用模型 Fork：副本必须保持停用
            resp = await client.post(
                f"/models/{created_models[0]}/fork",
                headers=dev_maint,
                json={"code": f"AC-M-OFF-FORK-{sfx}"},
            )
            assert resp.status_code == 201, resp.text
            created_models.append(int(resp.json()["id"]))
            assert resp.json()["is_active"] is False
            # 停用底座 Fork：副本必须保持停用
            resp = await client.post(
                f"/telemetry-providers/{created_telemetry[0]}/fork",
                headers=dev_maint,
                json={"code": f"AC-T-OFF-FORK-{sfx}"},
            )
            assert resp.status_code == 201, resp.text
            created_telemetry.append(int(resp.json()["id"]))
            assert resp.json()["is_active"] is False
            # 覆盖发布：目标域模型无密文且已停用，审批人未补密 -> 保持停用
            async with open_bypass_session() as db:
                stage_source = ModelConfig(
                    code=f"AC-M-OFF-{sfx}",
                    name="阶段源模型",
                    role="JUDGE",
                    base_url="http://127.0.0.1:8001/v1",
                    model_name="j",
                    api_key_encrypted=encrypt_value("sk-stage-secret"),
                    project_id=world["dev_id"],
                )
                db.add(stage_source)
                await db.commit()
                created_models.append(int(stage_source.id))
                stage_source_id = int(stage_source.id)
            resp = await client.post(
                f"/models/{stage_source_id}/publish-to-domain",
                headers=qa_maint,
                json={"overwrite_existing": True},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["is_active"] is False
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                delete(ModelConfig).where(ModelConfig.id.in_(created_models))
            )
            await db.execute(
                delete(TelemetryProvider).where(
                    TelemetryProvider.id.in_(created_telemetry)
                )
            )
            await db.commit()


async def test_l2_fork_strips_secrets_and_publish_requires_domain_write(world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        dev_maint = {**await _login(client, world["names"]["dev_maint"]), "X-Project-Id": str(world["dev_id"])}
        qa_maint = {**await _login(client, world["names"]["qa_maint"]), "X-Project-Id": str(world["qa_id"])}
        # 模型 Fork：api_key / serve_password 绝不随 Fork 复制
        resp = await client.post(f"/models/{world['platform_model']}/fork", headers=dev_maint, json={})
        assert resp.status_code == 201, resp.text
        forked_model = resp.json()
        assert forked_model["api_key"] is None and forked_model["api_key_masked"] == ""
        assert forked_model["forked_from_id"] == world["platform_model"] and forked_model["scope_type"] == "STAGE"
        assert forked_model["upstream_updated"] is False
        # 数据源 Fork：endpoint_url 与 auth_config 清空
        resp = await client.post(f"/data-sources/{world['platform_ds']}/fork", headers=dev_maint, json={})
        assert resp.status_code == 201, resp.text
        forked_ds = resp.json()
        assert forked_ds["endpoint_url"] is None and forked_ds["auth_config"] is None and forked_ds["has_auth"] is False
        # 口径 Fork（无密钥字段，正常复制）
        resp = await client.post(f"/calibers/{world['domain_caliber']}/fork", headers=dev_maint, json={})
        assert resp.status_code == 201, resp.text
        forked_cal = resp.json()
        assert forked_cal["definition"] == "口径定义 v1" and forked_cal["forked_from_version"] == 1
        # 已是阶段私有 → 400
        resp = await client.post(f"/models/{forked_model['id']}/fork", headers=dev_maint, json={})
        assert resp.status_code == 400
        # DEV 维护者无 domain:asset_write → 发布 403；request-publish 可提申请
        resp = await client.post(f"/models/{forked_model['id']}/publish-to-domain", headers=dev_maint, json={})
        assert resp.status_code == 403
        resp = await client.post("/approvals", headers=dev_maint, json={"kind": "ASSET_PUBLISH", "resource_type": "caliber", "resource_id": forked_cal["id"]})
        assert resp.status_code == 200, resp.text
        # QA 维护者（QA 维护权限）编辑并发布口径 → 域版本递增
        resp = await client.put(f"/calibers/{forked_cal['id']}", headers=dev_maint, json={"definition": "口径定义 v2（DEV 调优）"})
        assert resp.status_code == 200, resp.text
        forked_cal_id = forked_cal["id"]
        async with open_bypass_session():
            # 以 DEV 身份发布需要 domain:asset_write；改用 QA 维护者身份（持 QA 维护权限）发布同口径的阶段副本
            from_agent_eval = None
            _ = from_agent_eval
        resp = await client.post(f"/calibers/{forked_cal_id}/publish-to-domain", headers=qa_maint, json={"overwrite_existing": True})
        assert resp.status_code == 200, resp.text
        published = resp.json()
        assert published["scope_type"] == "DOMAIN" and published["version"] == 2 and published["definition"].startswith("口径定义 v2")
        # 不显式 overwrite 时同编码冲突 409
        resp = await client.post(f"/calibers/{forked_cal_id}/publish-to-domain", headers=qa_maint, json={})
        assert resp.status_code == 409


async def test_upstream_masking_sync_impact_and_soft_deprecate(world: dict) -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        dev_maint = {**await _login(client, world["names"]["dev_maint"]), "X-Project-Id": str(world["dev_id"])}
        qa_maint = {**await _login(client, world["names"]["qa_maint"]), "X-Project-Id": str(world["qa_id"])}
        # Fork 域模型（v1）→ 域侧升版 v2 → 阶段副本出现「上游已更新」遮蔽
        resp = await client.post(f"/models/{world['domain_model']}/fork", headers=dev_maint, json={})
        assert resp.status_code == 201, resp.text
        local_id = resp.json()["id"]
        async with open_bypass_session() as db:
            domain_model = await db.get(ModelConfig, world["domain_model"])
            domain_model.version = 2
            domain_model.name = "域模型 v2"
            await db.commit()
        resp = await client.get("/models", headers=dev_maint, params={"page_size": 200})
        rows = {row["id"]: row for row in resp.json()["items"]}
        assert rows[local_id]["upstream_updated"] is True and rows[local_id]["upstream_version"] == 2
        # 吸收上游：名称同步、本地版本递增、遮蔽消除，api_key 仍不复制
        resp = await client.post(f"/models/{local_id}/sync-upstream", headers=dev_maint)
        assert resp.status_code == 200, resp.text
        synced = resp.json()
        assert synced["name"] == "域模型 v2" and synced["upstream_updated"] is False and synced["api_key"] is None
        assert "name" in synced["changed_fields"]
        resp = await client.post(f"/models/{local_id}/sync-upstream", headers=dev_maint)
        assert resp.status_code == 409
        # 影响面预检：域口径被 DEV 活跃用例引用
        resp = await client.get(f"/calibers/{world['domain_caliber']}/impact", headers=dev_maint)
        assert resp.status_code == 200, resp.text
        impact = resp.json()
        assert impact["dev_cases"] >= 1 and impact["total"] >= 1
        # 防误删：有活跃引用的共享资产禁止物理删除 → 409；软废弃放行
        resp = await client.delete(f"/calibers/{world['domain_caliber']}", headers=qa_maint)
        assert resp.status_code == 409, resp.text
        resp = await client.post(f"/calibers/{world['domain_caliber']}/deprecate", headers=qa_maint)
        assert resp.status_code == 200, resp.text
        assert resp.json()["deprecated_at"] is not None
        async with open_bypass_session() as db:
            row = await db.get(Caliber, world["domain_caliber"])
            assert row.deprecated_at is not None
            # 恢复以便其他用例复用
            row.deprecated_at = None
            await db.commit()
        # DOMAIN → PLATFORM：非超管直办 403（应走 /approvals）；超管执行 → 平台副本且密钥剥离
        resp = await client.post(f"/models/{world['domain_model']}/promote-platform", headers=qa_maint)
        assert resp.status_code == 403, resp.text
        admin = await _login(client, settings.admin_username)
        resp = await client.post(f"/models/{world['domain_model']}/promote-platform", headers={**admin, "X-Project-Id": str(world["qa_id"])})
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "PROMOTED"
        async with open_bypass_session() as db:
            promoted = (await db.execute(select(ModelConfig).where(ModelConfig.code == f"AC-M-DOM-{world['sfx']}", ModelConfig.project_id.is_(None), ModelConfig.domain_id.is_(None)))).scalar_one()
            assert promoted.api_key_encrypted is None
            assert promoted.is_active is False
            await db.delete(promoted)
            await db.commit()


async def test_capability_routes_by_data_source_code_per_stage(world: dict) -> None:
    """逻辑共享 Capability 执行时按 DataSource.code 走 STAGE > DOMAIN > PLATFORM 就近路由。"""
    async with open_bypass_session() as db:
        capability = await db.get(Capability, world["capability"])
        domain_ds = await db.get(DataSource, world["domain_ds"])
        assert capability.source_id == domain_ds.id
    from agent_eval.core.context import project_context

    # DEV 阶段上下文：路由到 DEV 同名库
    from agent_eval.db.session import SessionLocal

    with project_context(world["dev_id"], "DEV", domain_id=world["domain_id"]):
        async with SessionLocal() as db:
            routed = await resolve_capability_source(db, capability, domain_ds)
            assert routed.id == world["dev_ds"] and routed.endpoint_url == "http://10.1.0.1/dev"
    # 无阶段同名库时回退域共享库
    with project_context(world["qa_id"], "QA", domain_id=world["domain_id"]):
        async with SessionLocal() as db:
            routed = await resolve_capability_source(db, capability, domain_ds)
            assert routed.id == world["domain_ds"] and routed.endpoint_url == "http://10.1.0.2/domain"
    # 未配置逻辑编码时沿用原绑定
    async with open_bypass_session() as db:
        cap = await db.get(Capability, world["capability"])
        cap.source_code = None
        domain_ds = await db.get(DataSource, world["domain_ds"])
        domain_ds.code = f"RENAMED_{world['sfx']}"
        await db.commit()
        try:
            routed = await resolve_capability_source(db, cap, domain_ds)
            assert routed.id == domain_ds.id
        finally:
            cap.source_code = f"BILLING_DB_{world['sfx']}"
            domain_ds.code = f"BILLING_DB_{world['sfx']}"
            await db.commit()


# --------------------------------------------------------------------------- #
# ARCH-001 审计修复回归：FIX-03（环境跨阶段双通道与 PERSONAL 隔离）
# --------------------------------------------------------------------------- #
async def _set_env(env_id: int, **values) -> None:
    async with open_bypass_session() as db:
        env = await db.get(Environment, env_id)
        for key, value in values.items():
            setattr(env, key, value)
        await db.commit()


async def _env_row(env_id: int) -> Environment:
    async with open_bypass_session() as db:
        env = (
            await db.execute(select(Environment).where(Environment.id == env_id))
        ).scalar_one()
        await db.refresh(env)
        return env


async def test_fix03_clone_and_sync_mask_headers_template_and_pre_hook(world: dict) -> None:
    """P0-01：clone-template / sync-protocol 彻底脱敏 headers_template 与 pre_hook，且同步不覆盖本端凭证。"""
    literal_secrets = ("qa-literal-api-key-777", "hook-header-secret-888", "hook-body-password-999")
    await _set_env(
        world["qa_env"],
        headers_template={"Authorization": "Bearer {{API_TOKEN}}", "X-Api-Key": "qa-literal-api-key-777", "X-App-Id": "bill-app"},
        pre_hook={
            "enabled": True,
            "method": "POST",
            "path": "/api/auth/token",
            "headers": {"X-Internal-Token": "hook-header-secret-888", "X-Trace": "on"},
            "body": {"password": "hook-body-password-999", "username": "qa-hook"},
            "extract": None,
            "token_jsonpath": "$.data.token",
            "token_var": "auth_token",
            "cache_seconds": 300,
        },
    )
    await _set_env(world["dev_env"], headers_template={"X-Api-Key": "dev-own-api-key-123", "Authorization": "Bearer dev-own-auth-555"}, pre_hook=None)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        dev_maint = {**await _login(client, world["names"]["dev_maint"]), "X-Project-Id": str(world["dev_id"])}
        # 模板列表本身也必须脱敏
        rows = {row["id"]: row for row in (await client.get("/environments/domain-templates", headers=dev_maint)).json()}
        listing = str(rows[world["qa_env"]])
        for secret in literal_secrets:
            assert secret not in listing, secret
        # 克隆：敏感字面量全部剥离，占位符 / 非敏感结构保留
        code = f"AC-CLONE-FIX03-{world['sfx']}"
        resp = await client.post("/environments/clone-template", headers=dev_maint, json={"template_id": world["qa_env"], "code": code, "name": "FIX03 克隆"})
        assert resp.status_code == 201, resp.text
        for secret in literal_secrets:
            assert secret not in resp.text, secret
        row = await _env_row(resp.json()["id"])
        # 敏感键下的混合字面量（Bearer {{API_TOKEN}}）与纯明文全部剥离，非敏感结构保留
        assert row.headers_template == {"X-App-Id": "bill-app"}
        assert row.pre_hook["headers"] == {"X-Trace": "on"} and row.pre_hook["body"] == {"username": "qa-hook"}
        assert row.pre_hook["path"] == "/api/auth/token" and row.visibility == "PERSONAL" and row.owner_user_id == world["ids"]["dev_maint"]
        # 同步：源端脱敏占位符不得覆盖或清掉本环境原有凭证（X-Api-Key / Authorization 仍为 DEV 自己的值）
        resp = await client.post(f"/environments/{world['dev_env']}/sync-protocol", headers=dev_maint, json={"template_id": world["qa_env"]})
        assert resp.status_code == 200, resp.text
        for secret in literal_secrets:
            assert secret not in resp.text, secret
        synced = await _env_row(world["dev_env"])
        assert synced.headers_template == {"X-Api-Key": "dev-own-api-key-123", "Authorization": "Bearer dev-own-auth-555", "X-App-Id": "bill-app"}
        assert synced.pre_hook["headers"] == {"X-Trace": "on"} and synced.pre_hook["body"] == {"username": "qa-hook"}
        assert synced.basic_auth["username"] == "dev" and synced.base_url == "http://127.0.0.1:65502"
        async with open_bypass_session() as db:
            await db.execute(delete(Environment).where(Environment.code == code))
            await db.commit()


async def test_fix03_private_personal_environment_idor_404(world: dict) -> None:
    """P0-02：clone-template / sync-protocol 的源环境必须是活跃的 SHARED 或显式共享的 PERSONAL。"""
    sfx = world["sfx"]
    async with open_bypass_session() as db:
        private = Environment(code=f"AC-QA-PRIV-{sfx}", name="QA 私有个人环境", base_url="http://127.0.0.1:65510", visibility="PERSONAL", owner_user_id=world["ids"]["qa_maint"], project_id=world["qa_id"], api_path="/private-secret")
        inactive = Environment(code=f"AC-QA-OFF-{sfx}", name="QA 已停用共享环境", base_url="http://127.0.0.1:65511", visibility="SHARED", is_active=False, project_id=world["qa_id"], api_path="/off")
        db.add_all([private, inactive])
        await db.flush()
        private_id, inactive_id = private.id, inactive.id
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        dev_maint = {**await _login(client, world["names"]["dev_maint"]), "X-Project-Id": str(world["dev_id"])}
        listed = {row["id"] for row in (await client.get("/environments/domain-templates", headers=dev_maint)).json()}
        assert private_id not in listed and inactive_id not in listed
        assert world["qa_personal"] in listed and world["qa_env"] in listed
        for template_id in (private_id, inactive_id):
            resp = await client.post("/environments/clone-template", headers=dev_maint, json={"template_id": template_id, "code": f"X-{template_id}", "name": "idor"})
            assert resp.status_code == 404, (template_id, resp.text)
            resp = await client.post(f"/environments/{world['dev_env']}/sync-protocol", headers=dev_maint, json={"template_id": template_id})
            assert resp.status_code == 404, (template_id, resp.text)
    async with open_bypass_session() as db:
        await db.execute(delete(Environment).where(Environment.id.in_([private_id, inactive_id])))
        await db.commit()


async def test_fix03_project_owner_only_metadata_and_archive_on_others_personal_env(world: dict) -> None:
    """P0-03：PROJECT_OWNER 对他人 PERSONAL 环境仅元数据查看与归档，编辑/删/改变量/探活/预览/调试全部 403。"""
    sfx = world["sfx"]
    async with open_bypass_session() as db:
        owner_id = await _make_user(db, f"ac_fix03_owner_{sfx}", (("ask-bill-dev", "PROJECT_OWNER"),))
        runner_id = await _make_user(db, f"ac_fix03_runner_{sfx}", (("ask-bill-dev", "PROJECT_RUNNER"),))
        victim = Environment(
            code=f"AC-DEV-VICTIM-{sfx}", name="他人个人环境", base_url="http://127.0.0.1:65512", visibility="PERSONAL",
            owner_user_id=runner_id, project_id=world["dev_id"], api_path="/v",
            basic_auth={"username": "r", "password_encrypted": encrypt_value("victim-basic-secret-321")},
        )
        victim.variables.append(EnvironmentVariable(project_id=world["dev_id"], key="V_TOKEN", value_encrypted=encrypt_value("victim-token-secret-654"), is_secret=True))
        db.add(victim)
        await db.flush()
        victim_id = victim.id
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        owner = {**await _login(client, f"ac_fix03_owner_{sfx}"), "X-Project-Id": str(world["dev_id"])}
        url = f"/environments/{victim_id}"
        # 元数据可见、密钥不可见
        resp = await client.get(url, headers=owner)
        assert resp.status_code == 200, resp.text
        assert resp.json()["basic_auth"]["password"] is None and resp.json()["variables"][0]["value_plain"] is None
        resp = await client.get(f"{url}/variables", headers=owner)
        assert resp.status_code == 200 and resp.json()[0]["value_plain"] is None
        # 一切写 / 调试操作严格 403
        assert (await client.put(url, headers=owner, json={"name": "hijack"})).status_code == 403
        assert (await client.delete(url, headers=owner)).status_code == 403
        assert (await client.put(f"{url}/variables", headers=owner, json={"variables": [{"key": "V_TOKEN", "value": "pwn", "is_secret": True}]})).status_code == 403
        assert (await client.post(f"{url}/health-check", headers=owner)).status_code == 403
        assert (await client.post(f"{url}/preview", headers=owner, json={"case_id": world["case"]})).status_code == 403
        assert (await client.post(f"{url}/debug-chat", headers=owner, json={"case_id": world["case"], "query": "hi"})).status_code == 403
        assert (await client.post(f"{url}/sync-protocol", headers=owner, json={"template_id": world["qa_env"]})).status_code == 403
        # 用例绑定他人个人环境 → 403（同一条 assert_environment_access）
        resp = await client.post("/cases", headers=owner, json={"code": f"AC-FIX03-CASE-{sfx}", "name": "绑定他人环境", "case_type": "SINGLE", "priority": "P1", "query": "q", "expected_answer": "a", "grading_mode": "LEGACY", "input_type": "CLEAR", "environment_id": victim_id})
        assert resp.status_code == 403, resp.text
        # 归档 / 取消归档是负责人唯一被允许的写操作
        resp = await client.post(f"{url}/archive", headers=owner)
        assert resp.status_code == 200, resp.text
        assert (await _env_row(victim_id)).is_archived is True
        assert (await client.post(f"{url}/unarchive", headers=owner)).status_code == 200
        # 环境仍完整无篡改
        row = await _env_row(victim_id)
        assert row.name == "他人个人环境" and row.basic_auth["username"] == "r" and row.owner_user_id == runner_id
    async with open_bypass_session() as db:
        await db.execute(delete(Environment).where(Environment.id == victim_id))
        ids = [owner_id, runner_id]
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(ids)))
        await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id.in_(ids)))
        await db.execute(delete(SysUser).where(SysUser.id.in_(ids)))
        await db.commit()


async def test_fix03_qa_shared_environment_bypass_closed(world: dict) -> None:
    """P0-05：无 env:manage_shared 的 QA 成员不得借创建 / 克隆 / 翻转得到 SHARED 环境。"""
    sfx = world["sfx"]
    async with open_bypass_session() as db:
        runner_id = await _make_user(db, f"ac_fix03_qarunner_{sfx}", (("ask-bill-qa", "PROJECT_RUNNER"),))
        await db.commit()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        runner = {**await _login(client, f"ac_fix03_qarunner_{sfx}"), "X-Project-Id": str(world["qa_id"])}
        qa_maint = {**await _login(client, world["names"]["qa_maint"]), "X-Project-Id": str(world["qa_id"])}
        created: list[int] = []
        try:
            base = {"code": f"AC-FIX03-R-{sfx}", "name": "runner env", "base_url": "http://127.0.0.1:65513"}
            assert (await client.post("/environments", headers=runner, json={**base, "visibility": "SHARED"})).status_code == 403
            assert (await client.post("/environments", headers=runner, json={**base, "allow_dev_debug": True})).status_code == 403
            resp = await client.post("/environments", headers=runner, json=base)
            assert resp.status_code == 200, resp.text
            created.append(resp.json()["id"])
            assert resp.json()["visibility"] == "PERSONAL"
            # 同项目环境不是「对端模板」→ 404
            assert (await client.post("/environments/clone-template", headers=runner, json={"template_id": world["qa_env"], "code": f"AC-FIX03-C0-{sfx}", "name": "clone"})).status_code == 404
            # 克隆同域 DEV 共享模板：无 env:manage_shared 只能落为本人 PERSONAL（不得成为 SHARED）
            async with open_bypass_session() as db:
                dev_shared = Environment(code=f"AC-FIX03-DS-{sfx}", name="DEV 共享模板", base_url="http://127.0.0.1:65516", visibility="SHARED", project_id=world["dev_id"], api_path="/dev-shared", headers_template={"Authorization": "Bearer {{DEV_TOKEN}}"})
                db.add(dev_shared)
                await db.flush()
                dev_shared_id = dev_shared.id
                await db.commit()
            resp = await client.post("/environments/clone-template", headers=runner, json={"template_id": dev_shared_id, "code": f"AC-FIX03-C-{sfx}", "name": "clone"})
            assert resp.status_code == 201, resp.text
            created.append(resp.json()["id"])
            assert resp.json()["visibility"] == "PERSONAL" and resp.json()["api_path"] == "/dev-shared"
            assert (await _env_row(created[-1])).owner_user_id == runner_id
            async with open_bypass_session() as db:
                await db.execute(delete(Environment).where(Environment.id == dev_shared_id))
                await db.commit()
            # 翻转为 SHARED → 403
            resp = await client.put(f"/environments/{created[0]}", headers=runner, json={"visibility": "SHARED"})
            assert resp.status_code == 403, resp.text
            assert (await _env_row(created[0])).visibility == "PERSONAL"
            # 维护者可创建 SHARED，但切回 PERSONAL 时归属本人并关闭 allow_dev_debug
            resp = await client.post("/environments", headers=qa_maint, json={"code": f"AC-FIX03-M-{sfx}", "name": "maint shared", "base_url": "http://127.0.0.1:65514", "visibility": "SHARED", "allow_dev_debug": True})
            assert resp.status_code == 200, resp.text
            shared_id = resp.json()["id"]
            created.append(shared_id)
            assert resp.json()["visibility"] == "SHARED" and resp.json()["allow_dev_debug"] is True
            resp = await client.put(f"/environments/{shared_id}", headers=qa_maint, json={"visibility": "PERSONAL"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["visibility"] == "PERSONAL" and resp.json()["allow_dev_debug"] is False
            assert (await _env_row(shared_id)).owner_user_id == world["ids"]["qa_maint"]
            # 无 env:manage_shared 的成员修改 QA 共享环境仍 403
            resp = await client.post("/environments", headers=qa_maint, json={"code": f"AC-FIX03-S2-{sfx}", "name": "shared2", "base_url": "http://127.0.0.1:65515", "visibility": "SHARED"})
            created.append(resp.json()["id"])
            assert (await client.put(f"/environments/{created[-1]}", headers=runner, json={"name": "x"})).status_code == 403
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(Environment).where(Environment.id.in_(created)))
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == runner_id))
                await db.execute(delete(SysAuditLog).where(SysAuditLog.actor_id == runner_id))
                await db.execute(delete(SysUser).where(SysUser.id == runner_id))
                await db.commit()


async def test_fix03_domain_debug_chat_redacts_base_url_and_hook_secrets(world: dict) -> None:
    """P1-11：同域代理调试的报错与 request_preview 不得泄露 QA 内网地址与模板 / 前置接口敏感值。"""
    hook_secret = "hook-live-secret-4242"
    await _set_env(
        world["qa_env"],
        allow_dev_debug=True,
        pre_hook={
            "enabled": True, "method": "POST", "path": "/api/auth/token",
            "headers": {"X-Internal-Token": hook_secret}, "body": {"password": "hook-body-live-777"},
            "extract": None, "token_jsonpath": "$.data.token", "token_var": "auth_token", "cache_seconds": 300,
        },
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        dev_maint = {**await _login(client, world["names"]["dev_maint"]), "X-Project-Id": str(world["dev_id"])}
        resp = await client.post(f"/environments/domain-debug/{world['qa_env']}/debug-chat", headers=dev_maint, json={"case_id": world["case"], "query": "你好"})
        assert resp.status_code == 200, resp.text
        text = resp.text
        for secret in (hook_secret, "hook-body-live-777", "65500", "127.0.0.1", "qa-token-secret-value", "qa-basic-secret-123"):
            assert secret not in text, secret
        # pre_hook.path 非相对路径时在发出任何请求前被拒绝
        await _set_env(world["qa_env"], pre_hook={"enabled": True, "method": "POST", "path": "http://evil.example.com/steal", "headers": {}, "body": None, "extract": None, "token_jsonpath": "$.data.token", "token_var": "auth_token", "cache_seconds": 300})
        resp = await client.post(f"/environments/domain-debug/{world['qa_env']}/debug-chat", headers=dev_maint, json={"case_id": world["case"], "query": "你好"})
        assert resp.status_code in {400, 403, 422}, resp.text
    await _set_env(world["qa_env"], allow_dev_debug=False, pre_hook=None)


# --------------------------------------------------------------------------- #
# ARCH-001 审计修复回归：FIX-04（L2 全资产协作闭环）
# --------------------------------------------------------------------------- #
async def _make_prompt(db, *, code: str, name: str, project_id: int | None, domain_id: int | None, content: str, version: int = 1) -> int:
    from agent_eval.models.prompt_template import PromptTemplate

    template = PromptTemplate(code=code, name=name, template_type="USER_SIMULATOR", current_version=version, project_id=project_id, domain_id=domain_id, is_builtin=False, is_active=True)
    db.add(template)
    await db.flush()
    db.add(PromptTemplateVersion(template_id=template.id, version=version, content=content, variables=["q"], changelog="init", created_by="ac"))
    await db.flush()
    return int(template.id)


async def _prompt_versions(db, template_id: int) -> list[int]:

    return sorted((await db.execute(select(PromptTemplateVersion.version).where(PromptTemplateVersion.template_id == template_id))).scalars().all())


async def test_fix04_capability_routes_by_source_code_across_stage(world: dict) -> None:
    """P0-09：Capability 仅凭 source_code 跨阶段在 QA 解析数据源；发布入域自动回填 source_code 并清空私有 source_id。"""
    from agent_eval.core.context import project_context
    from agent_eval.db.session import SessionLocal
    from agent_eval.services.capability.service import resolve_capability_datasource

    sfx = world["sfx"]
    async with open_bypass_session() as db:
        dev_ds = await db.get(DataSource, world["dev_ds"])
        qa_cap = Capability(key=f"AC-CAP-QA-{sfx}", name="QA 阶段能力", kind="API", source_id=dev_ds.id, source_code=f"BILLING_DB_{sfx}", query_text="SELECT 1", project_id=world["qa_id"], domain_id=None, status="CERTIFIED")
        legacy = Capability(key=f"AC-CAP-LEGACY-{sfx}", name="QA 旧绑定能力", kind="API", source_id=dev_ds.id, source_code=None, query_text="SELECT 1", project_id=world["qa_id"], domain_id=None, status="CERTIFIED")
        db.add_all([qa_cap, legacy])
        await db.flush()
        qa_cap_id, legacy_id = qa_cap.id, legacy.id
        await db.commit()
    try:
        with project_context(world["qa_id"], "QA", domain_id=world["domain_id"]):
            async with SessionLocal() as db:
                routed = await resolve_capability_datasource(db, await db.get(Capability, qa_cap_id))
                assert routed is not None and routed.id == world["domain_ds"], "应按 source_code 路由到 QA 可见的同编码数据源"
                # 旧路径（仅 source_id 指向 DEV 私有库）在 QA 的 RLS 下不可见 → 解析失败，证明必须回填 source_code
                assert await resolve_capability_datasource(db, await db.get(Capability, legacy_id)) is None
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            qa_maint = {**await _login(client, world["names"]["qa_maint"]), "X-Project-Id": str(world["qa_id"])}
            # 创建能力可直接声明 source_code（契约字段）
            resp = await client.post("/capabilities", headers=qa_maint, json={"key": f"AC-CAP-NEW-{sfx}", "name": "new", "kind": "API", "source_code": f"BILLING_DB_{sfx}", "query_text": "SELECT 2"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["source_code"] == f"BILLING_DB_{sfx}" and "forked_from_id" in resp.json()
            new_cap_id = resp.json()["id"]
            # 发布仅绑定 DEV 私有库的阶段能力入域 → 回填 source_code、清空 source_id
            resp = await client.post(f"/capabilities/{legacy_id}/publish-to-domain", headers=qa_maint, json={})
            assert resp.status_code == 200, resp.text
            published_id = resp.json()["id"]
            async with open_bypass_session() as db:
                published = await db.get(Capability, published_id)
                assert published.project_id is None and published.domain_id == world["domain_id"]
                assert published.source_code == f"BILLING_DB_{sfx}" and published.source_id is None
                await db.delete(published)
                await db.delete(await db.get(Capability, new_cap_id))
                await db.commit()
    finally:
        async with open_bypass_session() as db:
            await db.execute(delete(Capability).where(Capability.id.in_([qa_cap_id, legacy_id])))
            await db.commit()


async def test_fix04_prompt_sync_promote_fork_publish_materialize_versions(world: dict) -> None:
    """P0-10：PromptTemplate 的 sync-upstream / promote-platform / fork / publish 均写入完整 PromptTemplateVersion 行。"""
    sfx = world["sfx"]
    code = f"AC-P-{sfx}"
    async with open_bypass_session() as db:
        domain_prompt_id = await _make_prompt(db, code=code, name="域 Prompt", project_id=None, domain_id=world["domain_id"], content="域模板 v1")
        await db.commit()
    platform_copy_id: int | None = None
    fork_id: int | None = None
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        try:
            dev_maint = {**await _login(client, world["names"]["dev_maint"]), "X-Project-Id": str(world["dev_id"])}
            qa_maint = {**await _login(client, world["names"]["qa_maint"]), "X-Project-Id": str(world["qa_id"])}
            admin = {**await _login(client, settings.admin_username), "X-Project-Id": str(world["qa_id"])}
            # fork：forked_from_version 锁定上游版本，且本地 v1 版本行完整
            resp = await client.post(f"/prompts/{domain_prompt_id}/fork", headers=dev_maint, json={})
            assert resp.status_code == 201, resp.text
            fork_id = resp.json()["id"]
            assert resp.json()["forked_from_id"] == domain_prompt_id and resp.json()["forked_from_version"] == 1
            async with open_bypass_session() as db:
                assert await _prompt_versions(db, fork_id) == [1]
                # 域侧升版 v2
                domain_prompt = await db.get(PromptTemplate, domain_prompt_id)
                domain_prompt.current_version = 2
                from agent_eval.models.prompt_template import PromptTemplateVersion

                db.add(PromptTemplateVersion(template_id=domain_prompt_id, version=2, content="域模板 v2", variables=["q"], changelog="v2", created_by="ac"))
                await db.commit()
            # sync-upstream：本地写入 v2 版本行并更新 current_version / forked_from_version
            resp = await client.post(f"/prompts/{fork_id}/sync-upstream", headers=dev_maint)
            assert resp.status_code == 200, resp.text
            assert resp.json()["current_version"] == 2 and resp.json()["upstream_updated"] is False
            async with open_bypass_session() as db:
                assert await _prompt_versions(db, fork_id) == [1, 2]
                fork = await db.get(PromptTemplate, fork_id)
                assert fork.forked_from_version == 2
            # R2-D05：同步后内容与域 v2 完全一致，publish-to-domain 幂等跳过，
            # 不生成重复内容版本；源副本血缘基线仍对齐到目标父模板 v2。
            resp = await client.post(f"/prompts/{fork_id}/publish-to-domain", headers=qa_maint, json={"overwrite_existing": True})
            assert resp.status_code == 200, resp.text
            assert resp.json()["current_version"] == 2
            assert resp.json()["id"] == domain_prompt_id
            async with open_bypass_session() as db:
                assert await _prompt_versions(db, domain_prompt_id) == [1, 2]
                fork = await db.get(PromptTemplate, fork_id)
                assert fork.forked_from_id == domain_prompt_id and fork.forked_from_version == 2
            # promote-platform：PLATFORM 副本带 v1 版本行
            resp = await client.post(f"/prompts/{domain_prompt_id}/promote-platform", headers=admin)
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "PROMOTED"
            platform_copy_id = resp.json()["id"]
            async with open_bypass_session() as db:
                assert await _prompt_versions(db, platform_copy_id) == [1]
                copy = await db.get(PromptTemplate, platform_copy_id)
                assert copy.project_id is None and copy.domain_id is None and copy.forked_from_version == 2
        finally:
            async with open_bypass_session() as db:
                ids = [x for x in (domain_prompt_id, fork_id, platform_copy_id) if x is not None]
                await db.execute(delete(PromptTemplateVersion).where(PromptTemplateVersion.template_id.in_(ids)))
                await db.execute(delete(PromptTemplate).where(PromptTemplate.id.in_(ids)))
                await db.commit()


async def test_fix04_content_put_bumps_version_decoration_and_delete_guard(world: dict) -> None:
    """P1-12a：内容 PUT 版本递增；列表 / 详情统一 decorate_collaboration；被引用的共享能力禁止物理删除（409）。"""
    sfx = world["sfx"]
    async with open_bypass_session() as db:
        domain_caliber = await db.get(Caliber, world["domain_caliber"])
        domain_model = await db.get(ModelConfig, world["domain_model"])
        domain_ds = await db.get(DataSource, world["domain_ds"])
        cap = Capability(key=f"AC-CAP-REF-{sfx}", name="被引用能力", kind="API", source_id=domain_ds.id, query_text="SELECT 1", project_id=None, domain_id=world["domain_id"], status="CERTIFIED")
        db.add(cap)
        await db.flush()
        ref_case = TestCase(project_id=world["dev_id"], code=f"AC-CASE-REF-{sfx}", name="引用能力", case_type="SINGLE", status="ACTIVE", priority="P1", tags=["arch001"], query="q", expected_answer="a", grading_mode="LEGACY", input_type="CLEAR", plan_spec={"capabilities": [f"AC-CAP-REF-{sfx}"]}, current_version=1, created_by="ac", updated_by="ac", lineage_key=uuid.uuid4().hex, case_tier="DEV_WORKING", origin_type="MANUAL")
        db.add(ref_case)
        await db.flush()
        db.add(TestCaseRevision(case_id=ref_case.id, project_id=world["dev_id"], version=1, change_type="CREATE", operator="ac", summary="ac", snapshot=build_snapshot(ref_case)))
        await db.commit()
        caliber_v, model_v, ds_v, cap_id, ref_case_id = domain_caliber.version, domain_model.version, domain_ds.version, cap.id, ref_case.id
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        qa_maint = {**await _login(client, world["names"]["qa_maint"]), "X-Project-Id": str(world["qa_id"])}
        dev_maint = {**await _login(client, world["names"]["dev_maint"]), "X-Project-Id": str(world["dev_id"])}
        try:
            for path, before in ((f"/calibers/{world['domain_caliber']}", caliber_v), (f"/models/{world['domain_model']}", model_v), (f"/data-sources/{world['domain_ds']}", ds_v)):
                resp = await client.put(path, headers=qa_maint, json={"name": "版本递增验证"})
                assert resp.status_code == 200, (path, resp.text)
                assert resp.json()["version"] == int(before) + 1, path
                assert "forked_from_id" in resp.json() and "upstream_updated" in resp.json()
            # 列表 / 详情统一 decorate
            resp = await client.get(f"/capabilities/{cap_id}", headers=dev_maint)
            assert resp.status_code == 200 and "forked_from_id" in resp.json() and "upstream_updated" in resp.json()
            resp = await client.get("/capabilities", headers=dev_maint, params={"page_size": 200})
            assert resp.status_code == 200 and all("upstream_updated" in row for row in resp.json()["items"])
            resp = await client.get(f"/data-sources/{world['domain_ds']}", headers=dev_maint)
            assert "forked_from_id" in resp.json()
            # 影响面：按资源类型统计真实引用（能力被 DEV 活跃用例取数计划引用）
            resp = await client.get(f"/capabilities/{cap_id}/impact", headers=dev_maint)
            assert resp.status_code == 200 and resp.json()["dev_cases"] >= 1, resp.text
            # 物理删除 409 → 软废弃 200
            resp = await client.delete(f"/capabilities/{cap_id}", headers=qa_maint)
            assert resp.status_code == 409, resp.text
            resp = await client.post(f"/capabilities/{cap_id}/deprecate", headers=qa_maint)
            assert resp.status_code == 200 and resp.json()["deprecated_at"] is not None
            # 协作路由 payload 可省略（无请求体）
            async with open_bypass_session() as db:
                probe = ModelConfig(code=f"AC-M-PROBE-{sfx}", name="探针模型", role="JUDGE", base_url="http://127.0.0.1:8001/v1", model_name="j", api_key_encrypted=encrypt_value("sk-probe-secret"), project_id=None, domain_id=None)
                db.add(probe)
                await db.commit()
                probe_id = probe.id
            resp = await client.post(f"/models/{probe_id}/fork", headers=dev_maint)
            assert resp.status_code == 201, resp.text
            forked_cal_id = resp.json()["id"]
            assert resp.json()["forked_from_id"] == probe_id and resp.json()["api_key"] is None
            async with open_bypass_session() as db:
                await db.execute(delete(ModelConfig).where(ModelConfig.id.in_([forked_cal_id, probe_id])))
                await db.commit()
        finally:
            async with open_bypass_session() as db:
                await db.execute(delete(TestCaseRevision).where(TestCaseRevision.case_id == ref_case_id))
                await db.execute(delete(TestCase).where(TestCase.id == ref_case_id))
                await db.execute(delete(Capability).where(Capability.id == cap_id))
                await db.commit()


async def test_base01_r102_domain_templates_clone_sync_preserve_business_fields(
    world: dict,
) -> None:
    """BASE-01 / R1-02：跨阶段列表只脱敏真凭据，保留 email/phone/key/sig，克隆/同步不落 ***。"""
    sfx = uuid.uuid4().hex[:6]
    env_ids: list[int] = []
    user_id: int | None = None
    try:
        async with open_bypass_session() as db:
            qa_env = Environment(
                code=f"AC-BA01-{sfx}",
                name="BASE-01 QA 共享协议",
                base_url="http://127.0.0.1:65500",
                visibility="SHARED",
                project_id=world["qa_id"],
                api_path="/api/chat",
                headers_template={"X-Plain": "ok", "X-Api-Key": "APIKEY-BA01"},
                body_template={
                    "query": "{{query}}",
                    "app_secret": "SECRET-BA01",
                    "key": "order_status",
                    "sig": "biz-sig",
                    "email": "ops@example.com",
                    "phone": "13800000000",
                },
                pre_hook={
                    "enabled": True,
                    "method": "POST",
                    "path": "/auth",
                    "headers": {
                        "X-Plain": "on",
                        "Authorization": "Bearer HDR-SECRET-BA01",
                    },
                    "body": {
                        "password": "PW-BA01",
                        "email": "ops@example.com",
                        "phone": "13800000000",
                        "key": "order_status",
                        "sig": "biz-sig",
                    },
                },
            )
            db.add(qa_env)
            await db.flush()
            template_id = int(qa_env.id)
            dev_target = Environment(
                code=f"AC-BA01-DEV-{sfx}",
                name="BASE-01 DEV 目标环境",
                base_url="http://127.0.0.1:65502",
                visibility="PERSONAL",
                owner_user_id=world["ids"]["dev_maint"],
                project_id=world["dev_id"],
                api_path="/old",
                body_template={"app_secret": "DEV-LOCAL-SECRET", "local": "keep"},
            )
            db.add(dev_target)
            await db.flush()
            target_id = int(dev_target.id)
            user_id = await _make_user(
                db,
                f"ac_ba01_viewer_{sfx}",
                (("ask-bill-dev", "PROJECT_VIEWER"),),
            )
            await db.commit()
            env_ids.extend([template_id, target_id])

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url=BASE, timeout=60
        ) as client:
            viewer = {
                **await _login(client, f"ac_ba01_viewer_{sfx}"),
                "X-Project-Id": str(world["dev_id"]),
            }
            listed = await client.get("/environments/domain-templates", headers=viewer)
            assert listed.status_code == 200, listed.text
            row = next(item for item in listed.json() if item["id"] == template_id)
            body = row["body_template"]
            assert body["app_secret"] == "***"
            assert body["key"] == "order_status" and body["sig"] == "biz-sig"
            assert body["email"] == "ops@example.com"
            assert body["phone"] == "13800000000"
            hook_body = row["pre_hook"]["body"]
            assert hook_body["password"] == "***"
            assert hook_body["key"] == "order_status" and hook_body["sig"] == "biz-sig"
            assert hook_body["email"] == "ops@example.com"
            assert hook_body["phone"] == "13800000000"
            assert "SECRET-BA01" not in listed.text
            assert "PW-BA01" not in listed.text

            dev_maint = {
                **await _login(client, world["names"]["dev_maint"]),
                "X-Project-Id": str(world["dev_id"]),
            }
            clone_code = f"AC-BA01-CLONE-{sfx}"
            cloned = await client.post(
                "/environments/clone-template",
                headers=dev_maint,
                json={
                    "template_id": template_id,
                    "code": clone_code,
                    "name": "BASE-01 克隆环境",
                    "base_url": "http://127.0.0.1:65503",
                },
            )
            assert cloned.status_code == 201, cloned.text
            clone_id = int(cloned.json()["id"])
            env_ids.append(clone_id)
            assert "SECRET-BA01" not in cloned.text
            async with open_bypass_session() as db:
                clone_row = await db.get(Environment, clone_id)
                assert clone_row is not None
                assert clone_row.body_template == {
                    "query": "{{query}}",
                    "key": "order_status",
                    "sig": "biz-sig",
                    "email": "ops@example.com",
                    "phone": "13800000000",
                }
                assert "***" not in str(clone_row.body_template)
                assert clone_row.pre_hook["body"] == {
                    "email": "ops@example.com",
                    "phone": "13800000000",
                    "key": "order_status",
                    "sig": "biz-sig",
                }
                assert clone_row.pre_hook["headers"] == {"X-Plain": "on"}

            synced = await client.post(
                f"/environments/{target_id}/sync-protocol",
                headers=dev_maint,
                json={"template_id": template_id},
            )
            assert synced.status_code == 200, synced.text
            async with open_bypass_session() as db:
                target_row = await db.get(Environment, target_id)
                assert target_row is not None
                # 源端 app_secret 占位符沿用目标已有值；目标没有的敏感占位符必须剥离。
                assert target_row.body_template["app_secret"] == "DEV-LOCAL-SECRET"
                assert target_row.body_template["query"] == "{{query}}"
                assert target_row.body_template["key"] == "order_status"
                assert target_row.body_template["email"] == "ops@example.com"
                assert target_row.body_template["phone"] == "13800000000"
                assert "***" not in str(target_row.body_template)
                assert target_row.pre_hook["body"] == {
                    "email": "ops@example.com",
                    "phone": "13800000000",
                    "key": "order_status",
                    "sig": "biz-sig",
                }
    finally:
        async with open_bypass_session() as db:
            if env_ids:
                await db.execute(delete(Environment).where(Environment.id.in_(env_ids)))
            if user_id is not None:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id == user_id)
                )
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id == user_id)
                )
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()
