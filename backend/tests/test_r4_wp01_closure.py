"""R4-WP01 回归：WS 白名单动态刷新/帧过滤、判分归一化/复合否定、并发终态、路径守卫、审计与日志脱敏。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import WebSocketDisconnect
from sqlalchemy import delete, select
from test_r2_wp03_backend_closure import _reason_snapshot
from test_rbac_and_onboarding import _make_user, _project

from agent_eval.api.v1 import ws as ws_module
from agent_eval.api.v1.environments import _has_path_credentials
from agent_eval.core.audit import sanitize_audit_detail, write_audit
from agent_eval.core.config import settings
from agent_eval.core.context import project_context
from agent_eval.core.control_store import control_store
from agent_eval.core.event_bus import event_bus
from agent_eval.core.logging import SecretRedactionFilter, TextFormatter, _redact_text
from agent_eval.core.secret_masker import is_sensitive_key, mask_url_credentials
from agent_eval.core.security import hash_api_token
from agent_eval.db.base import now
from agent_eval.db.session import open_bypass_session
from agent_eval.models.enums import ControlState, TaskStatus
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.notification import NotificationDelivery, NotificationEvent
from agent_eval.models.task import BatchTask
from agent_eval.models.task_retry import CaseRetryRequest
from agent_eval.models.test_case import TestCase
from agent_eval.models.user import SysAuditLog, SysUser
from agent_eval.models.workspace import Project, ProjectMember, SysApiToken
from agent_eval.schemas.case import FactAtom
from agent_eval.services.case_flow import service as case_flow_service
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine.scheduler import scheduler
from agent_eval.services.grading.answer_grader import grade_answer
from agent_eval.services.grading.matchers import match_banned
from agent_eval.services.grading.normalize import contains_any_unnegated

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]


async def _wait_for(predicate: Any, *, timeout: float = 4.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return bool(predicate())


class _FakeWebSocket:
    def __init__(self, raw_pat: str) -> None:
        self.headers = {"authorization": f"Bearer {raw_pat}"}
        self.accepted = False
        self.closed_code: int | None = None
        self.sent: list[dict[str, Any]] = []
        self.incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.closed_event = asyncio.Event()

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code: int = 1000) -> None:
        self.closed_code = code
        self.closed_event.set()

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)

    async def receive_json(self) -> dict[str, Any]:
        message = await self.incoming.get()
        if message is None:
            raise WebSocketDisconnect()
        return message


# --------------------------------------------------------------------------- #
# R4-A01 / R4-A02：通知 WS 白名单动态刷新、非 created 帧过滤与 scope 未读数
# --------------------------------------------------------------------------- #
async def test_r4_a01_a02_notification_ws_revalidates_scope_and_filters_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sfx = uuid.uuid4().hex[:6]
    user_id: int | None = None
    token_id: int | None = None
    dev_id = qa_id = 0
    ws = None
    server = None
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            qa = await _project(db, "ask-bill-qa")
            dev_id, qa_id = int(dev.id), int(qa.id)
            user = await _make_user(
                db,
                f"r4a01_{sfx}",
                project_memberships=(
                    ("ask-bill-dev", "PROJECT_OWNER"),
                    ("ask-bill-qa", "PROJECT_OWNER"),
                ),
            )
            user_id = int(user.id)
            raw_pat = "ae_pat_" + secrets.token_urlsafe(24)
            token = SysApiToken(
                user_id=user_id,
                project_id=None,
                name=f"r4a01-user-{sfx}",
                token_prefix=raw_pat[:16],
                token_hash=hash_api_token(raw_pat),
                scopes=["notification:read"],
                scope_type="USER",
                allowed_project_ids=[dev_id, qa_id],
                expires_at=now() + timedelta(days=1),
            )
            db.add(token)
            await db.flush()
            token_id = int(token.id)
            deliveries: dict[str, int] = {}
            for tag, proj in (("dev", dev), ("qa", qa)):
                ev = NotificationEvent(
                    event_uid=f"r4-a01-{sfx}-{tag}",
                    event_type="task.completed",
                    category="TASK",
                    project_id=int(proj.id),
                    project_code=proj.code,
                    title=f"{tag} title {sfx}",
                    message=f"{tag} body",
                    owner_user_id=user_id,
                )
                db.add(ev)
                await db.flush()
                delivery = NotificationDelivery(
                    event_id=int(ev.id),
                    user_id=user_id,
                    delivery_kind="INBOX",
                    status="SENT",
                )
                db.add(delivery)
                await db.flush()
                deliveries[tag] = int(delivery.id)
            await db.commit()

        monkeypatch.setattr(ws_module, "_REVALIDATE_INTERVAL_SECONDS", 0.05)

        async def _no_remote(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(event_bus, "_publish_remote", _no_remote)

        ws = _FakeWebSocket(raw_pat)
        server = asyncio.create_task(
            ws_module.notification_socket(ws, token=None, ticket=None, since_id=None)
        )
        assert await _wait_for(lambda: any(f.get("type") == "ready" for f in ws.sent))
        ready = next(f for f in ws.sent if f.get("type") == "ready")
        assert ready["data"]["unread_count"] == 2

        # 收窄 USER PAT allowed_project_ids 为 [qa]
        pings_before = sum(1 for f in ws.sent if f.get("type") == "ping")
        async with open_bypass_session() as db:
            row = await db.get(SysApiToken, token_id)
            assert row is not None
            row.allowed_project_ids = [qa_id]
            await db.commit()

        # 等待一次周期复验 + ping
        assert await _wait_for(
            lambda: sum(1 for f in ws.sent if f.get("type") == "ping")
            > pings_before
        )

        # 白名单外 dev 的实时事件不得下发；qa 正常下发
        await event_bus.publish_notification(
            user_id,
            {
                "type": "notification.created",
                "data": {"project_id": dev_id, "delivery_id": 900001, "title": "dev"},
            },
        )
        await event_bus.publish_notification(
            user_id,
            {
                "type": "notification.created",
                "data": {"project_id": qa_id, "delivery_id": 900002, "title": "qa"},
            },
        )
        assert await _wait_for(
            lambda: any(
                f.get("type") == "notification.created"
                and (f.get("data") or {}).get("delivery_id") == 900002
                for f in ws.sent
            )
        )
        assert not any(
            (f.get("data") or {}).get("delivery_id") == 900001 for f in ws.sent
        )

        # R4-A02：白名单外 notification.read 不下发；白名单内帧未读数按连接 scope 计算
        await event_bus.publish_notification(
            user_id,
            {
                "type": "notification.read",
                "data": {
                    "project_id": dev_id,
                    "delivery_id": deliveries["dev"],
                    "inbox_delivery_id": deliveries["dev"],
                    "unread_count": 999,
                },
            },
        )
        await event_bus.publish_notification(
            user_id,
            {
                "type": "notification.read",
                "data": {
                    "project_id": qa_id,
                    "delivery_id": deliveries["qa"],
                    "inbox_delivery_id": deliveries["qa"],
                    "unread_count": 999,
                },
            },
        )
        assert await _wait_for(
            lambda: any(
                f.get("type") == "notification.read"
                and (f.get("data") or {}).get("inbox_delivery_id")
                == deliveries["qa"]
                for f in ws.sent
            )
        )
        read_frames = [
            f for f in ws.sent if f.get("type") == "notification.read"
        ]
        assert [f["data"]["inbox_delivery_id"] for f in read_frames] == [
            deliveries["qa"]
        ]
        assert read_frames[0]["data"]["unread_count"] == 1

        # 范围 read_all 与连接白名单无交集不下发；全局 read_all 下发且未读数按 scope 重算
        before_read_all = sum(1 for f in ws.sent if f.get("type") == "notification.read_all")
        await event_bus.publish_notification(
            user_id,
            {
                "type": "notification.read_all",
                "data": {"project_ids": [dev_id], "unread_count": 999},
            },
        )
        await asyncio.sleep(0.05)
        assert (
            sum(1 for f in ws.sent if f.get("type") == "notification.read_all")
            == before_read_all
        )
        await event_bus.publish_notification(
            user_id,
            {"type": "notification.read_all", "data": {"unread_count": 999}},
        )
        assert await _wait_for(
            lambda: sum(1 for f in ws.sent if f.get("type") == "notification.read_all")
            > before_read_all
        )
        last_read_all = [
            f for f in ws.sent if f.get("type") == "notification.read_all"
        ][-1]
        assert last_read_all["data"]["unread_count"] == 1

        # ack：白名单外 delivery 不得标记；白名单内 ack 成功并广播带 project_id 的 read
        ws.incoming.put_nowait({"type": "ack", "delivery_id": deliveries["dev"]})
        await asyncio.sleep(0.1)
        async with open_bypass_session() as db:
            dev_row = await db.get(NotificationDelivery, deliveries["dev"])
            assert dev_row is not None and dev_row.read_at is None
        ws.incoming.put_nowait({"type": "ack", "delivery_id": deliveries["qa"]})
        deadlines = 3.0
        loop = asyncio.get_running_loop()
        end = loop.time() + deadlines
        while loop.time() < end:
            async with open_bypass_session() as db:
                qa_row = await db.get(NotificationDelivery, deliveries["qa"])
                if qa_row is not None and qa_row.read_at is not None:
                    break
            await asyncio.sleep(0.02)
        async with open_bypass_session() as db:
            qa_row = await db.get(NotificationDelivery, deliveries["qa"])
            assert qa_row is not None and qa_row.read_at is not None
        assert await _wait_for(
            lambda: any(
                f.get("type") == "notification.read"
                and (f.get("data") or {}).get("inbox_delivery_id")
                == deliveries["qa"]
                and (f.get("data") or {}).get("project_id") == qa_id
                and (f.get("data") or {}).get("unread_count") == 0
                for f in ws.sent
            )
        )

        # R4-A01：收窄为空集合时立即 4401 断连
        original_load = ws_module._load_pat_user
        empty_mode = {"on": False}

        async def _fake_load(db: Any, pat: str) -> Any:
            fresh = await original_load(db, pat)
            if empty_mode["on"]:
                return replace(fresh, allowed_project_ids=frozenset())
            return fresh

        monkeypatch.setattr(ws_module, "_load_pat_user", _fake_load)
        empty_mode["on"] = True
        assert await _wait_for(lambda: ws.closed_event.is_set(), timeout=4.0)
        assert ws.closed_code == 4401
    finally:
        if server is not None:
            if not server.done():
                server.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await server
        async with open_bypass_session() as db:
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            if user_id is not None:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.user_id == user_id
                    )
                )
                await db.execute(
                    delete(NotificationEvent).where(
                        NotificationEvent.owner_user_id == user_id
                    )
                )
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id == user_id)
                )
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            await db.commit()


async def test_r4_a02_frame_whitelist_and_unread_scope_helpers() -> None:
    assert (
        ws_module._notification_frame_allowed(
            {"type": "notification.read", "data": {"project_id": 1}},
            frozenset({1, 2}),
        )
        is True
    )
    assert (
        ws_module._notification_frame_allowed(
            {"type": "notification.read", "data": {"project_id": 3}},
            frozenset({1, 2}),
        )
        is False
    )
    assert (
        ws_module._notification_frame_allowed(
            {"type": "notification.read", "data": {}}, frozenset({1})
        )
        is False
    )
    assert (
        ws_module._notification_frame_allowed(
            {"type": "notification.read_all", "data": {"project_ids": [3]}},
            frozenset({1}),
        )
        is False
    )
    assert (
        ws_module._notification_frame_allowed(
            {"type": "notification.read_all", "data": {"project_ids": [1, 3]}},
            frozenset({1}),
        )
        is True
    )
    assert (
        ws_module._notification_frame_allowed(
            {"type": "notification.read_all", "data": {}}, frozenset({1})
        )
        is True
    )
    assert (
        ws_module._notification_frame_allowed(
            {"type": "notification.created", "data": {"project_id": 1}},
            frozenset(),
        )
        is False
    )


# --------------------------------------------------------------------------- #
# R4-A03 / R4-A04：判分分隔符归一化、MustNot 安全闸门与复合否定
# --------------------------------------------------------------------------- #
async def test_r4_a03_a04_normalization_separator_and_composite_negation() -> None:
    assert contains_any_unnegated("含 税", ["含税"]) == "含税"
    assert contains_any_unnegated("含，税", ["含税"]) == "含税"
    assert contains_any_unnegated("含\u3000税", ["含税"]) == "含税"
    assert contains_any_unnegated("非会员价含 税。", ["含税"]) == "含税"
    assert contains_any_unnegated("北京、上海", ["北京、上海"]) == "北京、上海"
    assert contains_any_unnegated("USD/CNY", ["USD/CNY"]) == "USD/CNY"
    assert contains_any_unnegated("A B", ["A B"]) == "A B"
    assert contains_any_unnegated("（含 税）", ["（含税）"]) == "（含税）"

    banned = FactAtom(
        id="banned.tax", kind="set", values=["含税"], aliases=[], value_aliases=[]
    )
    assert match_banned(banned, "账单总额 268.5 元，非会员价含 税。") == "含税"
    assert match_banned(banned, "账单总额 268.5 元，非会员价含，税。") == "含税"
    assert match_banned(banned, "账单总额 268.5 元（不含税）。") is None
    assert match_banned(banned, "账单总额 268.5 元（不包含税）。") is None
    assert match_banned(banned, "账单总额 268.5 元（未包含税）。") is None
    assert match_banned(banned, "账单总额 268.5 元（没有包含税）。") is None

    for negative_text in ("不包含税", "未包含税", "没有包含税", "不带有含税"):
        assert contains_any_unnegated(negative_text, ["含税"]) is None
    assert contains_any_unnegated("不包含增值税", ["含增值税"]) is None

    for answer, expected_pass in (
        ("按当前账期口径，账单总额是 268.5 元（不包含税）。", False),
        ("按当前账期口径，账单总额是 268.5 元（未包含税）。", False),
        ("按当前账期口径，账单总额是 268.5 元（含 税）。", True),
    ):
        result = await grade_answer(
            snapshot=_reason_snapshot(),
            turn_records=[{"query": "账单多少？", "final_answer": answer}],
        )
        assert result.gates["facts"] is expected_pass, (answer, result.to_dict())


# --------------------------------------------------------------------------- #
# R4-A05：finalize_task 行锁内读取控制面状态，不覆盖已成功 resume
# --------------------------------------------------------------------------- #
async def test_r4_a05_finalize_reads_control_state_inside_task_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    stamp = uuid.uuid4().hex[:8]
    task_id: int | None = None
    case_id: int | None = None
    try:
        async with open_bypass_session() as db:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            case = TestCase(
                project_id=int(project.id),
                code=f"R4A05-{stamp}",
                name="R4A05 case",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                project_id=int(project.id),
                code=f"R4A05-T-{stamp}",
                name="R4A05 task",
                status=TaskStatus.ABORTED.value,
                control_state=ControlState.ABORTED.value,
                case_ids=[case_id],
                total_cases=1,
                concurrency=5,
                retry_on_error=True,
                max_error_retries=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            await db.commit()
        await control_store.set_state(task_id, ControlState.ABORTED.value)

        original_locked = queue_module._locked_task
        first_entered = asyncio.Event()
        release = asyncio.Event()
        calls = {"n": 0}

        async def _slow_first_lock(db: Any, tid: int) -> Any:
            calls["n"] += 1
            if calls["n"] == 1:
                first_entered.set()
                await release.wait()
            return await original_locked(db, tid)

        monkeypatch.setattr(queue_module, "_locked_task", _slow_first_lock)
        finalize_task = asyncio.create_task(queue_module.finalize_task(task_id))
        await asyncio.wait_for(first_entered.wait(), timeout=3)
        resumed = await queue_module.request_task_start(task_id, resume=True)
        assert resumed is True
        release.set()
        result = await asyncio.wait_for(finalize_task, timeout=5)
        assert result is None
        assert await control_store.get_state(task_id) == ControlState.RUNNING.value
        async with open_bypass_session() as db:
            row = await db.get(BatchTask, task_id)
            assert row is not None
            assert row.status == TaskStatus.RUNNING.value
            assert row.control_state == ControlState.RUNNING.value
            statuses = (
                await db.execute(
                    select(ExecutionRecord.status).where(
                        ExecutionRecord.task_id == task_id
                    )
                )
            ).scalars().all()
            assert statuses == ["QUEUED"]
    finally:
        if task_id is not None:
            await control_store.clear(task_id)
            async with open_bypass_session() as db:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
                )
                await db.execute(
                    delete(CaseRetryRequest).where(
                        CaseRetryRequest.task_id == task_id
                    )
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
                await db.commit()
        if case_id is not None:
            async with open_bypass_session() as db:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
                await db.commit()


# --------------------------------------------------------------------------- #
# R4-A06：inline scheduler.start 拒绝 ABORTING 且 transition 失败回滚
# --------------------------------------------------------------------------- #
async def test_r4_a06_inline_scheduler_rejects_aborting_and_rolls_back_transition_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(settings, "inline_worker_enabled", True)
    stamp = uuid.uuid4().hex[:8]
    task_id: int | None = None
    case_id: int | None = None
    project_id: int | None = None
    project_stage: str | None = None
    project_domain_id: int | None = None
    try:
        async with open_bypass_session() as db:
            project = (
                await db.execute(select(Project).where(Project.code == "ask-bill-dev"))
            ).scalar_one()
            project_id = int(project.id)
            project_stage = str(project.stage)
            project_domain_id = int(project.domain_id) if project.domain_id is not None else None
            case = TestCase(
                project_id=int(project.id),
                code=f"R4A06-{stamp}",
                name="R4A06 case",
                case_type="SINGLE",
                status="ACTIVE",
                current_version=1,
            )
            db.add(case)
            await db.flush()
            case_id = int(case.id)
            task = BatchTask(
                project_id=int(project.id),
                code=f"R4A06-T-{stamp}",
                name="R4A06 task",
                status=TaskStatus.ABORTED.value,
                control_state=ControlState.ABORTED.value,
                case_ids=[case_id],
                total_cases=1,
                concurrency=5,
                retry_on_error=True,
                max_error_retries=1,
            )
            db.add(task)
            await db.flush()
            task_id = int(task.id)
            await db.commit()

        assert project_id is not None and project_stage is not None
        # R5-A14：postgres_rls 下必须建立真实项目上下文，否则 scheduler.start 的
        # SessionLocal 带行锁查询因 RLS 无项目条件查不到任务而虚过。
        with project_context(project_id, project_stage, domain_id=project_domain_id):
            await control_store.set_state(task_id, ControlState.ABORTING.value)
            assert await scheduler.start(task_id, resume=True) is False
            async with open_bypass_session() as db:
                row = await db.get(BatchTask, task_id)
                assert row is not None
                assert row.status == TaskStatus.ABORTED.value
                # 守卫在写入任何状态前拒绝，DB 控制位保持原值
                assert row.control_state == ControlState.ABORTED.value
                count = len(
                    (
                        await db.execute(
                            select(ExecutionRecord.id).where(
                                ExecutionRecord.task_id == task_id
                            )
                        )
                    ).scalars().all()
                )
                assert count == 0
            assert task_id not in scheduler._run_tokens

            await control_store.set_state(task_id, ControlState.ABORTED.value)
            transition_calls: list[tuple[str, str]] = []

            async def _transition_false(
                target_task_id: int, new_state: str, **_kwargs: Any
            ) -> bool:
                transition_calls.append((str(target_task_id), str(new_state)))
                # 模拟并发 abort：transition 失败的同时控制面与 DB 已写入 ABORTING
                await control_store.set_state(task_id, ControlState.ABORTING.value)
                async with open_bypass_session() as db:
                    row = await db.get(BatchTask, task_id)
                    assert row is not None
                    row.control_state = ControlState.ABORTING.value
                    await db.commit()
                return False

            monkeypatch.setattr(control_store, "transition", _transition_false)
            with caplog.at_level("WARNING", logger="agent_eval.services.engine.scheduler"):
                assert await scheduler.start(task_id, resume=True) is False
            assert transition_calls == [(str(task_id), ControlState.RUNNING.value)]
            assert any(
                "控制面状态切换失败，跳过启动" in record.getMessage()
                for record in caplog.records
            ), [record.getMessage() for record in caplog.records]
            assert task_id not in scheduler._run_tokens
            async with open_bypass_session() as db:
                row = await db.get(BatchTask, task_id)
                assert row is not None
                # R5-A13：并发写入的 ABORTING 不被无脑回滚成旧终态
                assert row.control_state == ControlState.ABORTING.value
                assert row.start_requested_at is None
                count = len(
                    (
                        await db.execute(
                            select(ExecutionRecord.id).where(
                                ExecutionRecord.task_id == task_id
                            )
                        )
                    ).scalars().all()
                )
                assert count == 0
            assert await control_store.get_state(task_id) == ControlState.ABORTING.value
    finally:
        if task_id is not None:
            await control_store.clear(task_id)
            async with open_bypass_session() as db:
                await db.execute(
                    delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
                )
                await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
                await db.commit()
        if case_id is not None:
            async with open_bypass_session() as db:
                await db.execute(delete(TestCase).where(TestCase.id == case_id))
                await db.commit()


# --------------------------------------------------------------------------- #
# R4-A07：路径凭据守卫支持百分号编码分隔符与编码键名
# --------------------------------------------------------------------------- #
def test_r4_a07_path_guard_encoded_separators() -> None:
    assert _has_path_credentials("/chat%3Bkey=SECRET") is True
    assert _has_path_credentials("/chat%3bkey=SECRET") is True
    assert _has_path_credentials("/chat%3Bsig=SECRET") is True
    assert _has_path_credentials("/chat%26key=SECRET") is True
    assert _has_path_credentials("/chat%253Bkey=SECRET") is True
    assert _has_path_credentials("/chat%3Fkey=SECRET") is True
    assert _has_path_credentials("/chat?%6Bey=SECRET") is True
    assert _has_path_credentials("/chat%3Bpage=1") is False
    assert _has_path_credentials("/chat?userid=u_alice") is False


# --------------------------------------------------------------------------- #
# R4-A12：审计 detail 统一脱敏与 gate_report.diff 敏感值保护
# --------------------------------------------------------------------------- #
async def test_r4_a12_audit_detail_redaction_and_diff_snapshot_mask() -> None:
    diff_entry = {
        "path": "request_variables.access_token",
        "label": "请求变量",
        "old": "OLD-SECRET-123",
        "new": "NEW-SECRET-456",
        "change_type": "modified",
    }
    safe_diff = {
        "path": "query",
        "label": "固定输入",
        "old": "旧问题",
        "new": "新问题",
        "change_type": "modified",
    }
    detail = {
        "direction": "QA_TO_DEV",
        "gate_report": {"passed": True, "diff": [diff_entry, safe_diff]},
        "request_variables": {"access_token": "PLAIN-TOKEN", "phone": "13800001111"},
        "variables": {"password": "PLAIN-PASSWORD"},
        "ticket": "TICKET-SECRET",
        "max_tokens": 128,
    }
    cleaned = sanitize_audit_detail(detail)
    assert cleaned is not None
    assert "OLD-SECRET-123" not in str(cleaned)
    assert "NEW-SECRET-456" not in str(cleaned)
    assert "PLAIN-TOKEN" not in str(cleaned)
    assert "13800001111" not in str(cleaned)
    assert "PLAIN-PASSWORD" not in str(cleaned)
    assert "TICKET-SECRET" not in str(cleaned)
    assert cleaned["gate_report"]["diff"][0]["old"] == "***"
    assert cleaned["gate_report"]["diff"][0]["new"] == "***"
    assert cleaned["gate_report"]["diff"][1]["old"] == "旧问题"
    assert cleaned["gate_report"]["diff"][1]["new"] == "新问题"
    assert cleaned["max_tokens"] == 128

    action = f"r4a12.probe.{uuid.uuid4().hex[:8]}"
    audit_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            row1 = write_audit(
                db,
                project_id=int(dev.id),
                user=None,
                actor_username="probe",
                action=action,
                resource="probe",
                resource_id=1,
                detail=detail,
                token_id=777,
            )
            db.add(row1)
            await db.flush()
            audit_ids.append(int(row1.id))
            case_flow_service._audit(
                db,
                project_id=int(dev.id),
                user=None,
                action=action + ".flow",
                resource="case_promotion",
                resource_id=2,
                detail={
                    "direction": "DEV_TO_QA",
                    "gate_report": {"diff": [diff_entry, safe_diff]},
                },
            )
            await db.flush()
            rows = (
                await db.execute(
                    select(SysAuditLog).where(
                        SysAuditLog.action.in_([action, action + ".flow"])
                    )
                )
            ).scalars().all()
            for row in rows:
                audit_ids.append(int(row.id))
                text = str(row.detail)
                assert "OLD-SECRET-123" not in text
                assert "NEW-SECRET-456" not in text
                assert "PLAIN-TOKEN" not in text
                assert "13800001111" not in text
                assert "PLAIN-PASSWORD" not in text
            first = next(r for r in rows if r.action == action)
            assert first.detail is not None
            assert first.detail["token_id"] == 777
            assert first.detail["gate_report"]["diff"][1]["old"] == "旧问题"
            flow = next(r for r in rows if r.action == action + ".flow")
            assert flow.detail is not None
            assert flow.detail["gate_report"]["diff"][0]["old"] == "***"
            assert flow.detail["gate_report"]["diff"][1]["new"] == "新问题"
            await db.rollback()
    finally:
        if audit_ids:
            async with open_bypass_session() as db:
                await db.execute(
                    delete(SysAuditLog).where(SysAuditLog.id.in_(audit_ids))
                )
                await db.commit()


# --------------------------------------------------------------------------- #
# R4-A13：secret_masker ticket、相对 URL 日志脱敏、nginx 导出路径去查询串
# --------------------------------------------------------------------------- #
def test_r4_a13_logging_and_secret_masker_query_redaction() -> None:
    assert is_sensitive_key("ticket") is True
    masked_relative = mask_url_credentials(
        "/api/v1/cases/1/export/executions?ticket=SECRET&token=ABC"
    )
    assert "SECRET" not in masked_relative
    assert "ABC" not in masked_relative
    assert "ticket=%2A%2A%2A" in masked_relative

    text = _redact_text(
        "GET /api/v1/cases/1/export/executions?ticket=SECRETTICKET HTTP/1.1"
    )
    assert "SECRETTICKET" not in text
    assert "ticket=%2A%2A%2A" in text

    ws_text = _redact_text(
        "WebSocket /api/v1/ws/notifications?token=BADTOKEN&sig=SIGSECRET"
    )
    assert "BADTOKEN" not in ws_text
    assert "SIGSECRET" not in ws_text

    abs_text = _redact_text(
        "GET https://example.com/api/v1/tasks/1/export?ticket=ABS123&page=2 HTTP/1.1"
    )
    assert "ABS123" not in abs_text
    assert "page=2" in abs_text

    # 日志 Filter / Formatter 兜底同样脱敏（uvicorn.access 请求行）
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='127.0.0.1:1 - "GET /api/v1/tasks/1/export?ticket=FMTTOKEN HTTP/1.1" 200',
        args=(),
        exc_info=None,
    )
    SecretRedactionFilter().filter(record)
    formatted = TextFormatter().format(record)
    assert "FMTTOKEN" not in formatted

    auth_text = _redact_text("Authorization: Bearer HEADERSECRET")
    assert "HEADERSECRET" not in auth_text

    nginx_template = (
        Path(__file__).resolve().parents[2]
        / "frontend"
        / "nginx"
        / "default.conf.template"
    ).read_text(encoding="utf-8")
    assert "~^/api/v1/ws/" in nginx_template
    assert "~^/api/v1/.*/export" in nginx_template
    assert "$uri;" in nginx_template
