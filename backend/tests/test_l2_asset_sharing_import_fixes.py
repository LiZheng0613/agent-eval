"""L2 共享资产下线恢复、审批缓存失效、Excel 导入诊断与 Gate 5 回归测试。"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import delete, select

from agent_eval.core.asset_scope import resolve_default_prompt_by_type, resolve_l2_by_code
from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.core.security import create_access_token
from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.capability import Capability, DataSource
from agent_eval.models.enums import TemplateType
from agent_eval.models.model_config import ModelConfig
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.models.telemetry_provider import TelemetryProvider
from agent_eval.models.test_case import TestCase, TestCaseRevision
from agent_eval.models.user import SysUser
from agent_eval.models.workspace import Project
from agent_eval.services.case_flow import service as case_flow_service
from agent_eval.services.io.excel import export_cases_xlsx

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]

DEV_CODE = "ask-bill-dev"
QA_CODE = "ask-bill-qa"


async def _load_projects_and_users() -> tuple[Project, Project, dict[str, str]]:
    async with open_bypass_session() as db:
        projects = {
            row.code: row
            for row in (
                await db.execute(select(Project).where(Project.code.in_([DEV_CODE, QA_CODE])))
            ).scalars().all()
        }
        admin = (
            await db.execute(select(SysUser).where(SysUser.username == settings.admin_username))
        ).scalar_one()
        reviewer = (
            await db.execute(
                select(SysUser).where(
                    SysUser.username == "bill_director",
                    SysUser.status == "ACTIVE",
                )
            )
        ).scalar_one_or_none()
        admin_tok, _ = create_access_token(admin.id, admin.username, admin.token_version)
        tokens = {"admin": admin_tok}
        if reviewer is not None:
            rev_tok, _ = create_access_token(reviewer.id, reviewer.username, reviewer.token_version)
            tokens["reviewer"] = rev_tok
    return projects[DEV_CODE], projects[QA_CODE], tokens


def _make_import_bytes(
    *,
    case_code: str,
    judge_model_codes: list[str] | str | None = None,
    judge_template_code: str | None = None,
) -> bytes:
    row = {
        "code": case_code,
        "name": f"导入验证-{case_code}",
        "case_type": "SINGLE",
        "grading_mode": "LEGACY",
        "input_type": "CLEAR",
        "query": "本月账单总额是多少？",
        "expected_answer": "100.00",
        "judge_model_codes": judge_model_codes,
        "judge_template_code": judge_template_code,
    }
    return export_cases_xlsx([row])


async def test_model_share_import_diagnostics_and_deprecate_recovery() -> None:
    dev, qa, tokens = await _load_projects_and_users()
    sfx = uuid.uuid4().hex[:6].upper()
    code_shared = f"JDG-FIX-A-{sfx}"
    code_shared_b = f"JDG-FIX-B-{sfx}"
    code_dev_only = f"JDG-FIX-DEV-{sfx}"
    case_codes = [
        f"CASE-FIX-1-{sfx}",
        f"CASE-FIX-2-{sfx}",
        f"CASE-FIX-3-{sfx}",
        f"CASE-FIX-4-{sfx}",
        f"CASE-FIX-5-{sfx}",
    ]
    model_ids: list[int] = []

    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test/api/v1",
            ) as client,
        ):
            dev_h = {"Authorization": f"Bearer {tokens['admin']}", "X-Project-Id": str(dev.id)}
            qa_h = {"Authorization": f"Bearer {tokens['admin']}", "X-Project-Id": str(qa.id)}
            base_payload = {
                "name": f"修复测试裁判 {sfx}",
                "role": "JUDGE",
                "connection_type": "OPENAI_COMPATIBLE",
                "provider": "openai-compatible",
                "base_url": "https://api.example.com/v1",
                "model_name": "mock-judge",
                "api_key": "sk-dev-only",
                "is_active": True,
                "scope": "STAGE",
            }
            # 1) DEV 创建两个裁判模型：一个发布入域（待补密停用），一个仅留 DEV 私有
            r1 = await client.post("/models", json={**base_payload, "code": code_shared}, headers=dev_h)
            assert r1.status_code == 200, r1.text
            model_ids.append(r1.json()["id"])

            r2 = await client.post("/models", json={**base_payload, "code": code_shared_b}, headers=dev_h)
            assert r2.status_code == 200, r2.text
            model_ids.append(r2.json()["id"])

            r3 = await client.post("/models", json={**base_payload, "code": code_dev_only}, headers=dev_h)
            assert r3.status_code == 200, r3.text
            model_ids.append(r3.json()["id"])

            pub1 = await client.post(f"/models/{r1.json()['id']}/publish-to-domain", json={}, headers=dev_h)
            assert pub1.status_code == 200, pub1.text
            dom1 = pub1.json()
            model_ids.append(dom1["id"])
            assert dom1["is_active"] is False

            pub2 = await client.post(f"/models/{r2.json()['id']}/publish-to-domain", json={}, headers=dev_h)
            assert pub2.status_code == 200, pub2.text
            dom2 = pub2.json()
            model_ids.append(dom2["id"])

            # 2) QA 未补密停用前导入 → 提示“已共享但尚未补充密钥且处于停用状态”
            imp_disabled = await client.post(
                "/cases/import",
                params={"dry_run": "true"},
                files={
                    "file": (
                        "a.xlsx",
                        _make_import_bytes(case_code=case_codes[0], judge_model_codes=[code_shared]),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=qa_h,
            )
            assert imp_disabled.status_code == 200
            msg1 = imp_disabled.json()["errors"][0]["message"]
            assert "尚未补充密钥" in msg1, msg1

            # 3) QA 导入仅存在于 DEV 的私有模型 → 提示“仅存在于同业务域…阶段私有空间”
            imp_dev_only = await client.post(
                "/cases/import",
                params={"dry_run": "true"},
                files={
                    "file": (
                        "b.xlsx",
                        _make_import_bytes(case_code=case_codes[1], judge_model_codes=[code_dev_only]),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=qa_h,
            )
            assert imp_dev_only.status_code == 200
            msg2 = imp_dev_only.json()["errors"][0]["message"]
            assert "仅存在于同业务域" in msg2, msg2

            # 4) 在 QA 补密钥并启用两个共享模型
            for dom_obj in (dom1, dom2):
                put_res = await client.put(
                    f"/models/{dom_obj['id']}",
                    json={
                        "name": dom_obj["name"],
                        "role": "JUDGE",
                        "connection_type": "OPENAI_COMPATIBLE",
                        "provider": "openai-compatible",
                        "base_url": "https://api.example.com/v1",
                        "model_name": "mock-judge",
                        "api_key": "sk-qa-restored",
                        "is_active": True,
                        "scope": "DOMAIN",
                    },
                    headers=qa_h,
                )
                assert put_res.status_code == 200, put_res.text

            # 5) 大小写不匹配提示
            imp_case = await client.post(
                "/cases/import",
                params={"dry_run": "true"},
                files={
                    "file": (
                        "c.xlsx",
                        _make_import_bytes(case_code=case_codes[2], judge_model_codes=[code_shared.lower()]),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=qa_h,
            )
            assert "大小写不匹配" in imp_case.json()["errors"][0]["message"], imp_case.json()

            # 6) 顿号分隔多个裁判模型编码正常导入
            imp_multi = await client.post(
                "/cases/import",
                params={"dry_run": "false"},
                files={
                    "file": (
                        "m.xlsx",
                        _make_import_bytes(
                            case_code=case_codes[3],
                            judge_model_codes=f"{code_shared}、{code_shared_b}",
                        ),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=qa_h,
            )
            assert imp_multi.status_code == 200
            assert imp_multi.json()["created"] == 1 and imp_multi.json()["failed"] == 0, imp_multi.json()

            # 7) 下线停用（deprecate）→ 导入报已下线；PUT is_active=True 重新启用后自动清 deprecated_at 并恢复导入
            dep_res = await client.post(f"/models/{dom1['id']}/deprecate", headers=qa_h)
            assert dep_res.status_code == 200 and dep_res.json()["deprecated_at"] is not None

            imp_dep = await client.post(
                "/cases/import",
                params={"dry_run": "true"},
                files={
                    "file": (
                        "d.xlsx",
                        _make_import_bytes(case_code=case_codes[4], judge_model_codes=[code_shared]),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=qa_h,
            )
            assert "已下线停用" in imp_dep.json()["errors"][0]["message"], imp_dep.json()

            re_enable = await client.put(
                f"/models/{dom1['id']}",
                json={"is_active": True, "scope": "DOMAIN"},
                headers=qa_h,
            )
            assert re_enable.status_code == 200, re_enable.text
            assert re_enable.json()["deprecated_at"] is None
            assert re_enable.json()["is_active"] is True

            imp_ok = await client.post(
                "/cases/import",
                params={"dry_run": "true"},
                files={
                    "file": (
                        "ok.xlsx",
                        _make_import_bytes(case_code=case_codes[4], judge_model_codes=[code_shared]),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=qa_h,
            )
            assert imp_ok.json()["created"] == 1 and imp_ok.json()["failed"] == 0, imp_ok.json()
    finally:
        async with open_bypass_session() as db:
            case_ids = (
                await db.execute(select(TestCase.id).where(TestCase.code.in_(case_codes)))
            ).scalars().all()
            if case_ids:
                await db.execute(delete(TestCaseRevision).where(TestCaseRevision.case_id.in_(case_ids)))
                await db.execute(delete(TestCase).where(TestCase.id.in_(case_ids)))
            if model_ids:
                await db.execute(delete(ModelConfig).where(ModelConfig.id.in_(model_ids)))
            await db.commit()


async def test_prompt_scope_update_deprecate_recovery_and_approval_cache_invalidation() -> None:
    dev, qa, tokens = await _load_projects_and_users()
    sfx = uuid.uuid4().hex[:6].upper()
    tpl_code = f"TPL-FIX-{sfx}"
    case_code = f"CASE-TPL-{sfx}"
    tpl_ids: list[int] = []
    approval_ids: list[int] = []

    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test/api/v1",
            ) as client,
        ):
            dev_h = {"Authorization": f"Bearer {tokens['admin']}", "X-Project-Id": str(dev.id)}
            qa_h = {"Authorization": f"Bearer {tokens['admin']}", "X-Project-Id": str(qa.id)}

            # 1) 创建平台兜底模板并预热 QA L2 缓存
            async with open_bypass_session() as db:
                plat_tpl = PromptTemplate(
                    code=tpl_code,
                    name="平台兜底裁判模板",
                    template_type=TemplateType.LLM_JUDGE,
                    current_version=1,
                    is_active=True,
                    project_id=None,
                    domain_id=None,
                )
                db.add(plat_tpl)
                await db.flush()
                db.add(PromptTemplateVersion(template_id=plat_tpl.id, version=1, content="plat", variables=[]))
                await db.commit()
                tpl_ids.append(plat_tpl.id)

            with project_context(qa.id, "QA", domain_id=qa.domain_id):
                async with SessionLocal() as db:
                    cached_before = await resolve_l2_by_code(
                        db, PromptTemplate, PromptTemplate.code, tpl_code, project_id=qa.id, domain_id=qa.domain_id
                    )
                    assert cached_before is not None and cached_before.id == plat_tpl.id

            # 2) DEV 创建同 code 模板并走统一审批 ASSET_PUBLISH 发布至 DOMAIN
            c_dev = await client.post(
                "/prompts",
                json={
                    "code": tpl_code,
                    "name": "DEV 升级裁判模板",
                    "template_type": "LLM_JUDGE",
                    "content": "dev judge {{query}}",
                    "scope": "STAGE",
                },
                headers=dev_h,
            )
            assert c_dev.status_code == 200, c_dev.text
            dev_tpl_id = c_dev.json()["id"]
            tpl_ids.append(dev_tpl_id)

            sub = await client.post(
                "/approvals",
                json={"kind": "ASSET_PUBLISH", "resource_type": "prompt_template", "resource_id": dev_tpl_id},
                headers=dev_h,
            )
            assert sub.status_code == 200, sub.text
            appr_id = sub.json()["created"][0]["id"]
            approval_ids.append(appr_id)

            rev_tok = tokens.get("reviewer") or tokens["admin"]
            rev_h = {"Authorization": f"Bearer {rev_tok}", "X-Project-Id": str(qa.id)}
            app_res = await client.post(f"/approvals/{appr_id}/approve", json={"comment": "l2 cache check"}, headers=rev_h)
            assert app_res.status_code == 200, app_res.text
            dom_tpl_id = app_res.json()["result_resource_id"]
            assert dom_tpl_id is not None
            tpl_ids.append(int(dom_tpl_id))

            # 3) 审批通过后 QA 立即命中新发布的 DOMAIN 模板（不再被旧 PLATFORM 缓存遮蔽）
            with project_context(qa.id, "QA", domain_id=qa.domain_id):
                async with SessionLocal() as db:
                    resolved_after = await resolve_l2_by_code(
                        db, PromptTemplate, PromptTemplate.code, tpl_code, project_id=qa.id, domain_id=qa.domain_id
                    )
                    assert resolved_after is not None and resolved_after.id == int(dom_tpl_id)

            # 4) deprecate DOMAIN 模板：存在 active PLATFORM 兜底时回退平台，移除平台兜底后导入提示“已下线停用”
            dep = await client.post(f"/prompts/{dom_tpl_id}/deprecate", headers=qa_h)
            assert dep.status_code == 200 and dep.json()["deprecated_at"] is not None

            imp_fallback = await client.post(
                "/cases/import",
                params={"dry_run": "true"},
                files={
                    "file": (
                        "tpl_fb.xlsx",
                        _make_import_bytes(case_code=case_code, judge_template_code=tpl_code),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=qa_h,
            )
            assert imp_fallback.json()["created"] == 1 and imp_fallback.json()["failed"] == 0

            # 下线平台兜底后，同编码无可用版本 → 导入精确提示“已下线停用”
            dep_plat = await client.post(f"/prompts/{plat_tpl.id}/deprecate", headers=qa_h)
            assert dep_plat.status_code == 200

            imp_dep = await client.post(
                "/cases/import",
                params={"dry_run": "true"},
                files={
                    "file": (
                        "tpl.xlsx",
                        _make_import_bytes(case_code=case_code, judge_template_code=tpl_code),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=qa_h,
            )
            assert "已下线停用" in imp_dep.json()["errors"][0]["message"], imp_dep.json()

            # 历史展示等 active_only=False 场景仍可解析名称
            with project_context(qa.id, "QA", domain_id=qa.domain_id):
                async with SessionLocal() as db:
                    hist_tpl = await resolve_l2_by_code(
                        db, PromptTemplate, PromptTemplate.code, tpl_code, project_id=qa.id, domain_id=qa.domain_id, active_only=False
                    )
                    assert hist_tpl is not None and hist_tpl.id == int(dom_tpl_id)

            restored = await client.put(
                f"/prompts/{dom_tpl_id}",
                json={"is_active": True, "scope": "DOMAIN"},
                headers=qa_h,
            )
            assert restored.status_code == 200 and restored.json()["deprecated_at"] is None, restored.text
            imp_restored = await client.post(
                "/cases/import",
                params={"dry_run": "true"},
                files={
                    "file": (
                        "tpl_ok.xlsx",
                        _make_import_bytes(case_code=case_code, judge_template_code=tpl_code),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
                headers=qa_h,
            )
            assert imp_restored.json()["created"] == 1 and imp_restored.json()["failed"] == 0

            # 5) SCOPE_IMMUTABLE 阻止原地 PUT 改作用域；走 publish-to-domain 发布并验证 resolve_default_prompt_by_type 过滤 deprecated_at
            dev_move_code = f"TPL-MOVE-{sfx}"
            c_move = await client.post(
                "/prompts",
                json={
                    "code": dev_move_code,
                    "name": "迁移测试",
                    "template_type": "SELF_CHECK",
                    "content": "check self prompt content >= 10",
                    "scope": "STAGE",
                },
                headers=qa_h,
            )
            assert c_move.status_code == 200, c_move.text
            move_id = c_move.json()["id"]
            tpl_ids.append(move_id)
            bad_move = await client.put(f"/prompts/{move_id}", json={"scope": "DOMAIN"}, headers=qa_h)
            assert bad_move.status_code == 400
            pub_move = await client.post(f"/prompts/{move_id}/publish-to-domain", json={}, headers=qa_h)
            assert pub_move.status_code == 200 and pub_move.json()["scope_type"] == "DOMAIN", pub_move.text
            move_dom_id = int(pub_move.json()["id"])
            tpl_ids.append(move_dom_id)

            # 构造含 deprecated_at 但 is_active=True 的脏数据验证 resolve_default_prompt_by_type 过滤
            async with open_bypass_session() as db:
                row = await db.get(PromptTemplate, move_dom_id)
                row.deprecated_at = now()
                await db.commit()
            with project_context(qa.id, "QA", domain_id=qa.domain_id):
                async with SessionLocal() as db:
                    default_sc = await resolve_default_prompt_by_type(
                        db, TemplateType.SELF_CHECK, project_id=qa.id, domain_id=qa.domain_id
                    )
                    assert default_sc is None or default_sc.id != move_dom_id
    finally:
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids)))
            if tpl_ids:
                await db.execute(delete(PromptTemplateVersion).where(PromptTemplateVersion.template_id.in_(tpl_ids)))
                await db.execute(delete(PromptTemplate).where(PromptTemplate.id.in_(tpl_ids)))
            await db.commit()


async def test_telemetry_datasource_capability_reactivate_and_gate5_domain_model() -> None:
    dev, qa, tokens = await _load_projects_and_users()
    sfx = uuid.uuid4().hex[:6].upper()
    tp_id = ds_id = cap_id = dom_model_id = dev_case_id = None

    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test/api/v1",
            ) as client,
        ):
            qa_h = {"Authorization": f"Bearer {tokens['admin']}", "X-Project-Id": str(qa.id)}

            # 1) TelemetryProvider deprecate → include_deprecated 可见 → PUT is_active=True 恢复
            tp_res = await client.post(
                "/telemetry-providers",
                json={
                    "code": f"TP-FIX-{sfx}",
                    "name": "底座恢复测试",
                    "provider_type": "GENERIC_HTTP",
                    "base_url": "http://127.0.0.1:8001",
                    "is_active": True,
                    "scope": "DOMAIN",
                },
                headers=qa_h,
            )
            assert tp_res.status_code == 201, tp_res.text
            tp_id = tp_res.json()["id"]
            assert (await client.post(f"/telemetry-providers/{tp_id}/deprecate", headers=qa_h)).status_code == 200
            listed_default = (await client.get("/telemetry-providers", params={"keyword": f"TP-FIX-{sfx}"}, headers=qa_h)).json()["items"]
            assert all(item["id"] != tp_id for item in listed_default)
            listed_inc = (
                await client.get(
                    "/telemetry-providers",
                    params={"keyword": f"TP-FIX-{sfx}", "include_deprecated": "true"},
                    headers=qa_h,
                )
            ).json()["items"]
            assert any(item["id"] == tp_id and item["deprecated_at"] is not None for item in listed_inc)
            tp_put = await client.put(f"/telemetry-providers/{tp_id}", json={"is_active": True}, headers=qa_h)
            assert tp_put.status_code == 200 and tp_put.json()["deprecated_at"] is None

            # 2) DataSource & Capability deprecate → PUT is_active=True 恢复
            ds_res = await client.post(
                "/data-sources",
                json={"code": f"DS-FIX-{sfx}", "name": "数据源恢复", "kind": "HTTP_API", "endpoint_url": "http://127.0.0.1:8003", "scope": "DOMAIN"},
                headers=qa_h,
            )
            assert ds_res.status_code == 200, ds_res.text
            ds_id = ds_res.json()["id"]
            assert (await client.post(f"/data-sources/{ds_id}/deprecate", headers=qa_h)).status_code == 200
            ds_put = await client.put(f"/data-sources/{ds_id}", json={"is_active": True, "scope": "DOMAIN"}, headers=qa_h)
            assert ds_put.status_code == 200 and ds_put.json()["deprecated_at"] is None

            cap_res = await client.post(
                "/capabilities",
                json={"key": f"CAP-FIX-{sfx}", "name": "能力恢复", "kind": "API", "source_code": f"DS-FIX-{sfx}", "query_text": "SELECT 1", "scope": "DOMAIN"},
                headers=qa_h,
            )
            assert cap_res.status_code == 200, cap_res.text
            cap_id = cap_res.json()["id"]
            assert (await client.post(f"/capabilities/{cap_id}/deprecate", headers=qa_h)).status_code == 200
            cap_put = await client.put(f"/capabilities/{cap_id}", json={"is_active": True, "scope": "DOMAIN"}, headers=qa_h)
            assert cap_put.status_code == 200 and cap_put.json()["deprecated_at"] is None

            # 3) Gate 5 不再跳过未启用的 DOMAIN 裁判模型
            async with open_bypass_session() as db:
                dom_model = ModelConfig(
                    code=f"JDG-GATE5-{sfx}",
                    name="未补密域裁判",
                    role="JUDGE",
                    connection_type="OPENAI_COMPATIBLE",
                    provider="openai-compatible",
                    base_url="https://api.example.com/v1",
                    model_name="mock-judge",
                    api_key_encrypted=None,
                    is_active=False,
                    project_id=None,
                    domain_id=dev.domain_id,
                )
                db.add(dom_model)
                await db.flush()
                dom_model_id = dom_model.id
                dev_case = TestCase(
                    project_id=dev.id,
                    code=f"CASE-G5-{sfx}",
                    name="Gate5校验",
                    case_type="SINGLE",
                    status="ACTIVE",
                    priority="P1",
                    query="q",
                    expected_answer="a",
                    grading_mode="LEGACY",
                    input_type="CLEAR",
                    judge_model_ids=[dom_model.id],
                    current_version=1,
                    created_by="test",
                    updated_by="test",
                    lineage_key=uuid.uuid4().hex,
                    case_tier="DEV_WORKING",
                    origin_type="MANUAL",
                )
                db.add(dev_case)
                await db.flush()
                dev_case_id = dev_case.id
                await db.commit()

                gate = await case_flow_service._gate_cross_asset_dependencies(
                    db, dev_case, dev, qa
                )
                assert gate["passed"] is False, gate
                assert any("尚未补充密钥" in msg or "停用" in msg for msg in gate["issues"]), gate
    finally:
        async with open_bypass_session() as db:
            if dev_case_id:
                await db.execute(delete(TestCase).where(TestCase.id == dev_case_id))
            if dom_model_id:
                await db.execute(delete(ModelConfig).where(ModelConfig.id == dom_model_id))
            if cap_id:
                await db.execute(delete(Capability).where(Capability.id == cap_id))
            if ds_id:
                await db.execute(delete(DataSource).where(DataSource.id == ds_id))
            if tp_id:
                await db.execute(delete(TelemetryProvider).where(TelemetryProvider.id == tp_id))
            await db.commit()
