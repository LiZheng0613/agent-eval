"""REST API 集成测试（依赖本机 PostgreSQL / Redis 与内置 Mock 服务）。

若依赖不可用则自动跳过，保证在纯离线环境也能跑单元测试。
"""

from __future__ import annotations

import gzip
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from io import BytesIO

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import delete, text, update

from agent_eval.db.session import SessionLocal
from agent_eval.main import app
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase

pytestmark = pytest.mark.asyncio

MOCK_TARGET = "http://127.0.0.1:8002"


async def _db_ready() -> bool:
    try:
        async with SessionLocal() as db:
            await db.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def _mock_target_ready() -> bool:
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            response = await client.get(f"{MOCK_TARGET}/health")
        return response.status_code == 200
    except Exception:
        return False


@pytest.fixture(scope="module")
async def client() -> AsyncIterator[httpx.AsyncClient]:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用，跳过 API 集成测试")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1", timeout=120
        ) as http:
            response = await http.post(
                "/auth/login", json={"username": "admin", "password": "admin123"}
            )
            assert response.status_code == 200, response.text
            http.headers["Authorization"] = f"Bearer {response.json()['access_token']}"
            yield http


async def _wait_task(client: httpx.AsyncClient, task_id: int, timeout: float = 120) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        task = (await client.get(f"/tasks/{task_id}")).json()
        if task["status"] in {"COMPLETED", "ABORTED", "FAILED"}:
            return task
        await __import__("asyncio").sleep(0.8)
    raise TimeoutError(f"任务 {task_id} 未在 {timeout}s 内结束")


async def test_login_and_profile(client: httpx.AsyncClient) -> None:
    me = (await client.get("/auth/me")).json()
    assert me["username"] == "admin"
    unauthorized = await client.get("/auth/me", headers={"Authorization": "Bearer invalid"})
    assert unauthorized.status_code == 401


async def test_auth_requires_token() -> None:
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1"
    ) as http:
        response = await http.get("/cases")
    assert response.status_code == 401


async def test_environment_list_and_variables(client: httpx.AsyncClient) -> None:
    payload = (await client.get("/environments", params={"page_size": 200})).json()
    assert payload["total"] >= 2
    env = next(item for item in payload["items"] if item["code"] == "QA-MOCK")
    assert env["body_template"]["query"] == "{{query}}"

    variables = (await client.get(f"/environments/{env['id']}/variables")).json()
    secret = next(item for item in variables if item["is_secret"])
    assert "*" in secret["value_masked"]
    # 管理员拥有 environment:secret_read，编辑表单可拿到明文原值
    assert secret["value_plain"]

    # 演示用例默认绑定按真实 Agent 报文配置的非流式环境
    agent_env = next(item for item in payload["items"] if item["code"] == "QA-MOCK-JSON")
    assert agent_env["api_path"] == "/api/v1/agent/chat"
    assert agent_env["basic_auth"]["password_set"] is True
    assert agent_env["basic_auth"]["password"] == "s3cret"
    assert agent_env["pre_hook"]["enabled"] is True
    usage = (await client.get(f"/environments/{agent_env['id']}/usage")).json()
    assert usage["case_count"] >= 1
    assert usage["task_count"] >= 0


async def test_model_list_reveals_secret_for_admin(client: httpx.AsyncClient) -> None:
    payload = (await client.get("/models", params={"page_size": 200})).json()
    model = next(item for item in payload["items"] if item["api_key_masked"])
    # 管理员拥有 model:secret_read，编辑表单可拿到明文原值
    assert model["api_key"]
    assert "*" in model["api_key_masked"]


async def test_environment_health_check(client: httpx.AsyncClient) -> None:
    if not await _mock_target_ready():
        pytest.skip("Mock 被测系统未启动")
    payload = (await client.get("/environments")).json()
    env = next(item for item in payload["items"] if item["code"] == "QA-MOCK")
    result = (await client.post(f"/environments/{env['id']}/health-check")).json()
    assert result["ok"] is True
    assert result["status_code"] == 200


async def test_prompts_versions_and_usage(client: httpx.AsyncClient) -> None:
    payload = (await client.get("/prompts", params={"page_size": 200})).json()
    codes = {item["code"] for item in payload["items"]}
    assert {"SIM_DEFAULT_USER", "JUDGE_DEFAULT_ZERO_TOLERANCE"} <= codes

    simulator = next(item for item in payload["items"] if item["code"] == "SIM_DEFAULT_USER")
    detail = (await client.get(f"/prompts/{simulator['id']}")).json()
    assert detail["current_version"] >= 1
    assert detail["versions"][0]["variables"]

    usage = (await client.get(f"/prompts/{simulator['id']}/usage")).json()
    assert usage["ref_count"] >= 1
    assert usage["can_delete"] is False

    # 版本发布后，响应中的版本列表必须立即包含新版本（selectin 缓存回归）
    stamp = uuid.uuid4().hex[:8]
    created = await client.post(
        "/prompts",
        json={
            "code": f"PYTEST-TPL-{stamp}",
            "name": "pytest 临时模板",
            "template_type": "USER_SIMULATOR",
            "content": "请围绕 {{user_goal}} 提出第 {{current_turn}} 轮问题。",
            "changelog": "pytest 初始版本",
        },
    )
    assert created.status_code == 200, created.text
    probe = created.json()
    assert len(probe["versions"]) == 1

    published = await client.post(
        f"/prompts/{probe['id']}/versions",
        json={"content": "请围绕 {{user_goal}} 提出第 {{current_turn}} 轮问题，并输出 JSON。", "changelog": "pytest v2"},
    )
    assert published.status_code == 200, published.text
    body = published.json()
    assert body["current_version"] == 2
    assert [item["version"] for item in body["versions"]] == [2, 1]

    removed = await client.delete(f"/prompts/{probe['id']}")
    assert removed.status_code == 200


async def test_case_revision_flow(client: httpx.AsyncClient) -> None:
    stamp = uuid.uuid4().hex[:8]
    code = f"PYTEST-{stamp}"
    created = await client.post(
        "/cases",
        json={
            "code": code,
            "name": "pytest 用例",
            "case_type": "SINGLE",
            "priority": "P2",
            "query": "订单 A2024001 的含税金额是多少？",
            "expected_answer": "¥12,345.67，共 3 笔",
            "expected_rules": {
                "amounts": [{"label": "含税金额", "value": 12345.67}],
                "counts": [{"label": "笔数", "value": 3}],
            },
        },
    )
    assert created.status_code == 200, created.text
    case_id = created.json()["id"]
    try:
        updated = await client.put(
            f"/cases/{case_id}",
            json={"name": "pytest 用例(改名)", "max_turns": 6, "change_summary": "改名"},
        )
        assert updated.status_code == 200
        assert updated.json()["current_version"] == 2

        diff = (
            await client.get(
                f"/cases/{case_id}/revisions/diff",
                params={"from_version": 1, "to_version": 2},
            )
        ).json()
        assert any(change["path"] == "name" for change in diff["changes"])

        revisions = (await client.get(f"/cases/{case_id}/revisions")).json()
        assert revisions[0]["version"] == 2
        assert revisions[0]["change_type"] == "UPDATE"

        rollback = await client.post(f"/cases/{case_id}/rollback", json={"version": 1})
        assert rollback.status_code == 200
        body = rollback.json()
        assert body["current_version"] == 3
        assert body["name"] == "pytest 用例"
    finally:
        deleted = await client.delete(f"/cases/{case_id}")
        assert deleted.status_code == 200


async def test_draft_debug_uses_snapshot_override(client: httpx.AsyncClient) -> None:
    """草稿试跑：未保存内容进入执行快照，不生成版本、不动评审状态、不进趋势。"""
    if not await _mock_target_ready():
        pytest.skip("Mock 被测系统未启动")
    envs = (await client.get("/environments", params={"page_size": 200})).json()["items"]
    env = next(item for item in envs if item["code"] == "QA-MOCK")

    stamp = uuid.uuid4().hex[:8]
    created = await client.post(
        "/cases",
        json={
            "code": f"PYTEST-DRAFT-{stamp}",
            "name": "pytest 草稿试跑",
            "case_type": "SINGLE",
            "priority": "P2",
            "environment_id": env["id"],
            "query": "订单 A2024001 的含税金额是多少？",
            "expected_answer": "¥12,345.67，共 3 笔",
        },
    )
    assert created.status_code == 200, created.text
    case_id = created.json()["id"]
    before_version = created.json()["current_version"]
    try:
        result = await client.post(
            f"/cases/{case_id}/debug",
            json={
                "draft": True,
                "environment_id": env["id"],
                "case_snapshot_override": {
                    "query": "草稿覆盖后的提问：账单总额含税吗？",
                    "expected_answer": "含税",
                },
            },
        )
        assert result.status_code == 200, result.text
        detail = result.json()
        assert detail["source"] == "SANDBOX"
        assert detail["case_snapshot"]["query"] == "草稿覆盖后的提问：账单总额含税吗？"

        latest = (await client.get(f"/cases/{case_id}")).json()
        assert latest["current_version"] == before_version
        revisions = (await client.get(f"/cases/{case_id}/revisions")).json()
        assert len(revisions) == before_version
        trend = (await client.get(f"/cases/{case_id}/trend")).json()
        assert trend["points"] == [], "草稿试跑不应进入趋势统计"
    finally:
        await client.delete(f"/cases/{case_id}")


async def test_case_returns_template_names(client: httpx.AsyncClient) -> None:
    """用例响应需同时携带模板 code 与 name，界面展示名称而非编码。"""
    prompts = (await client.get("/prompts", params={"page_size": 200})).json()["items"]
    simulator = next(item for item in prompts if item["code"] == "SIM_DEFAULT_USER")
    judge = next(item for item in prompts if item["code"] == "JUDGE_DEFAULT_ZERO_TOLERANCE")

    stamp = uuid.uuid4().hex[:8]
    code = f"PYTEST-{stamp}"
    created = await client.post(
        "/cases",
        json={
            "code": code,
            "name": "pytest 模板名称回归",
            "case_type": "SINGLE",
            "priority": "P2",
            "query": "订单 A2024001 的含税金额是多少？",
            "expected_answer": "¥12,345.67，共 3 笔",
            "simulator_template_id": simulator["id"],
            "judge_template_id": judge["id"],
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    try:
        assert body["simulator_template_code"] == simulator["code"]
        assert body["simulator_template_name"] == simulator["name"]
        assert body["judge_template_code"] == judge["code"]
        assert body["judge_template_name"] == judge["name"]

        listed = (await client.get("/cases", params={"keyword": code})).json()
        assert listed["items"], "列表应能按编号检索到新建用例"
        item = listed["items"][0]
        assert item["simulator_template_name"] == simulator["name"]
        assert item["judge_template_name"] == judge["name"]
    finally:
        deleted = await client.delete(f"/cases/{body['id']}")
        assert deleted.status_code == 200


async def test_task_lifecycle_with_metrics(client: httpx.AsyncClient) -> None:
    if not await _mock_target_ready():
        pytest.skip("Mock 被测系统未启动")
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    task = await client.post(
        "/tasks",
        json={
            "name": f"pytest 任务 {uuid.uuid4().hex[:6]}",
            "case_ids": [target["id"]],
            "concurrency": 1,
            "qps_limit": 10,
            "retry_on_env_error": True,
            "max_env_retries": 2,
            "retry_backoff_seconds": 1.5,
        },
    )
    assert task.status_code == 200, task.text
    task_id = task.json()["id"]
    assert task.json()["retry_on_env_error"] is True
    assert task.json()["max_env_retries"] == 2
    assert task.json()["retry_on_error"] is True
    assert task.json()["max_error_retries"] == 2
    assert task.json()["retry_backoff_seconds"] == 1.5
    finished = await _wait_task(client, task_id)
    assert finished["status"] == "COMPLETED"

    metrics = (await client.get(f"/tasks/{task_id}/metrics")).json()
    assert metrics["finished_cases"] == 1
    assert metrics["total_tokens"] > 0
    assert metrics["progress"] == 100.0
    assert metrics["env_retry_count"] == 0
    assert metrics["retry_count"] == 0
    assert metrics["avg_score"] > 0

    executions = (await client.get(f"/tasks/{task_id}/executions")).json()
    assert len(executions["items"]) == 1
    assert executions["items"][0]["attempt_no"] == 1
    assert executions["items"][0]["error_kind"] is None
    latest = (
        await client.get(
            f"/tasks/{task_id}/executions", params={"latest_per_case": "true"}
        )
    ).json()
    assert latest["total"] == 1
    assert latest["items"][0]["attempt_count"] == 1

    by_keyword = (
        await client.get(
            f"/tasks/{task_id}/executions",
            params={"keyword": target["code"], "latest_per_case": "true"},
        )
    ).json()
    assert by_keyword["total"] == 1
    assert by_keyword["items"][0]["case_code"] == target["code"]
    missing_keyword = (
        await client.get(f"/tasks/{task_id}/executions", params={"keyword": "不存在的用例关键词"})
    ).json()
    assert missing_keyword["total"] == 0
    hit_status = latest["items"][0]["status"]
    by_status = (
        await client.get(
            f"/tasks/{task_id}/executions",
            params={"status": hit_status, "latest_per_case": "true"},
        )
    ).json()
    assert by_status["total"] == 1
    miss_status = "ABORTED" if hit_status != "ABORTED" else "PASS"
    no_status = (
        await client.get(
            f"/tasks/{task_id}/executions",
            params={"status": miss_status, "latest_per_case": "true"},
        )
    ).json()
    assert no_status["total"] == 0

    score = latest["items"][0]["total_score"]
    assert score is not None
    assert metrics["avg_score"] == round(score, 2)
    by_range = (
        await client.get(
            f"/tasks/{task_id}/executions",
            params={"min_score": score, "max_score": score, "latest_per_case": "true"},
        )
    ).json()
    assert by_range["total"] == 1
    impossible = (
        {"min_score": score + 1} if score < 100 else {"max_score": max(score - 1, 0)}
    )
    outside = (
        await client.get(
            f"/tasks/{task_id}/executions",
            params={**impossible, "latest_per_case": "true"},
        )
    ).json()
    assert outside["total"] == 0
    sorted_desc = (
        await client.get(
            f"/tasks/{task_id}/executions",
            params={"sort": "score_desc", "latest_per_case": "true"},
        )
    ).json()
    assert sorted_desc["total"] == latest["total"]
    invalid_range = await client.get(
        f"/tasks/{task_id}/executions", params={"min_score": 90, "max_score": 60}
    )
    assert invalid_range.status_code == 422

    exported = await client.get(
        f"/tasks/{task_id}/export", params={"latest_per_case": "true"}
    )
    assert exported.status_code == 200, exported.text
    assert exported.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    workbook = load_workbook(BytesIO(exported.content))
    assert workbook.sheetnames == ["执行概览", "问题清单", "用例结果", "口径说明"]
    export_sheet = workbook["用例结果"]
    export_headers = [cell.value for cell in export_sheet[1]]
    assert "用例编号" in export_headers
    assert "最终答案" in export_headers
    assert export_sheet.max_row == len(latest["items"]) + 1
    assert (
        export_sheet.cell(
            row=2, column=export_headers.index("用例编号") + 1
        ).value
        == target["code"]
    )
    # 原始明细默认不出现，include_raw=true 才附加。
    assert "原始明细" not in workbook.sheetnames
    exported_raw = await client.get(
        f"/tasks/{task_id}/export",
        params={"latest_per_case": "true", "include_raw": "true"},
    )
    assert exported_raw.status_code == 200, exported_raw.text
    raw_workbook = load_workbook(BytesIO(exported_raw.content))
    assert "原始明细" in raw_workbook.sheetnames
    assert "完整轮次轨迹(JSON)" in [
        cell.value for cell in raw_workbook["原始明细"][1]
    ]
    exported_all = await client.get(
        f"/tasks/{task_id}/export", params={"latest_per_case": "false"}
    )
    assert exported_all.status_code == 200, exported_all.text
    all_sheet = load_workbook(BytesIO(exported_all.content))["用例结果"]
    assert all_sheet.max_row == executions["total"] + 1

    # JSONL 为流式响应：meta 行 + 逐行执行结果。
    exported_jsonl = await client.get(
        f"/tasks/{task_id}/export",
        params={"latest_per_case": "true", "format": "jsonl"},
    )
    assert exported_jsonl.status_code == 200, exported_jsonl.text
    jsonl_records = [
        json.loads(line)
        for line in exported_jsonl.content.decode("utf-8").splitlines()
    ]
    assert jsonl_records[0]["kind"] == "meta"
    assert jsonl_records[0]["task_id"] == task_id
    assert jsonl_records[0]["row_count"] == len(latest["items"])
    assert [item["kind"] for item in jsonl_records[1:]] == ["row"] * len(
        latest["items"]
    )

    # Phase 2：gzip 流式压缩 + include 裁剪 + verdict 过滤。
    gzip_export = await client.get(
        f"/tasks/{task_id}/export",
        params={
            "latest_per_case": "true",
            "format": "jsonl",
            "compress": "gzip",
            "include": "summary,turns",
        },
    )
    assert gzip_export.status_code == 200, gzip_export.text
    assert gzip_export.headers["content-type"] == "application/gzip"
    assert ".jsonl.gz" in gzip_export.headers["content-disposition"]
    gzip_records = [
        json.loads(line)
        for line in gzip.decompress(gzip_export.content).decode("utf-8").splitlines()
    ]
    assert gzip_records[0]["kind"] == "meta"
    first_turn = (gzip_records[1].get("turns") or [{}])[0]
    assert "request_payload" not in first_turn
    assert "case_snapshot" not in gzip_records[1]
    assert "tool_calls" not in first_turn  # tools 模块未包含

    raw_export = await client.get(
        f"/tasks/{task_id}/export",
        params={
            "latest_per_case": "true",
            "format": "jsonl",
            "include": "summary,raw",
        },
    )
    assert raw_export.status_code == 200, raw_export.text
    raw_records = [
        json.loads(line)
        for line in raw_export.content.decode("utf-8").splitlines()
    ]
    assert "case_snapshot" in raw_records[1]
    assert "request_payload" in (raw_records[1].get("turns") or [{}])[0]

    target_status = latest["items"][0]["status"]
    verdict_export = await client.get(
        f"/tasks/{task_id}/export",
        params={
            "latest_per_case": "true",
            "format": "jsonl",
            "verdict": target_status,
            "include": "summary",
        },
    )
    assert verdict_export.status_code == 200, verdict_export.text
    verdict_rows = [
        json.loads(line)
        for line in verdict_export.content.decode("utf-8").splitlines()
        if line.strip()
    ][1:]
    assert verdict_rows
    assert all(row["status_code"] == target_status for row in verdict_rows)

    invalid_include = await client.get(
        f"/tasks/{task_id}/export",
        params={"format": "jsonl", "include": "unknown-module"},
    )
    assert invalid_include.status_code == 422
    invalid_compress = await client.get(
        f"/tasks/{task_id}/export",
        params={"format": "xlsx", "compress": "gzip"},
    )
    assert invalid_compress.status_code == 422

    detail = (await client.get(f"/executions/{executions['items'][0]['id']}")).json()
    assert detail["turns"] and detail["case_snapshot"]
    assert detail["case_version"] == target["current_version"]

    raw = (await client.get(f"/executions/{detail['id']}/raw")).json()
    assert raw["turns"][0]["request"]["url"]

    history = (await client.get(f"/cases/{target['id']}/executions")).json()
    assert history["total"] >= 1
    trend = (await client.get(f"/cases/{target['id']}/trend")).json()
    assert len(trend["points"]) >= 1


async def test_task_execution_latency_sort(client: httpx.AsyncClient) -> None:
    """任务执行明细支持按时延排序，空时延无论升降序都排在最后。"""
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest 时延排序 {uuid.uuid4().hex[:6]}",
            "case_ids": [target["id"]],
            "concurrency": 1,
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    try:
        async with SessionLocal() as db:
            for latency in (1200.0, 300.0, 900.0, None):
                db.add(
                    ExecutionRecord(
                        trace_uid=str(uuid.uuid4()),
                        task_id=task_id,
                        case_id=target["id"],
                        case_version=1,
                        case_snapshot={},
                        status="PASS",
                        pass_flag=True,
                        total_score=80.0,
                        turns_used=1,
                        latency_ms=latency,
                        started_at=datetime.now(),
                    )
                )
            await db.commit()

        unordered = (await client.get(f"/tasks/{task_id}/executions")).json()
        assert unordered["total"] == 4
        desc = (
            await client.get(
                f"/tasks/{task_id}/executions", params={"sort": "latency_desc"}
            )
        ).json()
        assert [item["latency_ms"] for item in desc["items"]] == [1200.0, 900.0, 300.0, None]
        asc = (
            await client.get(
                f"/tasks/{task_id}/executions", params={"sort": "latency_asc"}
            )
        ).json()
        assert [item["latency_ms"] for item in asc["items"]] == [300.0, 900.0, 1200.0, None]
        invalid = await client.get(
            f"/tasks/{task_id}/executions", params={"sort": "latency_bad"}
        )
        assert invalid.status_code == 422
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id))
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()


async def test_task_executions_active_first_order(client: httpx.AsyncClient) -> None:
    """进行中任务的执行明细「执行中优先」，筛选先于排序生效，任务结束后回到 id 倒序。

    背景：执行记录在入队时按用例顺序预创建为 QUEUED，Worker 领取后只把同一条记录
    改成 RUNNING，所以执行中的记录 id 往往更小。默认排序若只看 id 倒序，重新进入
    详情页时第一页全是排队行，执行中的那条会被挤到后面的页。
    """
    cases = (await client.get("/cases", params={"keyword": "DEMO", "page_size": 200})).json()
    case_ids = [item["id"] for item in cases["items"][:6]]
    assert len(case_ids) == 6
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest 执行中优先 {uuid.uuid4().hex[:6]}",
            "case_ids": case_ids,
            "concurrency": 1,
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    try:
        # 复用用例：顺序即 id 升序，statuses 与之一一对应。
        statuses = ["PASS", "FAIL", "QUEUED", "PASS", "QUEUED", "FAIL"]
        async with SessionLocal() as db:
            records = [
                ExecutionRecord(
                    trace_uid=str(uuid.uuid4()),
                    task_id=task_id,
                    case_id=case_id,
                    case_version=1,
                    case_snapshot={},
                    status=status,
                    pass_flag=True if status == "PASS" else False if status == "FAIL" else None,
                    turns_used=1,
                    started_at=datetime.now(),
                )
                for case_id, status in zip(case_ids, statuses, strict=True)
            ]
            db.add_all(records)
            await db.flush()
            # 最小 id（最先入队）的那条改为执行中：模拟 Worker 领取队首用例。
            ordered_ids = sorted(record.id for record in records)
            running_id = ordered_ids[0]
            await db.execute(
                update(ExecutionRecord)
                .where(ExecutionRecord.id == running_id)
                .values(status="RUNNING", pass_flag=None)
            )
            await db.commit()

        first, second, third, fourth, fifth, sixth = ordered_ids
        # 任务进行中：RUNNING → QUEUED → 终态，组内 id 倒序。
        in_progress = (await client.get(f"/tasks/{task_id}/executions")).json()
        assert [item["id"] for item in in_progress["items"]] == [
            running_id,
            fifth,
            third,
            sixth,
            fourth,
            second,
        ]
        # 分页也按同一口径：执行中的行必须落在第一页。
        first_page = (
            await client.get(f"/tasks/{task_id}/executions", params={"page_size": 2})
        ).json()
        assert [item["id"] for item in first_page["items"]] == [running_id, fifth]
        assert first_page["total"] == 6

        # 用户筛选即目标态：结果只含 FAIL，顺序退回 id 倒序。
        failed = (
            await client.get(f"/tasks/{task_id}/executions", params={"status": "FAIL"})
        ).json()
        assert [item["status"] for item in failed["items"]] == ["FAIL", "FAIL"]
        assert [item["id"] for item in failed["items"]] == [sixth, second]
        # 只筛执行中：RUNNING 之外的行一条都不出现。
        running_only = (
            await client.get(f"/tasks/{task_id}/executions", params={"status": "RUNNING"})
        ).json()
        assert [item["id"] for item in running_only["items"]] == [running_id]

        # 手动排序优先于「执行中优先」：全空时延仍按 id 倒序。
        manual = (
            await client.get(f"/tasks/{task_id}/executions", params={"sort": "latency_asc"})
        ).json()
        assert [item["id"] for item in manual["items"]] == [
            sixth,
            fifth,
            fourth,
            third,
            second,
            first,
        ]

        # 任务结束后不再做状态分组，恢复纯 id 倒序（与历史展示一致）。
        async with SessionLocal() as db:
            await db.execute(
                update(BatchTask).where(BatchTask.id == task_id).values(status="COMPLETED")
            )
            await db.commit()
        finished = (await client.get(f"/tasks/{task_id}/executions")).json()
        assert [item["id"] for item in finished["items"]] == [
            sixth,
            fifth,
            fourth,
            third,
            second,
            first,
        ]
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id))
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()


async def test_execution_annotation_roundtrip(client: httpx.AsyncClient) -> None:
    """执行详情人工标记可保存、在任务执行列表可见，并可整体清除。"""
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest 人工标记 {uuid.uuid4().hex[:6]}",
            "case_ids": [target["id"]],
            "concurrency": 1,
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    execution_id: int
    async with SessionLocal() as db:
        record = ExecutionRecord(
            trace_uid=str(uuid.uuid4()),
            task_id=task_id,
            case_id=target["id"],
            case_version=target["current_version"],
            case_snapshot={},
            status="FAIL",
            pass_flag=False,
            turns_used=1,
            started_at=datetime.now(),
        )
        db.add(record)
        await db.commit()
        execution_id = record.id
    try:
        response = await client.patch(
            f"/executions/{execution_id}/annotation",
            json={
                "manual_issue_type": "SYSTEM",
                "manual_root_cause": "取数工具缺表",
                "manual_note": "已提单 DEF-001",
            },
        )
        assert response.status_code == 200, response.text
        detail = response.json()
        assert detail["manual_issue_type"] == "SYSTEM"
        assert detail["manual_root_cause"] == "取数工具缺表"
        assert detail["manual_note"] == "已提单 DEF-001"
        assert detail["marked_by"] == "admin"
        assert detail["marked_at"]

        listed = (await client.get(f"/tasks/{task_id}/executions")).json()
        item = next(row for row in listed["items"] if row["id"] == execution_id)
        assert item["manual_issue_type"] == "SYSTEM"
        assert item["manual_root_cause"] == "取数工具缺表"

        cleared = await client.patch(
            f"/executions/{execution_id}/annotation",
            json={
                "manual_issue_type": None,
                "manual_root_cause": None,
                "manual_note": None,
            },
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["manual_issue_type"] is None
        assert cleared.json()["marked_by"] is None
    finally:
        async with SessionLocal() as db:
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
            )
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()


async def test_owner_analysis_progress_and_filter(client: httpx.AsyncClient) -> None:
    """用例责任人可筛选，批量任务与项目大盘可按责任人看到分析完成度。"""
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    original_owner = target.get("owner")
    owner = f"pytest-owner-{uuid.uuid4().hex[:6]}"
    task_id: int | None = None
    try:
        updated = await client.put(f"/cases/{target['id']}", json={"owner": owner})
        assert updated.status_code == 200, updated.text
        assert updated.json()["owner"] == owner

        filtered = (
            await client.get("/cases", params={"owner": owner, "page_size": 20})
        ).json()
        assert any(item["id"] == target["id"] for item in filtered["items"])

        created = await client.post(
            "/tasks",
            json={
                "name": f"pytest 分析进度 {uuid.uuid4().hex[:6]}",
                "case_ids": [target["id"]],
                "concurrency": 1,
                "auto_start": False,
            },
        )
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]
        async with SessionLocal() as db:
            record = ExecutionRecord(
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=target["id"],
                case_version=target["current_version"],
                case_snapshot={},
                status="FAIL",
                pass_flag=False,
                turns_used=1,
                started_at=datetime.now(),
            )
            db.add(record)
            await db.commit()
            execution_id = record.id

        pending = (await client.get(f"/tasks/{task_id}/analysis-progress")).json()
        assert pending["total"] == 1
        assert pending["analyzed"] == 0
        assert pending["pending"] == 1
        bucket = next(item for item in pending["owners"] if item["owner"] == owner)
        assert bucket["analyzed"] == 0 and bucket["pending"] == 1

        # 失败用例改为通过后，应自动移出失败分析分母。
        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            record.status = "PASS"
            record.pass_flag = True
            await db.commit()
        passed = (await client.get(f"/tasks/{task_id}/analysis-progress")).json()
        assert passed["total"] == 0
        assert passed["analyzed"] == 0
        assert passed["issues"] == []

        async with SessionLocal() as db:
            record = await db.get(ExecutionRecord, execution_id)
            record.status = "FAIL"
            record.pass_flag = False
            await db.commit()

        marked = await client.patch(
            f"/executions/{execution_id}/annotation",
            json={"manual_note": "pytest 已分析"},
        )
        assert marked.status_code == 200, marked.text

        done = (await client.get(f"/tasks/{task_id}/analysis-progress")).json()
        assert done["total"] == 1
        assert done["analyzed"] == 1
        assert done["pending"] == 0
        assert done["analyzed_rate"] == 100.0
        done_bucket = next(item for item in done["owners"] if item["owner"] == owner)
        assert done_bucket["analyzed"] == 1
        assert done["issues"] == [
            {"issue_type": "UNCLASSIFIED", "count": 1, "rate": 100.0}
        ]

        # 用独立时间窗避开其他测试可能写入的统计缓存。
        overview = (
            await client.get("/stats/owner-analysis", params={"days": 29})
        ).json()
        assert overview["days"] == 29
        assert any(item["owner"] == owner for item in overview["owners"])

        listed = (await client.get(f"/tasks/{task_id}/executions")).json()
        item = next(row for row in listed["items"] if row["id"] == execution_id)
        assert item["owner"] == owner

        history = (
            await client.get(f"/cases/{target['id']}/executions", params={"page_size": 50})
        ).json()
        history_item = next(row for row in history["items"] if row["id"] == execution_id)
        assert history_item["owner"] == owner
    finally:
        if task_id is not None:
            async with SessionLocal() as db:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
                await db.commit()
        restored = await client.put(
            f"/cases/{target['id']}", json={"owner": original_owner}
        )
        assert restored.status_code == 200, restored.text


async def test_execution_pass_rate_window(client: httpx.AsyncClient) -> None:
    """大盘最近执行通过率以时间窗内（默认 24 小时）的已判定执行为基准。"""
    payload = (await client.get("/executions/pass-rate")).json()
    assert payload["window_hours"] == 24
    assert payload["total"] >= 1
    assert 0 <= payload["passed"] <= payload["measured"] <= payload["total"]
    if payload["measured"]:
        assert payload["pass_rate"] is not None
        assert 0 <= payload["pass_rate"] <= 100
    else:
        assert payload["pass_rate"] is None

    custom = (
        await client.get("/executions/pass-rate", params={"hours": 48})
    ).json()
    assert custom["window_hours"] == 48
    assert custom["total"] >= payload["total"]

    invalid = await client.get("/executions/pass-rate", params={"hours": 0})
    assert invalid.status_code == 422


async def test_execution_summary_aggregates(client: httpx.AsyncClient) -> None:
    """大盘聚合接口的各口径需自洽，并与通过率接口保持同一时间窗口径。"""
    summary = (await client.get("/executions/summary")).json()
    window = summary["window"]
    assert window["hours"] == 24
    # 通过率只统计已判定（pass_flag 非空）的执行，失败数包含在已判定内。
    assert window["total"] >= window["measured"] >= 0
    assert window["measured"] == window["passed"] + window["failed"]
    if window["measured"]:
        assert window["pass_rate"] == round(window["passed"] / window["measured"] * 100, 2)
    else:
        assert window["pass_rate"] is None

    # 同一窗口下与 /executions/pass-rate 的通过率口径一致。
    pass_rate = (await client.get("/executions/pass-rate")).json()
    assert pass_rate["total"] == window["total"]
    assert pass_rate["measured"] == window["measured"]
    assert pass_rate["pass_rate"] == window["pass_rate"]

    # 每日序列补齐空日，按日期升序，最后一天是今天。
    assert len(summary["daily"]) == 7
    dates = [item["date"] for item in summary["daily"]]
    assert dates == sorted(dates)
    assert dates[-1] == datetime.now().date().isoformat()
    for item in summary["daily"]:
        assert 0 <= item["passed"] <= item["measured"] <= item["total"]

    longer = (await client.get("/executions/summary", params={"days": 14})).json()
    assert len(longer["daily"]) == 14
    assert longer["daily"][-1]["date"] == dates[-1]

    # 来源分布应完整覆盖窗口内样本，不做二次截断。
    assert sum(item["total"] for item in summary["by_source"]) == window["total"]
    assert sum(item["measured"] for item in summary["by_source"]) == window["measured"]
    for item in summary["by_source"]:
        assert item["source"] != "SANDBOX"
        if item["measured"]:
            assert item["pass_rate"] == round(item["passed"] / item["measured"] * 100, 2)
        else:
            assert item["pass_rate"] is None
        assert item["measured"] <= item["total"]

    # 失败原因应恰好覆盖窗口内的失败执行。
    assert sum(item["count"] for item in summary["failure_reasons"]) == window["failed"]
    counts = [item["count"] for item in summary["failure_reasons"]]
    assert counts == sorted(counts, reverse=True)

    top = summary["top_failed_cases"]
    assert len(top) <= 5
    assert [item["failures"] for item in top] == sorted(
        (item["failures"] for item in top), reverse=True
    )
    if window["failed"]:
        assert top, "存在失败执行时应至少给出一个高发失败用例"

    # Token 与时延在无样本时应为 0 / None，而不是缺字段。
    assert summary["tokens"]["simulator"] >= 0
    assert summary["tokens"]["judge"] >= 0
    latency = summary["latency"]
    assert latency["avg_ms"] is None or latency["avg_ms"] >= 0
    assert latency["p95_ms"] is None or latency["p95_ms"] >= 0

    # 列表新增的 pass_flag / hours 过滤与聚合口径对齐（列表不排除 SANDBOX，故为上限）。
    failed = (
        await client.get(
            "/executions", params={"pass_flag": "false", "hours": 24, "page_size": 50}
        )
    ).json()
    assert window["failed"] <= failed["total"]
    assert all(item["pass_flag"] is False for item in failed["items"])
    unfiltered = (await client.get("/executions", params={"page_size": 1})).json()
    assert failed["total"] <= unfiltered["total"]

    assert (
        await client.get("/executions/summary", params={"hours": 0})
    ).status_code == 422
    assert (
        await client.get("/executions/summary", params={"days": 31})
    ).status_code == 422


async def test_execution_environment_summary_aggregates(client: httpx.AsyncClient) -> None:
    """环境对比接口：分母闭合、每日序列补齐、稳定性指标不越界。"""
    summary = (await client.get("/executions/environment-summary", params={"days": 7})).json()
    assert summary["days"] == 7
    environments = summary["environments"]
    assert isinstance(environments, list)
    assert len({item["code"] for item in environments}) == len(environments)

    today = datetime.now().date().isoformat()
    for item in environments:
        # 尝试级口径必须自洽：已判定 = 通过 + 失败，且不超过执行总量。
        assert item["total"] >= item["measured"] == item["passed"] + item["failed"] >= 0
        if item["measured"]:
            assert item["pass_rate"] == round(
                item["passed"] / item["measured"] * 100, 2
            )
        else:
            assert item["pass_rate"] is None

        # 每日序列必须补齐窗口内每一天，且每日汇总回加到环境总计。
        assert len(item["daily"]) == 7
        dates = [point["date"] for point in item["daily"]]
        assert dates == sorted(dates)
        assert dates[-1] == today
        assert sum(point["total"] for point in item["daily"]) == item["total"]
        assert sum(point["measured"] for point in item["daily"]) == item["measured"]
        assert sum(point["passed"] for point in item["daily"]) == item["passed"]
        for point in item["daily"]:
            assert 0 <= point["passed"] <= point["measured"] <= point["total"]
            if point["measured"]:
                assert point["pass_rate"] == round(
                    point["passed"] / point["measured"] * 100, 2
                )

        # 用例覆盖与抖动是去重口径，不能超过已判定样本。
        assert 0 <= item["case_passed"] <= item["case_total"] <= item["measured"]
        assert 0 <= item["flaky_cases"] <= item["case_total"]
        if item["case_total"]:
            assert item["case_pass_rate"] == round(
                item["case_passed"] / item["case_total"] * 100, 2
            )
            assert item["flaky_rate"] == round(
                item["flaky_cases"] / item["case_total"] * 100, 2
            )
        else:
            assert item["case_pass_rate"] is None
            assert item["flaky_rate"] is None

        # 异常、失败原因都必须落在执行总量 / 判负总量内。
        assert 0 <= item["error_total"] <= item["total"]
        if item["total"]:
            assert item["error_rate"] == round(
                item["error_total"] / item["total"] * 100, 2
            )
        assert sum(reason["count"] for reason in item["failure_reasons"]) == item["failed"]
        counts = [reason["count"] for reason in item["failure_reasons"]]
        assert counts == sorted(counts, reverse=True)
        assert item["volatility"] is None or item["volatility"] >= 0
        assert item["avg_turns"] is None or item["avg_turns"] >= 0
        assert item["p95_ms"] is None or item["p95_ms"] >= 0
        assert item["avg_score"] is None or 0 <= item["avg_score"] <= 100

    longer = (
        await client.get("/executions/environment-summary", params={"days": 30})
    ).json()
    for item in longer["environments"]:
        assert len(item["daily"]) == 30
        assert item["daily"][-1]["date"] == today

    assert (
        await client.get("/executions/environment-summary", params={"days": 0})
    ).status_code == 422
    assert (
        await client.get("/executions/environment-summary", params={"days": 91})
    ).status_code == 422


async def test_export_download_ticket(client: httpx.AsyncClient) -> None:
    """浏览器原生下载用短时 ticket 鉴权，且只允许导出路径。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    issued = await client.post("/auth/download-ticket")
    assert issued.status_code == 200, issued.text
    ticket = issued.json()["ticket"]
    assert issued.json()["expires_in"] == 60

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test/api/v1", timeout=30
    ) as anon:
        # 导出路径通过 ticket 鉴权；任务不存在返回 404 说明已越过鉴权。
        exported = await anon.get(
            "/tasks/999999/export", params={"ticket": ticket}
        )
        assert exported.status_code == 404
        # 非导出路径不接受 ticket。
        rejected = await anon.get("/auth/me", params={"ticket": ticket})
        assert rejected.status_code == 401


async def test_task_result_export_missing_task(client: httpx.AsyncClient) -> None:
    response = await client.get("/tasks/999999/export")
    assert response.status_code == 404


async def test_task_create_with_all_active_scope(client: httpx.AsyncClient) -> None:
    """ALL_ACTIVE 由后端跨分页解析全部启用用例，避免前端只看当前页漏选。"""
    active_items: list[dict[str, object]] = []
    page = 1
    while page <= 100:
        cases = (
            await client.get(
                "/cases",
                params={"status": "ACTIVE", "page": page, "page_size": 200},
            )
        ).json()
        page_items = cases["items"]
        active_items.extend(page_items)
        if not page_items or len(active_items) >= int(cases["total"]):
            break
        page += 1
    expected = sorted(item["id"] for item in active_items)
    assert expected, "演示数据应包含启用用例"

    response = await client.post(
        "/tasks",
        json={
            "name": f"pytest 全量范围 {uuid.uuid4().hex[:6]}",
            "case_scope": "ALL_ACTIVE",
            "auto_start": False,
            "concurrency": 2,
            "qps_limit": 5,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "PENDING"
    assert body["total_cases"] == len(expected)
    assert sorted(body["case_ids"]) == expected


async def test_task_list_keyword_and_schedule_filters(client: httpx.AsyncClient) -> None:
    """任务管理页依赖关键词、状态与执行方式组合筛选。"""
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    keyword = f"搜索验证 {uuid.uuid4().hex[:6]}"
    moment = (datetime.now() + timedelta(hours=2)).replace(microsecond=0)
    created = await client.post(
        "/tasks",
        json={
            "name": keyword,
            "case_ids": [target["id"]],
            "schedule_type": "SCHEDULED",
            "scheduled_at": moment.isoformat(),
            "auto_start": False,
            "concurrency": 1,
            "qps_limit": 2,
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    assert created.json()["status"] == "SCHEDULED"
    assert created.json()["next_run_at"] is not None
    try:
        page = (await client.get("/tasks", params={"keyword": keyword})).json()
        assert page["total"] == 1
        assert page["items"][0]["id"] == task_id

        filtered = (
            await client.get(
                "/tasks",
                params={
                    "keyword": keyword,
                    "status": "SCHEDULED",
                    "schedule_type": "SCHEDULED",
                },
            )
        ).json()
        assert filtered["total"] == 1

        mismatch = (
            await client.get("/tasks", params={"keyword": keyword, "schedule_type": "WEEKLY"})
        ).json()
        assert mismatch["total"] == 0

        code_hit = (await client.get("/tasks", params={"keyword": created.json()["code"]})).json()
        assert code_hit["total"] == 1
        assert code_hit["items"][0]["id"] == task_id
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()


async def test_task_create_requires_case_selection(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/tasks",
        json={
            "name": "pytest 空用例任务",
            "case_scope": "SELECTED",
            "case_ids": [],
            "auto_start": False,
        },
    )
    assert response.status_code == 422
    assert "至少选择一条用例" in response.json()["message"]


async def test_task_repeat_rounds_create_and_validation(client: httpx.AsyncClient) -> None:
    """连续多轮：所有执行方式都支持设置轮次。"""
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    moment = (datetime.now() + timedelta(hours=2)).replace(microsecond=0)
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest 连续三轮 {uuid.uuid4().hex[:6]}",
            "case_ids": [target["id"]],
            "schedule_type": "SCHEDULED",
            "scheduled_at": moment.isoformat(),
            "repeat_rounds": 3,
            "auto_start": False,
            "concurrency": 1,
            "qps_limit": 2,
        },
    )
    assert created.status_code == 200, created.text
    body = created.json()
    task_id = body["id"]
    immediate_id: int | None = None
    try:
        assert body["repeat_rounds"] == 3
        assert body["round_index"] == 1
        assert body["schedule_type"] == "SCHEDULED"

        # 立即执行同样支持连续轮次
        immediate = await client.post(
            "/tasks",
            json={
                "name": f"pytest 立即多轮 {uuid.uuid4().hex[:6]}",
                "case_ids": [target["id"]],
                "schedule_type": "IMMEDIATE",
                "repeat_rounds": 2,
                "auto_start": False,
            },
        )
        assert immediate.status_code == 200, immediate.text
        immediate_id = immediate.json()["id"]
        assert immediate.json()["repeat_rounds"] == 2
        # 首轮任务名与其他轮次一致，带上「第 1/N 轮」标识
        assert immediate.json()["name"].endswith("· 第 1/2 轮")

        # 每天定时同样支持连续轮次
        daily = await client.post(
            "/tasks",
            json={
                "name": f"pytest 每日多轮 {uuid.uuid4().hex[:6]}",
                "case_ids": [target["id"]],
                "schedule_type": "DAILY",
                "schedule_time": "09:00",
                "repeat_rounds": 4,
                "auto_start": False,
            },
        )
        assert daily.status_code == 200, daily.text
        daily_id = daily.json()["id"]
        try:
            assert daily.json()["repeat_rounds"] == 4
        finally:
            async with SessionLocal() as db:
                await db.execute(delete(BatchTask).where(BatchTask.id == daily_id))
                await db.commit()

        detail = (await client.get(f"/tasks/{task_id}")).json()
        assert detail["repeat_rounds"] == 3
        assert detail["round_index"] == 1
    finally:
        async with SessionLocal() as db:
            ids = [task_id] + ([immediate_id] if immediate_id else [])
            await db.execute(delete(BatchTask).where(BatchTask.id.in_(ids)))
            await db.commit()


async def test_stop_plan_for_all_schedule_modes(client: httpx.AsyncClient) -> None:
    """指定时间、连续多轮、每天定时都支持停止计划。"""
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    moment = (datetime.now() + timedelta(hours=2)).replace(microsecond=0)
    created_ids: list[int] = []
    try:
        payloads = [
            {
                "name": f"pytest 停止指定时间 {uuid.uuid4().hex[:6]}",
                "case_ids": [target["id"]],
                "schedule_type": "SCHEDULED",
                "scheduled_at": moment.isoformat(),
                "auto_start": False,
            },
            {
                "name": f"pytest 停止连续多轮 {uuid.uuid4().hex[:6]}",
                "case_ids": [target["id"]],
                "schedule_type": "IMMEDIATE",
                "repeat_rounds": 3,
                "auto_start": False,
            },
            {
                "name": f"pytest 停止每天定时 {uuid.uuid4().hex[:6]}",
                "case_ids": [target["id"]],
                "schedule_type": "DAILY",
                "schedule_time": "09:00",
                "repeat_rounds": 2,
                "auto_start": False,
            },
        ]
        for payload in payloads:
            created = await client.post("/tasks", json=payload)
            assert created.status_code == 200, created.text
            task_id = created.json()["id"]
            created_ids.append(task_id)
            stopped = await client.post(f"/tasks/{task_id}/stop-plan")
            assert stopped.status_code == 200, stopped.text
            body = stopped.json()
            assert body["schedule_active"] is False
            assert body["next_run_at"] is None
            assert body["status"] == "ABORTED"
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id.in_(created_ids)))
            await db.commit()


async def test_stop_plan_rejects_plain_task(client: httpx.AsyncClient) -> None:
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest 普通任务 {uuid.uuid4().hex[:6]}",
            "case_ids": [target["id"]],
            "schedule_type": "IMMEDIATE",
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    try:
        response = await client.post(f"/tasks/{task_id}/stop-plan")
        assert response.status_code == 409
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()


async def test_stop_plan_terminates_inflight_round(client: httpx.AsyncClient) -> None:
    """连续多轮计划执行中停止：根任务标记停止，在跑/待跑轮次被终止。"""
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest 停止执行中多轮 {uuid.uuid4().hex[:6]}",
            "case_ids": [target["id"]],
            "schedule_type": "IMMEDIATE",
            "repeat_rounds": 3,
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    root_id = created.json()["id"]
    child_id: int | None = None
    try:
        async with SessionLocal() as db:
            root = await db.get(BatchTask, root_id)
            root.status = "COMPLETED"
            root.control_state = "FINISHED"
            root.schedule_active = True
            root.started_at = datetime.now()
            child = BatchTask(
                code=f"RUN-{uuid.uuid4().hex[:6]}",
                name="停止执行中多轮 · 第 2/3 轮",
                status="PENDING",
                control_state="RUNNING",
                case_ids=[target["id"]],
                total_cases=1,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                schedule_source_id=root_id,
                repeat_rounds=3,
                round_index=2,
                round_prev_id=root_id,
            )
            db.add(child)
            await db.commit()
            child_id = int(child.id)

        stopped = await client.post(f"/tasks/{root_id}/stop-plan")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["schedule_active"] is False
        assert stopped.json()["control_state"] == "ABORTED"
        async with SessionLocal() as db:
            child = await db.get(BatchTask, child_id)
            assert child is not None
            assert child.status == "ABORTED"
    finally:
        async with SessionLocal() as db:
            ids = [root_id] + ([child_id] if child_id else [])
            await db.execute(delete(BatchTask).where(BatchTask.id.in_(ids)))
            await db.commit()


async def test_sandbox_template_type_guard(client: httpx.AsyncClient) -> None:
    prompts = (await client.get("/prompts", params={"page_size": 200})).json()
    simulator = next(item for item in prompts["items"] if item["code"] == "SIM_DEFAULT_USER")
    response = await client.post(
        f"/prompts/{simulator['id']}/sandbox",
        json={"mode": "JUDGE", "variables": {"case_type": "SINGLE"}},
    )
    assert response.status_code in {400, 422}


async def test_task_rounds_export_xlsx_and_jsonl(client: httpx.AsyncClient) -> None:
    """多轮报表端点：计划根与子批次入口、跨轮聚合页与 JSONL 结构。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    cases = (await client.get("/cases", params={"keyword": "DEMO-SINGLE-001", "page_size": 200})).json()
    target = next(item for item in cases["items"] if item["code"] == "DEMO-SINGLE-001")
    case_id = target["id"]
    marker = uuid.uuid4().hex[:6]
    root_id: int | None = None
    child_id: int | None = None
    started = datetime.now() - timedelta(minutes=5)
    try:
        async with SessionLocal() as db:
            root = BatchTask(
                code=f"RT-{marker}",
                name=f"pytest 多轮导出 {marker}",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[case_id],
                total_cases=1,
                finished_cases=1,
                concurrency=1,
                qps_limit=5.0,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                repeat_rounds=2,
                round_index=1,
                created_by="admin",
                started_at=started,
                finished_at=started + timedelta(seconds=30),
            )
            db.add(root)
            await db.flush()
            child = BatchTask(
                code=f"RT-{marker}-R2",
                name=f"pytest 多轮导出 {marker} · 第 2/2 轮",
                status="COMPLETED",
                control_state="FINISHED",
                case_ids=[case_id],
                total_cases=1,
                finished_cases=1,
                concurrency=1,
                qps_limit=5.0,
                schedule_type="IMMEDIATE",
                schedule_active=False,
                repeat_rounds=2,
                round_index=2,
                round_prev_id=root.id,
                schedule_source_id=root.id,
                created_by="admin",
                started_at=started + timedelta(minutes=1),
                finished_at=started + timedelta(minutes=1, seconds=30),
            )
            db.add(child)
            await db.flush()
            for task_ref, status, score, root_cause in (
                (root, "PASS", 95.0, None),
                (child, "FAIL", 40.0, "RETRIEVAL"),
            ):
                db.add(
                    ExecutionRecord(
                        trace_uid=f"trace-{marker}-{task_ref.round_index}",
                        task_id=task_ref.id,
                        case_id=case_id,
                        case_version=1,
                        case_snapshot={"code": target["code"]},
                        status=status,
                        pass_flag=(status == "PASS"),
                        total_score=score,
                        termination_status="OBJECTIVE_MET" if status == "PASS" else None,
                        turns_used=1,
                        max_turns=5,
                        latency_ms=800.0,
                        ttft_ms=100.0,
                        simulator_tokens=200,
                        judge_tokens=80,
                        root_cause=root_cause,
                        started_at=task_ref.started_at,
                        finished_at=task_ref.finished_at,
                    )
                )
            await db.commit()
            root_id, child_id = int(root.id), int(child.id)

        # 计划根入口：xlsx 多轮报表。
        exported = await client.get(f"/tasks/{root_id}/export/rounds")
        assert exported.status_code == 200, exported.text
        workbook = load_workbook(BytesIO(exported.content))
        assert workbook.sheetnames == [
            "综合概览",
            "轮次对比",
            "跨轮问题清单",
            "用例稳定性",
            "多轮用例明细",
            "口径说明",
        ]
        compare = workbook["轮次对比"]
        assert compare.max_row == 3  # 2 轮 + 表头
        headers = [cell.value for cell in compare[1]]
        assert compare.cell(row=3, column=headers.index("趋势判定") + 1).value == "恶化"
        assert compare.cell(row=3, column=headers.index("本轮新失败用例") + 1).value == target["code"]
        stability = workbook["用例稳定性"]
        stability_headers = [cell.value for cell in stability[1]]
        assert stability.max_row == 2
        assert stability.cell(row=2, column=stability_headers.index("稳定性分级") + 1).value == "波动"
        assert stability.cell(row=2, column=stability_headers.index("状态序列") + 1).value == "通过 → 失败"
        issues = workbook["跨轮问题清单"]
        assert issues.max_row == 2
        assert "原始明细" not in workbook.sheetnames

        # 子批次入口：自动解析到同一计划根。
        from_child = await client.get(f"/tasks/{child_id}/export/rounds")
        assert from_child.status_code == 200, from_child.text
        assert load_workbook(BytesIO(from_child.content)).sheetnames == workbook.sheetnames

        # include_raw=true 附加原始明细。
        raw_export = await client.get(
            f"/tasks/{root_id}/export/rounds", params={"include_raw": "true"}
        )
        assert raw_export.status_code == 200, raw_export.text
        assert "原始明细" in load_workbook(BytesIO(raw_export.content)).sheetnames

        # JSONL：meta / round_summary / case_stability / row。
        jsonl_export = await client.get(
            f"/tasks/{root_id}/export/rounds", params={"format": "jsonl"}
        )
        assert jsonl_export.status_code == 200, jsonl_export.text
        records = [json.loads(line) for line in jsonl_export.content.decode("utf-8").splitlines()]
        kinds = [record["kind"] for record in records]
        assert kinds.count("round_summary") == 2
        assert kinds.count("case_stability") == 1
        assert kinds.count("row") == 2
        assert records[0]["schema"] == "agent-eval/task-rounds"

        # 普通单批次任务没有计划轮次 → 400。
        plain = await client.post(
            "/tasks",
            json={
                "name": f"pytest 普通任务 {marker}",
                "case_ids": [case_id],
                "schedule_type": "IMMEDIATE",
                "auto_start": False,
            },
        )
        assert plain.status_code == 200, plain.text
        plain_id = plain.json()["id"]
        try:
            rejected = await client.get(f"/tasks/{plain_id}/export/rounds")
            assert rejected.status_code == 422
            assert "暂无执行结果" in json.dumps(rejected.json(), ensure_ascii=False)
        finally:
            async with SessionLocal() as db:
                await db.execute(delete(BatchTask).where(BatchTask.id == plain_id))
                await db.commit()
    finally:
        async with SessionLocal() as db:
            if root_id:
                await db.execute(
                    delete(ExecutionRecord).where(
                        ExecutionRecord.task_id.in_([root_id, child_id])
                    )
                )
                await db.execute(
                    delete(BatchTask).where(
                        BatchTask.id.in_([root_id, child_id])
                    )
                )
                await db.commit()


async def test_case_history_export_xlsx_and_jsonl(client: httpx.AsyncClient) -> None:
    """单用例历史执行导出：默认排除草稿试跑、xlsx 三页结构与 JSONL meta/row。"""
    if not await _db_ready():
        pytest.skip("PostgreSQL 不可用")
    marker = uuid.uuid4().hex[:6]
    case_ids: list[int] = []
    started = datetime.now() - timedelta(minutes=5)
    try:
        async with SessionLocal() as db:
            case = TestCase(
                code=f"CHX-{marker}",
                name=f"pytest 历史导出 {marker}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P1",
                tags=["pytest"],
                current_version=1,
                dedupe_hash=f"pytest-{marker}",
                expected_answer="合计 100 元",
            )
            empty_case = TestCase(
                code=f"CHX-{marker}-EMPTY",
                name=f"pytest 历史导出空 {marker}",
                case_type="SINGLE",
                status="ACTIVE",
                priority="P2",
                current_version=1,
                dedupe_hash=f"pytest-{marker}-empty",
            )
            db.add_all([case, empty_case])
            await db.flush()
            case_ids = [int(case.id), int(empty_case.id)]
            for offset_minutes, source, status, score in (
                (0, "BATCH", "PASS", 95.0),
                (1, "BATCH", "FAIL", 40.0),
                (2, "SANDBOX", "PASS", 99.0),
            ):
                db.add(
                    ExecutionRecord(
                        trace_uid=f"trace-{marker}-{offset_minutes}",
                        case_id=case.id,
                        case_version=1,
                        case_snapshot={
                            "code": case.code,
                            "expected_answer": "合计 100 元",
                        },
                        source=source,
                        status=status,
                        pass_flag=(status == "PASS"),
                        total_score=score,
                        turns_used=1,
                        max_turns=5,
                        latency_ms=800.0,
                        ttft_ms=100.0,
                        started_at=started + timedelta(minutes=offset_minutes),
                        finished_at=started
                        + timedelta(minutes=offset_minutes, seconds=10),
                    )
                )
            await db.commit()
            case_id, empty_case_id = case_ids

        # xlsx：默认口径不含草稿试跑 → 2 行明细，时间升序。
        exported = await client.get(f"/cases/{case_id}/export/executions")
        assert exported.status_code == 200, exported.text
        assert exported.headers["content-type"].startswith(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        assert f"case_CHX-{marker}_history_" in exported.headers["content-disposition"]
        workbook = load_workbook(BytesIO(exported.content))
        assert workbook.sheetnames == ["执行概览", "历史执行明细", "口径说明"]
        detail = workbook["历史执行明细"]
        headers = [cell.value for cell in detail[1]]
        assert detail.max_row == 3  # 表头 + 2 行（草稿被排除）
        assert detail.cell(row=3, column=headers.index("执行状态") + 1).value == "失败"
        overview = workbook["执行概览"]
        overview_map = {
            overview.cell(row=row, column=1).value: overview.cell(row=row, column=2).value
            for row in range(1, overview.max_row + 1)
        }
        assert overview_map["总执行次数"] == 2
        assert overview_map["数据口径"] == "全部历史执行（不含草稿试跑）"

        # include_sandbox=true → 3 行。
        with_sandbox = await client.get(
            f"/cases/{case_id}/export/executions", params={"include_sandbox": "true"}
        )
        assert with_sandbox.status_code == 200, with_sandbox.text
        sandbox_workbook = load_workbook(BytesIO(with_sandbox.content))
        assert sandbox_workbook["历史执行明细"].max_row == 4

        # JSONL：meta + 2 行（默认不含草稿）。
        jsonl_export = await client.get(
            f"/cases/{case_id}/export/executions", params={"format": "jsonl"}
        )
        assert jsonl_export.status_code == 200, jsonl_export.text
        records = [
            json.loads(line) for line in jsonl_export.content.decode("utf-8").splitlines()
        ]
        assert records[0]["kind"] == "meta"
        assert records[0]["schema"] == "agent-eval/case-history"
        assert records[0]["case_code"] == f"CHX-{marker}"
        assert records[0]["row_count"] == 2
        assert [record["kind"] for record in records[1:]] == ["row", "row"]
        assert [record["seq"] for record in records[1:]] == [1, 2]

        # 无执行记录的用例 → 422。
        rejected = await client.get(f"/cases/{empty_case_id}/export/executions")
        assert rejected.status_code == 422
        assert "暂无可导出的执行记录" in json.dumps(
            rejected.json(), ensure_ascii=False
        )
    finally:
        async with SessionLocal() as db:
            if case_ids:
                await db.execute(
                    delete(ExecutionRecord).where(
                        ExecutionRecord.case_id.in_(case_ids)
                    )
                )
                await db.execute(
                    delete(TestCase).where(TestCase.id.in_(case_ids))
                )
                await db.commit()

async def test_start_rejects_terminal_task(client: httpx.AsyncClient) -> None:
    """新语义：只有 PENDING 任务允许启动，FAILED 不能被静默洗成 COMPLETED。"""
    cases = (await client.get("/cases", params={"page_size": 1})).json()
    if not cases["items"]:
        pytest.skip("没有可用用例")
    case_id = cases["items"][0]["id"]
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest start guard {uuid.uuid4().hex[:6]}",
            "case_ids": [case_id],
            "schedule_type": "IMMEDIATE",
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    try:
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None
            task.status = "FAILED"
            task.control_state = "FAILED"
            task.finished_at = datetime.now()
            await db.commit()
        response = await client.post(f"/tasks/{task_id}/start")
        assert response.status_code == 409, response.text
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None and task.status == "FAILED"
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()


async def test_retry_failed_rejects_plan_row(client: httpx.AsyncClient) -> None:
    """计划配置行不能被失败重跑接口直接拉起。"""
    cases = (await client.get("/cases", params={"page_size": 1})).json()
    if not cases["items"]:
        pytest.skip("没有可用用例")
    case_id = cases["items"][0]["id"]
    moment = (datetime.now() + timedelta(hours=2)).replace(microsecond=0)
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest retry plan guard {uuid.uuid4().hex[:6]}",
            "case_ids": [case_id],
            "schedule_type": "SCHEDULED",
            "scheduled_at": moment.isoformat(),
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    try:
        response = await client.post(f"/tasks/{task_id}/retry-failed")
        assert response.status_code == 409, response.text
        async with SessionLocal() as db:
            task = await db.get(BatchTask, task_id)
            assert task is not None and task.status == "SCHEDULED"
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()

async def test_abort_chain_root_delegates_to_stop_plan(client: httpx.AsyncClient) -> None:
    """连续多轮链根的 /abort 应等同停止计划，取消后续轮次。"""
    cases = (await client.get("/cases", params={"page_size": 1})).json()
    if not cases["items"]:
        pytest.skip("没有可用用例")
    case_id = cases["items"][0]["id"]
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest abort chain {uuid.uuid4().hex[:6]}",
            "case_ids": [case_id],
            "schedule_type": "IMMEDIATE",
            "repeat_rounds": 3,
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    try:
        response = await client.post(f"/tasks/{task_id}/abort")
        assert response.status_code == 200, response.text
        detail = (await client.get(f"/tasks/{task_id}")).json()
        assert detail["status"] == "ABORTED"
        assert detail["schedule_active"] is False
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()

async def test_delete_task_rejects_pending_and_removes_plan(client: httpx.AsyncClient) -> None:
    """删除任务：执行中/等待启动拒绝删除，计划配置行可直接删除。"""
    cases = (await client.get("/cases", params={"page_size": 1})).json()
    if not cases["items"]:
        pytest.skip("没有可用用例")
    case_id = cases["items"][0]["id"]

    pending = await client.post(
        "/tasks",
        json={
            "name": f"pytest delete pending {uuid.uuid4().hex[:6]}",
            "case_ids": [case_id],
            "schedule_type": "IMMEDIATE",
            "auto_start": False,
        },
    )
    assert pending.status_code == 200, pending.text
    pending_id = pending.json()["id"]
    try:
        blocked = await client.delete(f"/tasks/{pending_id}")
        assert blocked.status_code == 409, blocked.text
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id == pending_id))
            await db.commit()

    moment = (datetime.now() + timedelta(hours=2)).replace(microsecond=0)
    created = await client.post(
        "/tasks",
        json={
            "name": f"pytest delete plan {uuid.uuid4().hex[:6]}",
            "case_ids": [case_id],
            "schedule_type": "SCHEDULED",
            "scheduled_at": moment.isoformat(),
            "auto_start": False,
        },
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    try:
        deleted = await client.delete(f"/tasks/{task_id}")
        assert deleted.status_code == 200, deleted.text
        assert (await client.get(f"/tasks/{task_id}")).status_code == 404
        again = await client.delete(f"/tasks/{task_id}")
        assert again.status_code == 404
    finally:
        async with SessionLocal() as db:
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
            await db.commit()
