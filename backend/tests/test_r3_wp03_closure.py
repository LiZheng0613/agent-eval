"""R3-WP03 回归：MCP unmask 指纹、compact error_message、Resource 权限、Triage 环境过滤。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_arch007_mcp import FakeClient

from agent_eval.api.v1.serializers import execution_to_item
from agent_eval.core.context import (
    mcp_actor_id_var,
    mcp_project_id_var,
    mcp_scopes_var,
    mcp_token_id_var,
    mcp_token_scope_type_var,
)
from agent_eval.db.session import open_bypass_session
from agent_eval.mcp.tools import executions as executions_tool
from agent_eval.mcp.tools import filter_resources_for_token
from agent_eval.mcp.tools import infra as infra_tool
from agent_eval.models.environment import Environment
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysUser
from agent_eval.models.workspace import Project
from agent_eval.schemas.task import ExecutionListItem
from agent_eval.services.triage import service as triage_service

pytestmark = [pytest.mark.asyncio]


def _bind_actor() -> list[tuple[object, object]]:
    return [
        (mcp_actor_id_var, mcp_actor_id_var.set(8803)),
        (mcp_token_id_var, mcp_token_id_var.set(91)),
        (mcp_project_id_var, mcp_project_id_var.set(1)),
        (mcp_token_scope_type_var, mcp_token_scope_type_var.set("PROJECT")),
    ]


def _reset(tokens: list[tuple[object, object]]) -> None:
    for var, tok in reversed(tokens):
        var.reset(tok)  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# R3-A15：所有 unmask 入口完整参数纳入确认指纹
# --------------------------------------------------------------------------- #
async def test_r3_a15_unmask_confirmation_fingerprints_full_action_params() -> None:
    tokens = _bind_actor()
    try:
        # manage_environment update：payload 变化不可复用
        env_client = FakeClient({("PUT", "/environments/5"): {"id": 5, "name": "A"}})
        first = await infra_tool.manage_environment(
            env_client,
            action="update",
            env_id=5,
            payload={"name": "A"},
            mask_secrets=False,
        )
        assert first.data["confirm_required"] is True
        tampered = await infra_tool.manage_environment(
            env_client,
            action="update",
            env_id=5,
            payload={"name": "TAMPERED"},
            mask_secrets=False,
            confirm_token=first.data["confirm_token"],
        )
        assert tampered.data["confirm_required"] is True
        assert not any(call[0] == "PUT" for call in env_client.calls)

        # manage_model update：payload 变化不可复用
        model_client = FakeClient({("PUT", "/models/7"): {"id": 7}})
        first_model = await infra_tool.manage_model(
            model_client,
            action="update",
            model_id=7,
            payload={"name": "A"},
            mask_secrets=False,
        )
        assert first_model.data["confirm_required"] is True
        tampered_model = await infra_tool.manage_model(
            model_client,
            action="update",
            model_id=7,
            payload={"name": "B"},
            mask_secrets=False,
            confirm_token=first_model.data["confirm_token"],
        )
        assert tampered_model.data["confirm_required"] is True
        assert not any(call[0] == "PUT" for call in model_client.calls)

        # manage_telemetry_provider update
        tel_client = FakeClient({("PUT", "/telemetry-providers/9"): {"id": 9}})
        first_tel = await infra_tool.manage_telemetry_provider(
            tel_client,
            action="update",
            provider_id=9,
            payload={"name": "A"},
            mask_secrets=False,
        )
        assert first_tel.data["confirm_required"] is True
        tampered_tel = await infra_tool.manage_telemetry_provider(
            tel_client,
            action="update",
            provider_id=9,
            payload={"name": "B"},
            mask_secrets=False,
            confirm_token=first_tel.data["confirm_token"],
        )
        assert tampered_tel.data["confirm_required"] is True
        assert not any(call[0] == "PUT" for call in tel_client.calls)

        # raw_excerpt：section / offset / max_bytes 不可篡改复用
        raw_client = FakeClient({("GET", "/executions/11/raw"): {"turns": []}})
        first_raw = await executions_tool.raw_excerpt(
            raw_client,
            execution_id=11,
            turn_index=1,
            section="both",
            offset=0,
            max_bytes=1024,
            mask_secrets=False,
        )
        assert first_raw.data["confirm_required"] is True
        tampered_raw = await executions_tool.raw_excerpt(
            raw_client,
            execution_id=11,
            turn_index=1,
            section="response",
            offset=10,
            max_bytes=1024,
            mask_secrets=False,
            confirm_token=first_raw.data["confirm_token"],
        )
        assert tampered_raw.data["confirm_required"] is True
        assert not any(call[0] == "GET" for call in raw_client.calls)

        # environment preview / debug_chat：payload 不可篡改复用
        preview_client = FakeClient(
            {("POST", "/environments/5/preview"): {"ok": True}}
        )
        first_preview = await infra_tool.environment_variables_and_debug(
            preview_client,
            action="preview",
            env_id=5,
            payload={"case_id": 1},
            mask_secrets=False,
        )
        assert first_preview.data["confirm_required"] is True
        tampered_preview = await infra_tool.environment_variables_and_debug(
            preview_client,
            action="preview",
            env_id=5,
            payload={"case_id": 2},
            mask_secrets=False,
            confirm_token=first_preview.data["confirm_token"],
        )
        assert tampered_preview.data["confirm_required"] is True
        assert not any(call[0] == "POST" for call in preview_client.calls)
    finally:
        _reset(tokens)


# --------------------------------------------------------------------------- #
# R3-A18：WS ack 跨项目不标记、成功 ack 返回 inbox_delivery_id
# --------------------------------------------------------------------------- #
async def test_r3_a18_ack_result_reports_only_marked_inbox_row() -> None:
    from sqlalchemy import delete
    from test_rbac_and_onboarding import _make_user, _project

    from agent_eval.api.v1.ws import _notification_ack_result
    from agent_eval.models.notification import NotificationDelivery, NotificationEvent

    sfx = uuid.uuid4().hex[:6]
    uid: int | None = None
    deliveries: dict[str, int] = {}
    async with open_bypass_session() as db:
        dev = await _project(db, "ask-bill-dev")
        qa = await _project(db, "ask-bill-qa")
        user = await _make_user(db, f"r3a18_{sfx}")
        uid = int(user.id)
        for tag, proj in (("dev", dev), ("qa", qa)):
            ev = NotificationEvent(
                event_uid=f"r3a18-{sfx}-{tag}",
                event_type="task.completed",
                category="TASK",
                project_id=int(proj.id),
                project_code=proj.code,
                title=f"{tag} {sfx}",
                message="m",
                owner_user_id=uid,
            )
            db.add(ev)
            await db.flush()
            row = NotificationDelivery(
                event_id=int(ev.id),
                user_id=uid,
                delivery_kind="INBOX",
                status="SENT",
            )
            db.add(row)
            await db.flush()
            deliveries[tag] = int(row.id)
        dev_id = int(dev.id)
        await db.commit()
    try:
        unread, marked = await _notification_ack_result(
            uid, deliveries["qa"], allowed_project_ids=frozenset({dev_id})
        )
        assert marked is None
        async with open_bypass_session() as db:
            qa_row = await db.get(NotificationDelivery, deliveries["qa"])
            assert qa_row is not None and qa_row.read_at is None
        unread, marked = await _notification_ack_result(
            uid, deliveries["dev"], allowed_project_ids=frozenset({dev_id})
        )
        assert marked == deliveries["dev"]
        assert unread == 0
    finally:
        if uid is not None:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(NotificationDelivery).where(NotificationDelivery.user_id == uid)
                )
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.owner_user_id == uid)
                )
                await db.execute(delete(SysUser).where(SysUser.id == uid))
                await db.commit()


# --------------------------------------------------------------------------- #
# R3-A19：ExecutionListItem 含 error_message 且 REST/MCP compact 一致
# --------------------------------------------------------------------------- #
async def test_r3_a19_execution_list_item_exposes_error_message() -> None:
    assert "error_message" in ExecutionListItem.model_fields
    async with open_bypass_session() as db:
        record = (
            await db.execute(
                select(ExecutionRecord)
                .where(ExecutionRecord.error_message.is_not(None))
                .limit(1)
            )
        ).scalars().first()
        if record is None:
            record = (await db.execute(select(ExecutionRecord).limit(1))).scalars().first()
        assert record is not None
        item = execution_to_item(record)
        assert item.error_message == record.error_message
        expected = record.error_message
    client = FakeClient(
        {
            ("GET", "/executions"): {
                "items": [
                    {
                        "id": 1,
                        "task_id": 2,
                        "case_id": 3,
                        "case_code": "C-3",
                        "status": "ERROR",
                        "pass_flag": False,
                        "total_score": 0.0,
                        "turns_used": 1,
                        "latency_ms": 0.28,
                        "started_at": "2026-12-17T10:00:00",
                        "finished_at": "2026-12-17T10:00:01",
                        "error_message": expected if expected is not None else "ValidationError",
                        "error_kind": "BUSINESS",
                        "termination_status": "COMPLETED",
                    }
                ],
                "total": 1,
            }
        }
    )
    result = await executions_tool.list_executions(client, task_id=2, compact=True)
    assert result.data["items"][0]["error_message"] is not None


# --------------------------------------------------------------------------- #
# R3-A20：dashboard_overview Resource 要求 execution:read + stats:read
# --------------------------------------------------------------------------- #
def test_r3_a20_dashboard_resource_visibility_matches_read_permissions() -> None:
    resources = [
        SimpleNamespace(name="dashboard_overview"),
        SimpleNamespace(name="my_projects"),
    ]
    scope_type = mcp_token_scope_type_var.set("PROJECT")
    try:
        for scopes, visible in (
            ({"execution:read", "stats:read"}, True),
            ({"execution:read"}, False),
            ({"stats:read"}, False),
            ({"dashboard:read"}, False),
            ({"dashboard:read", "execution:read", "stats:read"}, True),
        ):
            tok = mcp_scopes_var.set(frozenset(scopes))
            try:
                names = {item.name for item in filter_resources_for_token(resources)}
            finally:
                mcp_scopes_var.reset(tok)
            assert ("dashboard_overview" in names) is visible, scopes
            assert "my_projects" in names
    finally:
        mcp_token_scope_type_var.reset(scope_type)


# --------------------------------------------------------------------------- #
# R3-A17：Triage 三接口 environment_id（含 0=UNBOUND）过滤
# --------------------------------------------------------------------------- #
async def test_r3_a17_triage_environment_filter_including_unbound() -> None:
    sfx = uuid.uuid4().hex[:6]
    async with open_bypass_session() as db:
        try:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            env_id = await db.scalar(
                select(Environment.id).where(Environment.project_id == int(project.id)).limit(1)
            )
            if env_id is None:
                env = Environment(
                    project_id=int(project.id),
                    code=f"r3env-{sfx}",
                    name="R3 env",
                    base_url="http://127.0.0.1:8002",
                    visibility="PERSONAL",
                )
                db.add(env)
                await db.flush()
                env_id = int(env.id)
            case_dev = TestCase(
                project_id=int(project.id),
                code=f"R3A17-{sfx}-1",
                name="env case",
                case_type="SINGLE",
                query="q",
                lineage_key=uuid.uuid4().hex,
            )
            case_none = TestCase(
                project_id=int(project.id),
                code=f"R3A17-{sfx}-2",
                name="unbound case",
                case_type="SINGLE",
                query="q",
                lineage_key=uuid.uuid4().hex,
            )
            db.add_all([case_dev, case_none])
            await db.flush()
            task = BatchTask(
                project_id=int(project.id),
                code=f"R3A17-T-{sfx}",
                name=f"R3A17 task {sfx}",
                status="FAILED",
                case_ids=[int(case_dev.id), int(case_none.id)],
                total_cases=2,
                environment_id=int(env_id),
            )
            db.add(task)
            await db.flush()
            for idx, (case_row, env_scope) in enumerate(
                ((case_dev, int(env_id)), (case_none, None))
            ):
                db.add(
                    ExecutionRecord(
                        project_id=int(project.id),
                        trace_uid=f"trace-r3a17-{sfx}-{idx}",
                        task_id=int(task.id),
                        case_id=int(case_row.id),
                        case_version=1,
                        environment_id=env_scope,
                        source="BATCH",
                        status="ERROR",
                        pass_flag=False,
                        total_score=0.0,
                        error_kind="ENV",
                        error_message="boom",
                    )
                )
            await db.flush()
            task_id = int(task.id)
            # 三接口在服务层均按 environment_id 过滤
            summary_all = await triage_service.triage_summary(
                db, task, allow_write=False
            )
            assert summary_all.total == 2
            summary_unbound = await triage_service.triage_summary(
                db, task, allow_write=False, environment_id=0
            )
            assert summary_unbound.total == 1
            summary_env = await triage_service.triage_summary(
                db, task, allow_write=False, environment_id=int(env_id)
            )
            assert summary_env.total == 1
            items_unbound, total_unbound = await triage_service.triage_items(
                db, task, allow_write=False, environment_id=0, scope="actionable"
            )
            assert total_unbound == 1
            assert items_unbound[0].execution.id
            items_env, total_env = await triage_service.triage_items(
                db,
                task,
                allow_write=False,
                environment_id=int(env_id),
                scope="actionable",
            )
            assert total_env == 1
            clusters_unbound = await triage_service.triage_clusters(
                db, task, allow_write=False, environment_id=0
            )
            assert len(clusters_unbound) == 1
            assert clusters_unbound[0].total == 1
            clusters_env = await triage_service.triage_clusters(
                db, task, allow_write=False, environment_id=int(env_id)
            )
            assert len(clusters_env) == 1
            assert clusters_env[0].total == 1
            assert task_id > 0
        finally:
            await db.rollback()
