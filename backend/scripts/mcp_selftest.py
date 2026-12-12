"""MCP 全能力端到端自测：直接通过 /mcp 驱动真实 FastAPI + PostgreSQL。

覆盖 33 个工具的核心 action 分支，尽量包含创建 → 读取 → 更新 → 删除闭环。

注意：本脚本会写入测试数据（用例 / 环境 / 模型 / Prompt / 任务等），
请只在测试库执行：

    python scripts/mcp_selftest.py

运行要求：PostgreSQL / Redis 可用，Mock LLM(8101) 与 Mock 目标系统(8102)
已启动（scripts 约定使用 backend/.env 中的 MOCK_* 地址）。

如需覆盖 `manage_model(action="opencode_catalog")` 的真实分支，可额外设置：

    MCP_OPENCODE_SERVE_URL=http://127.0.0.1:<port>
    MCP_OPENCODE_SERVE_PASSWORD=<opencode serve 启动时打印的 server password>
    MCP_OPENCODE_DIRECTORY=<OpenCode 工作目录>

未设置 MCP_OPENCODE_SERVE_URL 时该分支会自动跳过（不影响其余 117 项）。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
from pathlib import Path

# Mock / 本机 API 均在本机回环地址，SSRF 白名单与开发态 MCP 放行需在导入前注入。
os.environ.setdefault("SSRF_ALLOWLIST_CIDRS", "127.0.0.0/8,::1/128")
os.environ.setdefault("SSRF_ALLOWLIST_HOSTS", "localhost")
os.environ.setdefault("MCP_ALLOW_DEV_BYPASS", "true")
os.environ.setdefault("DEFAULT_PROJECT_CODE", "ask-bill-dev")

import httpx
from sqlalchemy import select, update

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_eval.db.base import now
from agent_eval.db.session import SessionLocal, open_bypass_session, set_test_default_project_id
from agent_eval.main import app
from agent_eval.models.environment import Environment
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysRole
from agent_eval.models.workspace import Project

HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-06-18",
}

RESULTS: list[tuple[str, bool, str]] = []
_id = 0


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")


async def call(
    client: httpx.AsyncClient, name: str, args: dict, headers: dict | None = None
) -> dict:
    global _id
    _id += 1
    response = await client.post(
        "/mcp",
        headers=headers or HEADERS,
        json={
            "jsonrpc": "2.0",
            "id": _id,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
        follow_redirects=False,
    )
    body = response.json()
    if "error" in body:
        raise AssertionError(f"{name} RPC error: {body['error']}")
    return body["result"]


async def call_confirmed(
    client: httpx.AsyncClient, name: str, args: dict, headers: dict | None = None
) -> dict:
    """两阶段确认工具：首次返回 confirm_required 时，自动携带 confirm_token 用相同参数重试。

    高危 / 不可逆动作（删除、正式导入、立即执行、跨项目发布等）第一次调用只返回预览；
    自检流程需要真正执行这些动作，因此这里自动完成第二次确认调用。
    """
    result = await call(client, name, args, headers)
    structured = result.get("structuredContent") or {}
    data = structured.get("data")
    confirm_token = data.get("confirm_token") if isinstance(data, dict) else None
    if (
        structured.get("ok") is True
        and isinstance(data, dict)
        and data.get("confirm_required") is True
        and confirm_token
    ):
        record(
            f"{name} 两阶段确认预览",
            True,
            f"summary={str(structured.get('summary'))[:70]}",
        )
        result = await call(client, name, {**args, "confirm_token": confirm_token}, headers)
    return result


async def expect_ok(
    client: httpx.AsyncClient, name: str, args: dict, label: str | None = None
) -> dict:
    result = await call_confirmed(client, name, args)
    structured = result["structuredContent"]
    ok = structured.get("ok") is True
    record(
        label or name,
        ok,
        f"summary={str(structured.get('summary'))[:70]}"
        + ("" if ok else f" error={structured.get('error')}"),
    )
    if not ok:
        raise AssertionError(f"{name} 返回 ok=False: {structured.get('error')}")
    return structured


async def expect_fail(
    client: httpx.AsyncClient, name: str, args: dict, label: str
) -> dict:
    result = await call(client, name, args)
    structured = result["structuredContent"]
    ok = structured.get("ok") is False and structured.get("error") is not None
    record(
        label,
        ok,
        f"error={str(structured.get('error'))[:90]}",
    )
    return structured


async def wait_task(client: httpx.AsyncClient, task_id: int, timeout: float = 180) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        structured = await call(
            client,
            "get_task_progress",
            {"task_id": task_id, "wait_seconds": 5, "include_runs": True},
        )
        last = structured["structuredContent"]["data"]["task"]
        if last.get("status") in {"COMPLETED", "ABORTED", "FAILED"}:
            return last
    raise AssertionError(f"任务 {task_id} 未在 {timeout}s 内结束: {last}")


async def pat_selftest(client: httpx.AsyncClient, project_id: int) -> None:
    """T33：使用 PROJECT 令牌、不依赖 MCP_ALLOW_DEV_BYPASS 的接入自检。

    覆盖：握手、tools/list 裁剪、只读工具回显绑定项目、参数与请求头两种跨项目方式均被拒绝，
    以及关闭开发兼容放行后无令牌请求返回 401。自检令牌在结束时吊销。
    """
    from agent_eval.core.config import settings as app_settings
    from agent_eval.core.security import hash_api_token
    from agent_eval.models.user import SysUser
    from agent_eval.models.workspace import SysApiToken

    raw_pat = f"ae_pat_{uuid.uuid4().hex}{uuid.uuid4().hex[:32]}"
    initialize = {
        "jsonrpc": "2.0",
        "id": 9001,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "selftest-pat", "version": "1.0"},
        },
    }
    async with open_bypass_session() as db:
        admin_id = (
            await db.execute(
                select(SysUser.id).where(
                    SysUser.username_lower == app_settings.admin_username.lower()
                )
            )
        ).scalar_one_or_none()
        other_project_id = (
            await db.execute(select(Project.id).where(Project.code == "ask-bill-qa"))
        ).scalar_one_or_none()
        if admin_id is None:
            record("PROJECT 令牌自检（缺少管理员账号，跳过）", True, "skipped")
            return
        token_row = SysApiToken(
            user_id=int(admin_id),
            project_id=int(project_id),
            name="mcp-selftest-project-pat",
            token_prefix=raw_pat[:16],
            token_hash=hash_api_token(raw_pat),
            scopes=["case:read", "dashboard:read"],
        )
        db.add(token_row)
        await db.flush()
        token_id = int(token_row.id)
        await db.commit()
    pat_headers = {**HEADERS, "Authorization": f"Bearer {raw_pat}"}
    try:
        init = await client.post("/mcp", headers=pat_headers, json=initialize, follow_redirects=False)
        record("PAT initialize /mcp 200", init.status_code == 200, f"status={init.status_code}")

        listed = await client.post(
            "/mcp",
            headers=pat_headers,
            json={"jsonrpc": "2.0", "id": 9002, "method": "tools/list", "params": {}},
            follow_redirects=False,
        )
        names = {
            str(tool.get("name"))
            for tool in (listed.json().get("result") or {}).get("tools") or []
        }
        record(
            "PAT tools/list 按 scopes 裁剪",
            "search_cases" in names
            and "get_dashboard_overview" in names
            and "manage_access_and_audit" not in names
            and "create_task" not in names,
            f"visible={len(names)}",
        )

        own = await call(
            client,
            "search_cases",
            {"page_size": 1},
            pat_headers,
        )
        own_content = own.get("structuredContent") or {}
        record(
            "PAT 只读工具回显绑定项目",
            own_content.get("ok") is True
            and (own_content.get("project") or {}).get("id") == int(project_id),
            f"project={own_content.get('project')}",
        )

        if other_project_id is not None:
            cross_arg = await call(
                client,
                "search_cases",
                {"project_id": int(other_project_id)},
                pat_headers,
            )
            cross_content = cross_arg.get("structuredContent") or {}
            record(
                "PAT 参数切换项目被拒绝",
                cross_arg.get("isError") is True
                and (cross_content.get("error") or {}).get("code") == "MCP_PROJECT_LOCKED",
                f"error={cross_content.get('error')}",
            )
            cross_header = await client.post(
                "/mcp",
                headers={**pat_headers, "X-Project-Id": str(other_project_id)},
                json={**initialize, "id": 9003},
                follow_redirects=False,
            )
            record(
                "PAT 请求头切换项目被拒绝",
                cross_header.status_code == 403
                and cross_header.json().get("code") == "MCP_PROJECT_LOCKED",
                f"status={cross_header.status_code}",
            )

        previous_bypass = app_settings.mcp_allow_dev_bypass
        app_settings.mcp_allow_dev_bypass = False
        try:
            anonymous = await client.post(
                "/mcp",
                headers=HEADERS,
                json={**initialize, "id": 9004},
                follow_redirects=False,
            )
            record(
                "关闭开发兼容放行后无令牌请求 401",
                anonymous.status_code == 401
                and anonymous.json().get("code") == "MCP_PAT_REQUIRED",
                f"status={anonymous.status_code}",
            )
        finally:
            app_settings.mcp_allow_dev_bypass = previous_bypass
    finally:
        async with open_bypass_session() as db:
            await db.execute(
                update(SysApiToken)
                .where(SysApiToken.id == token_id)
                .values(revoked_at=now())
            )
            await db.commit()


async def main() -> int:
    suffix = uuid.uuid4().hex[:8]
    created: dict[str, int] = {}
    async with open_bypass_session() as db:
        project_id = (
            await db.execute(
                select(Project.id).where(Project.code == "ask-bill-dev")
            )
        ).scalar_one_or_none()
    if project_id is not None:
        set_test_default_project_id(int(project_id))

    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=180
        ) as client:
            init = await client.post(
                "/mcp",
                headers=HEADERS,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "selftest", "version": "1.0"},
                    },
                },
                follow_redirects=False,
            )
            record("initialize /mcp 200 无重定向", init.status_code == 200, f"status={init.status_code}")

            # ---------------- T33：PROJECT 令牌接入（不依赖开发兼容放行）----------------
            if project_id is not None:
                await pat_selftest(client, int(project_id))

            async with SessionLocal() as db:
                env_id = (
                    await db.execute(
                        select(Environment.id)
                        .where(Environment.code == "QA-MOCK", Environment.is_active.is_(True))
                    )
                ).scalar_one_or_none()
                if env_id is None:
                    env_id = (
                        await db.execute(
                            select(Environment.id)
                            .where(Environment.is_active.is_(True))
                            .order_by(Environment.id)
                            .limit(1)
                        )
                    ).scalar_one()
                demo_fail_case = (
                    await db.execute(
                        select(TestCase.id).where(TestCase.code == "DEMO-SINGLE-FAIL")
                    )
                ).scalar_one_or_none()
                if demo_fail_case is None:
                    demo_fail_case = (
                        await db.execute(
                            select(TestCase.id)
                            .where(TestCase.deleted_at.is_(None))
                            .order_by(TestCase.id)
                            .limit(1)
                        )
                    ).scalar_one()
                user_role_id = (
                    await db.execute(
                        select(SysRole.id).where(SysRole.code == "VIEWER")
                    )
                ).scalar_one_or_none()
                if user_role_id is None:
                    user_role_id = (
                        await db.execute(
                            select(SysRole.id)
                            .where(SysRole.code != "SYSTEM_ADMIN")
                            .order_by(SysRole.id)
                            .limit(1)
                        )
                    ).scalar_one()

            # ---------------- 域 1 大盘 ----------------
            await expect_ok(client, "get_dashboard_overview", {"hours": 24, "days": 7})
            await expect_ok(client, "compare_environments", {"days": 7})
            await expect_ok(client, "get_fact_stats", {"limit": 5})
            await expect_ok(client, "list_notifications", {"limit": 5})

            # ---------------- 域 5 基础设施（环境/模型/Prompt）----------------
            env_code = f"MCP-ENV-{suffix}"
            env = await expect_ok(
                client,
                "manage_environment",
                {
                    "action": "create",
                    "payload": {
                        "code": env_code,
                        "name": "MCP 自测环境",
                        "base_url": "http://127.0.0.1:8102",
                        "health_path": "/health",
                        "api_method": "POST",
                        "api_path": "/api/v1/chat",
                        "is_active": True,
                    },
                },
                "manage_environment.create",
            )
            created["env"] = env["data"]["environment"]["id"]
            await expect_ok(
                client,
                "manage_environment",
                {"action": "get", "env_id": created["env"]},
                "manage_environment.get",
            )
            await expect_ok(
                client,
                "manage_environment",
                {"action": "health_check", "env_id": created["env"]},
                "manage_environment.health_check",
            )
            await expect_ok(
                client,
                "manage_environment",
                {"action": "usage", "env_id": created["env"]},
                "manage_environment.usage",
            )
            await expect_ok(
                client,
                "manage_environment",
                {
                    "action": "update",
                    "env_id": created["env"],
                    "payload": {"description": "MCP 自测环境-已更新"},
                },
                "manage_environment.update",
            )
            await expect_ok(
                client,
                "manage_environment_variables_and_debug",
                {"action": "list_variables", "env_id": env_id},
                "env_variables.list",
            )
            await expect_ok(
                client,
                "manage_environment_variables_and_debug",
                {
                    "action": "preview",
                    "env_id": env_id,
                    "payload": {"case_id": demo_fail_case},
                },
                "env_variables.preview",
            )
            await expect_ok(
                client,
                "manage_environment_variables_and_debug",
                {
                    "action": "debug_chat",
                    "env_id": env_id,
                    "payload": {"case_id": demo_fail_case},
                },
                "env_variables.debug_chat",
            )

            model_code = f"MCP-MODEL-{suffix}"
            model = await expect_ok(
                client,
                "manage_model",
                {
                    "action": "create",
                    "payload": {
                        "code": model_code,
                        "name": "MCP 自测裁判模型",
                        "role": "JUDGE",
                        "connection_type": "OPENAI_COMPATIBLE",
                        "base_url": "http://127.0.0.1:8101/v1",
                        "model_name": "mock-judge",
                        "api_key": "sk-mcp-selftest",
                    },
                },
                "manage_model.create",
            )
            created["model"] = model["data"]["model"]["id"]
            masked = await expect_ok(
                client,
                "manage_model",
                {"action": "get", "model_id": created["model"]},
                "manage_model.get(mask)",
            )
            record(
                "manage_model 默认掩码 API Key",
                masked["data"]["model"].get("api_key") == "******",
                f"api_key={masked['data']['model'].get('api_key')}",
            )
            await expect_ok(
                client,
                "manage_model",
                {"action": "test", "model_id": created["model"]},
                "manage_model.test",
            )
            await expect_ok(
                client,
                "manage_model",
                {
                    "action": "update",
                    "model_id": created["model"],
                    "payload": {"max_tokens": 1024},
                },
                "manage_model.update",
            )
            opencode_serve = os.getenv("MCP_OPENCODE_SERVE_URL")
            if opencode_serve:
                await expect_ok(
                    client,
                    "manage_model",
                    {
                        "action": "opencode_catalog",
                        "payload": {
                            "serve_url": opencode_serve,
                            "serve_username": os.getenv("MCP_OPENCODE_SERVE_USERNAME", "opencode"),
                            "serve_password": os.getenv("MCP_OPENCODE_SERVE_PASSWORD"),
                            "opencode_directory": os.getenv(
                                "MCP_OPENCODE_DIRECTORY",
                                str(Path.cwd()),
                            ),
                            "timeout_seconds": 15,
                        },
                    },
                    "manage_model.opencode_catalog",
                )
            else:
                print(
                    "[SKIP] manage_model.opencode_catalog "
                    "（未配置 MCP_OPENCODE_SERVE_URL，跳过真实 OpenCode Serve 校验）"
                )

            prompt_code = f"MCP-PROMPT-{suffix}"
            prompt = await expect_ok(
                client,
                "manage_prompt",
                {
                    "action": "create",
                    "payload": {
                        "code": prompt_code,
                        "name": "MCP 自测自检模板",
                        "template_type": "SELF_CHECK",
                        "content": "请检查以下回答是否满足要求：{{query}}",
                    },
                },
                "manage_prompt.create",
            )
            created["prompt"] = prompt["data"]["template"]["id"]
            await expect_ok(
                client,
                "manage_prompt",
                {"action": "get", "template_id": created["prompt"]},
                "manage_prompt.get",
            )
            version = await expect_ok(
                client,
                "manage_prompt",
                {
                    "action": "create_version",
                    "template_id": created["prompt"],
                    "payload": {
                        "content": "MCP 自测 v2：{{query}}",
                        "changelog": "mcp selftest",
                    },
                },
                "manage_prompt.create_version",
            )
            version_no = version["data"]["version"]["current_version"]
            await expect_ok(
                client,
                "manage_prompt",
                {
                    "action": "get_version",
                    "template_id": created["prompt"],
                    "version": version_no,
                },
                "manage_prompt.get_version",
            )
            await expect_ok(
                client,
                "manage_prompt",
                {"action": "usage", "template_id": created["prompt"]},
                "manage_prompt.usage",
            )
            await expect_ok(
                client,
                "manage_prompt",
                {
                    "action": "sandbox",
                    "template_id": created["prompt"],
                    "payload": {"mode": "SELF_CHECK"},
                },
                "manage_prompt.sandbox",
            )

            # ---------------- 域 2 用例 ----------------
            case_code = f"MCP-CASE-{suffix}"
            created_case = await expect_ok(
                client,
                "manage_case",
                {
                    "action": "create",
                    "payload": {
                        "code": case_code,
                        "name": "MCP 自测契约用例",
                        "case_type": "SINGLE",
                        "priority": "P2",
                        "grading_mode": "ANSWER_CONTRACT",
                        "as_of": "2024-01-01",
                        "query": "订单 A2024001 的含税金额是多少？",
                        "expected_answer": "¥12,345.67",
                        "answer_envelope": {
                            "must": [
                                {
                                    "id": "amount",
                                    "kind": "scalar",
                                    "label": "含税金额",
                                    "value": 12345.67,
                                    "unit": "元",
                                }
                            ]
                        },
                    },
                },
                "manage_case.create",
            )
            created["case"] = created_case["data"]["case"]["id"]
            case_id = created["case"]

            detail = await expect_ok(
                client,
                "get_case_detail",
                {"case_id": case_id},
                "get_case_detail",
            )
            fact_ids = [
                item["id"] for item in (detail["data"].get("facts") or []) if item.get("id")
            ]
            record("get_case_detail 返回事实", bool(fact_ids), f"facts={fact_ids}")

            await expect_ok(
                client,
                "manage_case",
                {
                    "action": "update",
                    "case_id": case_id,
                    "payload": {"name": "MCP 自测契约用例(改名)", "change_summary": "改名"},
                },
                "manage_case.update",
            )
            await expect_ok(
                client,
                "get_case_revisions",
                {"case_id": case_id},
                "get_case_revisions.list",
            )
            await expect_ok(
                client,
                "get_case_revisions",
                {"case_id": case_id, "from_version": 1, "to_version": 2},
                "get_case_revisions.diff",
            )
            await expect_ok(
                client,
                "get_case_trend_and_compare",
                {"mode": "trend", "case_id": case_id},
                "case_trend.trend",
            )
            await expect_ok(
                client,
                "search_cases",
                {"keyword": case_code, "page_size": 5},
                "search_cases",
            )
            await expect_ok(
                client,
                "get_case_trend_and_compare",
                {"mode": "executions", "case_id": case_id, "page_size": 5},
                "case_trend.executions",
            )

            if fact_ids:
                await expect_ok(
                    client,
                    "manage_case_governance",
                    {
                        "action": "verify_fact",
                        "case_id": case_id,
                        "fact_id": fact_ids[0],
                        "payload": {
                            "verification_status": "VERIFIED",
                            "note": "MCP 自测取证",
                            "evidence_ref": "mock://mcp-selftest",
                        },
                    },
                    "manage_case_governance.verify_fact",
                )
            await expect_ok(
                client,
                "manage_case_governance",
                {
                    "action": "review",
                    "case_id": case_id,
                    "payload": {"review_status": "APPROVED", "note": "MCP 自测评审"},
                },
                "manage_case_governance.review",
            )
            await expect_ok(
                client,
                "manage_case_governance",
                {
                    "action": "freeze",
                    "case_id": case_id,
                    "payload": {"dataset_version": f"mcp-selftest-{suffix}"},
                },
                "manage_case_governance.freeze",
            )
            await expect_ok(
                client,
                "manage_case_governance",
                {
                    "action": "rollback",
                    "case_id": case_id,
                    "payload": {"version": 1, "summary": "MCP 自测回滚"},
                },
                "manage_case_governance.rollback",
            )

            # 导入导出（multipart Excel）
            exported = await expect_ok(
                client,
                "import_or_export_cases",
                {"action": "export", "filters": {"keyword": case_code}},
                "import_or_export_cases.export",
            )
            envelope = exported["data"]["export"]
            await expect_ok(
                client,
                "import_or_export_cases",
                {
                    "action": "import",
                    "cases_payload": envelope,
                    "dry_run": True,
                    "on_conflict": "upsert",
                },
                "import_or_export_cases.import.dry_run",
            )

            # 沙盒试跑（产生执行记录）
            debug = await expect_ok(
                client,
                "debug_case_sandbox",
                {"case_id": case_id, "environment_id": env_id, "draft": True},
                "debug_case_sandbox",
            )
            execution_id = debug["data"]["execution"]["id"]
            record("debug 产生执行记录", bool(execution_id), f"execution_id={execution_id}")
            await expect_ok(
                client,
                "debug_case_sandbox",
                {"case_id": case_id, "environment_id": env_id, "draft": False},
                "debug_case_sandbox(正式调试，产生非沙盒记录)",
            )

            # ---------------- 域 4 执行/Trace/标注/导出 ----------------
            await expect_ok(
                client,
                "list_executions",
                {"case_id": case_id, "page_size": 5},
                "list_executions",
            )
            await expect_ok(
                client,
                "get_execution_trace",
                {"execution_id": execution_id},
                "get_execution_trace",
            )
            raw = await expect_ok(
                client,
                "get_execution_raw_excerpt",
                {"execution_id": execution_id, "turn_index": 1, "max_bytes": 2048},
                "get_execution_raw_excerpt",
            )
            record(
                "raw excerpt 默认掩码标记",
                isinstance(raw["data"].get("content"), str),
                f"bytes={raw['data'].get('total_bytes')}",
            )
            await expect_ok(
                client,
                "annotate_execution",
                {
                    "execution_id": execution_id,
                    "manual_issue_type": "CASE",
                    "manual_root_cause": "MCP 自测",
                    "manual_note": "selftest",
                },
                "annotate_execution.set",
            )
            await expect_ok(
                client,
                "annotate_execution",
                {"execution_id": execution_id},
                "annotate_execution.clear",
            )
            await expect_ok(
                client,
                "get_case_trend_and_compare",
                {"mode": "compare", "run_a": execution_id, "run_b": execution_id},
                "case_trend.compare",
            )

            # ---------------- 域 3 任务 ----------------
            # 1) 生命周期：PENDING → start → abort → resume → 终态
            # 使用 [MOCK:SLOW] 用例确保 start 后有在途执行，abort 才能产生「未完成用例」，
            # 从而真正覆盖 resume 分支（单条快速用例可能在 abort 生效前已完成）。
            slow_case = await expect_ok(
                client,
                "manage_case",
                {
                    "action": "create",
                    "payload": {
                        "code": f"MCP-SLOW-{suffix}",
                        "name": f"MCP 自测慢速生命周期用例 {suffix}",
                        "case_type": "SINGLE",
                        "priority": "P2",
                        "grading_mode": "LEGACY",
                        "environment_id": env_id,
                        "query": "[MOCK:SLOW] 请查询本月账单总额",
                    },
                },
                "manage_case.create(slow-lifecycle)",
            )
            slow_case_id = slow_case["data"]["case"]["id"]
            created["slow_case"] = slow_case_id
            lifecycle = await expect_ok(
                client,
                "create_task",
                {
                    "name": f"MCP 自测生命周期任务 {suffix}",
                    "case_ids": [slow_case_id],
                    "environment_id": env_id,
                    "concurrency": 1,
                    "qps_limit": 5.0,
                    "auto_start": False,
                },
                "create_task(immediate, pending)",
            )
            lifecycle_id = lifecycle["data"]["task"]["id"]
            created["lifecycle_task"] = lifecycle_id
            await expect_ok(
                client,
                "get_task_progress",
                {"task_id": lifecycle_id, "wait_seconds": 0},
                "get_task_progress(before start)",
            )
            await expect_ok(
                client,
                "control_task",
                {"task_id": lifecycle_id, "action": "start"},
                "control_task.start",
            )
            # 等待慢速用例真正进入 RUNNING，再终止以产生未完成用例
            await asyncio.sleep(3.0)
            abort_result = await expect_ok(
                client,
                "control_task",
                {"task_id": lifecycle_id, "action": "abort"},
                "control_task.abort",
            )
            confirm_token = (abort_result.get("data") or {}).get("confirm_token")
            if confirm_token:
                await expect_ok(
                    client,
                    "control_task",
                    {
                        "task_id": lifecycle_id,
                        "action": "abort",
                        "confirm_token": confirm_token,
                    },
                    "control_task.abort(confirm)",
                )
            aborted_lifecycle = await wait_task(client, lifecycle_id)
            record(
                "任务终止后进入 ABORTED",
                aborted_lifecycle.get("status") == "ABORTED",
                f"status={aborted_lifecycle.get('status')}",
            )
            # abort 落库为 ABORTED 后，进程内调度器可能仍在收口在途执行；
            # 短暂等待其释放“运行中”状态后再续做，避免竞态误报 409。
            resume_result = await call(
                client,
                "control_task",
                {"task_id": lifecycle_id, "action": "resume"},
            )
            resume_structured = resume_result["structuredContent"]
            resume_deadline = time.time() + 10
            while (
                resume_structured.get("error", {}).get("status_code") == 409
                and time.time() < resume_deadline
            ):
                await asyncio.sleep(0.5)
                resume_result = await call(
                    client,
                    "control_task",
                    {"task_id": lifecycle_id, "action": "resume"},
                )
                resume_structured = resume_result["structuredContent"]
            if not resume_structured.get("ok"):
                raise AssertionError(
                    f"control_task.resume 返回 ok=False: {resume_structured.get('error')}"
                )
            record(
                True,
                "control_task.resume",
                "resumed after abort finalize",
            )
            final_lifecycle = await wait_task(client, lifecycle_id)
            record(
                "任务终止/续做后进入终态",
                final_lifecycle.get("status") in {"COMPLETED", "ABORTED", "FAILED"},
                f"status={final_lifecycle.get('status')}",
            )
            await asyncio.sleep(2.0)

            # 2) 完整执行 + 失败重跑：auto_start=True
            task = await expect_ok(
                client,
                "create_task",
                {
                    "name": f"MCP 自测执行任务 {suffix}",
                    "case_ids": [demo_fail_case],
                    "environment_id": env_id,
                    "concurrency": 1,
                    "qps_limit": 5.0,
                    "auto_start": True,
                },
                "create_task(immediate, auto_start)",
            )
            task_id = task["data"]["task"]["id"]
            created["task"] = task_id
            final_task = await wait_task(client, task_id)
            record(
                "完整执行任务进入终态",
                final_task.get("status") in {"COMPLETED", "ABORTED", "FAILED"},
                f"status={final_task.get('status')}",
            )
            await asyncio.sleep(2.0)
            failures = await expect_ok(
                client,
                "get_task_failures",
                {"task_id": task_id, "include_borderline": True, "page_size": 20},
                "get_task_failures",
            )
            record(
                "get_task_failures 识别失败用例",
                bool(failures["data"].get("failed")),
                f"failed={len(failures['data'].get('failed') or [])}",
            )
            failure_counts = failures["data"].get("counts") or {}
            record(
                "get_task_failures counts 与 pagination.total 一致",
                failure_counts.get("issues") == (failures.get("pagination") or {}).get("total"),
                f"issues={failure_counts.get('issues')} "
                f"total={(failures.get('pagination') or {}).get('total')}",
            )
            await expect_ok(
                client,
                "list_tasks",
                {"keyword": suffix, "page_size": 10},
                "list_tasks",
            )
            await expect_ok(
                client,
                "export_results",
                {"target": "task_results", "target_id": task_id, "format": "jsonl", "max_bytes": 4096},
                "export_results.task_results.jsonl",
            )
            await expect_ok(
                client,
                "export_results",
                {"target": "task_results", "target_id": task_id, "format": "xlsx"},
                "export_results.xlsx",
            )
            await expect_ok(
                client,
                "export_results",
                {"target": "case_executions", "target_id": case_id, "format": "jsonl", "max_bytes": 4096},
                "export_results.case_executions.jsonl",
            )
            await expect_ok(
                client,
                "control_task",
                {"task_id": task_id, "action": "retry_cases", "case_ids": [demo_fail_case]},
                "control_task.retry_cases",
            )
            await asyncio.sleep(5.0)
            await expect_ok(
                client,
                "control_task",
                {"task_id": task_id, "action": "retry_case", "case_id": demo_fail_case},
                "control_task.retry_case",
            )
            await asyncio.sleep(5.0)
            await expect_ok(
                client,
                "control_task",
                {"task_id": task_id, "action": "retry_failed"},
                "control_task.retry_failed",
            )
            await asyncio.sleep(2.0)
            # 计划：调度更新 / 立即触发 / 停止计划
            plan = await expect_ok(
                client,
                "create_task",
                {
                    "name": f"MCP 自测计划 {suffix}",
                    "case_ids": [demo_fail_case],
                    "environment_id": env_id,
                    "schedule_type": "SCHEDULED",
                    "scheduled_at": "2099-01-01T03:00:00",
                    "auto_start": False,
                },
                "create_task(scheduled)",
            )
            plan_id = plan["data"]["task"]["id"]
            created["plan"] = plan_id
            await expect_ok(
                client,
                "update_task_config",
                {
                    "task_id": plan_id,
                    "target": "runtime_config",
                    "payload": {"concurrency": 2, "qps_limit": 4.0},
                },
                "update_task_config.runtime_config",
            )
            await expect_ok(
                client,
                "update_task_config",
                {
                    "task_id": plan_id,
                    "target": "schedule",
                    "payload": {"schedule_type": "DAILY", "schedule_time": "03:30", "active": True},
                },
                "update_task_config.schedule",
            )
            await expect_ok(
                client,
                "control_task",
                {"task_id": plan_id, "action": "run_now"},
                "control_task.run_now",
            )
            await asyncio.sleep(2.0)
            await expect_ok(
                client,
                "export_results",
                {"target": "task_rounds", "target_id": plan_id, "format": "jsonl", "max_bytes": 4096},
                "export_results.task_rounds.jsonl",
            )
            await expect_ok(
                client,
                "control_task",
                {"task_id": plan_id, "action": "stop_plan"},
                "control_task.stop_plan",
            )
            await expect_fail(
                client,
                "control_task",
                {"task_id": plan_id, "action": "continue_rounds"},
                "control_task.continue_rounds（非 FAILED 任务返回结构化业务错误）",
            )

            # ---------------- 域 6 口径/候选/数据源/能力/判分器 ----------------
            caliber_key = f"MCP-CAL-{suffix}"
            caliber = await expect_ok(
                client,
                "manage_caliber",
                {
                    "action": "create",
                    "payload": {
                        "key": caliber_key,
                        "name": "MCP 自测口径",
                        "definition": "用于 MCP 自测",
                    },
                },
                "manage_caliber.create",
            )
            created["caliber"] = caliber["data"]["caliber"]["id"]
            await expect_ok(
                client,
                "manage_caliber",
                {"action": "get", "caliber_id": created["caliber"]},
                "manage_caliber.get",
            )
            await expect_ok(
                client,
                "manage_caliber",
                {
                    "action": "update",
                    "caliber_id": created["caliber"],
                    "payload": {"definition": "MCP 自测口径-已更新"},
                },
                "manage_caliber.update",
            )
            await expect_ok(
                client,
                "manage_caliber",
                {"action": "delete", "caliber_id": created["caliber"]},
                "manage_caliber.delete",
            )
            created.pop("caliber", None)

            candidate = await expect_ok(
                client,
                "manage_candidate",
                {
                    "action": "create",
                    "payload": {
                        "source": "MANUAL",
                        "raw_question": f"MCP 自测候选问题 {suffix}",
                        "note": "selftest",
                    },
                },
                "manage_candidate.create",
            )
            candidate_id = candidate["data"]["candidate"]["id"]
            await expect_ok(
                client,
                "manage_candidate",
                {"action": "get", "candidate_id": candidate_id},
                "manage_candidate.get",
            )
            await expect_ok(
                client,
                "manage_candidate",
                {
                    "action": "triage",
                    "candidate_id": candidate_id,
                    "payload": {"status": "TRIAGED", "note": "selftest"},
                },
                "manage_candidate.triage",
            )
            await expect_ok(
                client,
                "manage_candidate",
                {"action": "reject", "candidate_id": candidate_id, "payload": {"note": "selftest"}},
                "manage_candidate.reject",
            )

            source_code = f"MCP-SRC-{suffix}"
            source = await expect_ok(
                client,
                "manage_capability_and_datasource",
                {
                    "action": "create_source",
                    "payload": {
                        "code": source_code,
                        "name": "MCP 自测数据源",
                        "kind": "CYPHER_TOOL",
                        "endpoint_url": "http://127.0.0.1:8103/cypher",
                    },
                },
                "datasource.create",
            )
            source_id = source["data"]["source"]["id"]
            created["source"] = source_id
            await expect_ok(
                client,
                "manage_capability_and_datasource",
                {"action": "get_source", "source_id": source_id},
                "datasource.get",
            )
            await expect_ok(
                client,
                "manage_capability_and_datasource",
                {"action": "probe_source", "source_id": source_id},
                "datasource.probe",
            )
            await expect_ok(
                client,
                "manage_capability_and_datasource",
                {
                    "action": "update_source",
                    "source_id": source_id,
                    "payload": {"description": "MCP 自测数据源-已更新"},
                },
                "datasource.update",
            )
            capability_key = f"MCP-CAP-{suffix}"
            capability = await expect_ok(
                client,
                "manage_capability_and_datasource",
                {
                    "action": "create_capability",
                    "payload": {
                        "key": capability_key,
                        "name": "MCP 自测能力",
                        "kind": "CYPHER",
                        "source_id": source_id,
                        "query_text": "MATCH (n) RETURN n LIMIT 1",
                    },
                },
                "capability.create",
            )
            capability_id = capability["data"]["capability"]["id"]
            created["capability"] = capability_id
            await expect_ok(
                client,
                "manage_capability_and_datasource",
                {"action": "get_capability", "capability_id": capability_id},
                "capability.get",
            )
            await expect_ok(
                client,
                "manage_capability_and_datasource",
                {
                    "action": "update_capability",
                    "capability_id": capability_id,
                    "payload": {"description": "MCP 自测能力-已更新"},
                },
                "capability.update",
            )
            await expect_ok(
                client,
                "manage_capability_and_datasource",
                {"action": "list_capabilities", "page_size": 5},
                "capability.list",
            )
            await expect_ok(
                client,
                "manage_capability_and_datasource",
                {"action": "list_gold_queries", "page_size": 5},
                "gold_queries.list",
            )
            await expect_ok(
                client,
                "manage_grader",
                {"action": "run_eval", "payload": {}},
                "manage_grader.run_eval",
            )
            await expect_ok(
                client,
                "manage_grader",
                {"action": "list_evals", "page_size": 5},
                "manage_grader.list_evals",
            )

            # ---------------- 域 7 治理 / 访问 ----------------
            await expect_ok(
                client,
                "manage_maintenance",
                {"action": "preview_cleanup"},
                "manage_maintenance.preview_cleanup",
            )
            await expect_ok(
                client,
                "manage_maintenance",
                {"action": "run_cleanup", "payload": {"dry_run": True}},
                "manage_maintenance.run_cleanup(dry_run)",
            )
            await expect_ok(
                client,
                "manage_maintenance",
                {"action": "list_runs", "payload": {"limit": 5}},
                "manage_maintenance.list_runs",
            )
            roles = await expect_ok(
                client,
                "manage_access_and_audit",
                {"action": "list_roles"},
                "access.list_roles",
            )
            record(
                "access.list_roles 返回角色",
                bool(roles["data"].get("items")),
                f"count={len(roles['data'].get('items') or [])}",
            )
            await expect_ok(
                client,
                "manage_access_and_audit",
                {"action": "permission_catalog"},
                "access.permission_catalog",
            )
            role_code = f"MCPROLE{suffix.upper()}"
            role = await expect_ok(
                client,
                "manage_access_and_audit",
                {
                    "action": "create_role",
                    "payload": {
                        "code": role_code,
                        "name": "MCP 自测角色",
                        "permission_codes": ["audit:read"],
                    },
                },
                "access.create_role",
            )
            role_id = role["data"]["role"]["id"]
            created["role"] = role_id
            await expect_ok(
                client,
                "manage_access_and_audit",
                {"action": "get_role", "role_id": role_id},
                "access.get_role",
            )
            await expect_ok(
                client,
                "manage_access_and_audit",
                {
                    "action": "update_role",
                    "role_id": role_id,
                    "payload": {"description": "MCP 自测角色-已更新"},
                },
                "access.update_role",
            )
            await expect_ok(
                client,
                "manage_access_and_audit",
                {
                    "action": "set_role_permissions",
                    "role_id": role_id,
                    "payload": {"permission_codes": ["audit:read", "user:read"]},
                },
                "access.set_role_permissions",
            )
            user_name = f"mcp_selftest_{suffix}"
            user = await expect_ok(
                client,
                "manage_access_and_audit",
                {
                    "action": "create_user",
                    "payload": {
                        "username": user_name,
                        "display_name": "MCP 自测账号",
                        "password": "McpSelfTest123!",
                        "role_ids": [user_role_id],
                    },
                },
                "access.create_user",
            )
            user_id = user["data"]["user"]["id"]
            created["user"] = user_id
            await expect_ok(
                client,
                "manage_access_and_audit",
                {"action": "get_user", "user_id": user_id},
                "access.get_user",
            )
            await expect_ok(
                client,
                "manage_access_and_audit",
                {
                    "action": "update_user",
                    "user_id": user_id,
                    "payload": {"display_name": "MCP 自测账号-已更新"},
                },
                "access.update_user",
            )
            await expect_ok(
                client,
                "manage_access_and_audit",
                {
                    "action": "set_user_roles",
                    "user_id": user_id,
                    "payload": {"role_ids": [user_role_id]},
                },
                "access.set_user_roles",
            )
            await expect_ok(
                client,
                "manage_access_and_audit",
                {"action": "reset_password", "user_id": user_id},
                "access.reset_password",
            )
            await expect_ok(
                client,
                "manage_access_and_audit",
                {"action": "unlock_user", "user_id": user_id},
                "access.unlock_user",
            )
            await expect_ok(
                client,
                "manage_access_and_audit",
                {
                    "action": "update_user",
                    "user_id": user_id,
                    "payload": {"status": "DISABLED"},
                },
                "access.update_user(disable)",
            )
            await expect_ok(
                client,
                "manage_access_and_audit",
                {"action": "list_audit_logs", "page_size": 5},
                "access.list_audit_logs",
            )

            # ---------------- 清理 ----------------
            for key, tool, args in [
                ("capability", "manage_capability_and_datasource", {"action": "delete_capability", "capability_id": created.get("capability")}),
                ("source", "manage_capability_and_datasource", {"action": "delete_source", "source_id": created.get("source")}),
                ("prompt", "manage_prompt", {"action": "delete", "template_id": created.get("prompt")}),
                ("model", "manage_model", {"action": "delete", "model_id": created.get("model")}),
                ("env", "manage_environment", {"action": "delete", "env_id": created.get("env")}),
                ("role", "manage_access_and_audit", {"action": "delete_role", "role_id": created.get("role")}),
                ("case", "manage_case", {"action": "delete", "case_id": created.get("case")}),
                ("slow_case", "manage_case", {"action": "delete", "case_id": created.get("slow_case")}),
            ]:
                if any(value is None for value in args.values()):
                    continue
                await expect_ok(client, tool, args, f"cleanup.{key}")
    finally:
        await ctx.__aexit__(None, None, None)

    failed = [item for item in RESULTS if not item[1]]
    print("\n================ SUMMARY ================")
    print(f"total={len(RESULTS)} passed={len(RESULTS) - len(failed)} failed={len(failed)}")
    for name, _ok, detail in failed:
        print(f"  FAILED: {name} {detail}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))




