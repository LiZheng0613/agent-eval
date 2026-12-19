"""Stage-2 收口高价值回归：低权限 FORCE RLS bypass 复位 + 多租户 PAT 全矩阵 + 真实双连接 PG 并发。

覆盖：
- _lock_pending_asset_approvals / complete_pending_asset_approvals 在低权限
  agenteval_app + FORCE RLS 下的受控 bypass 落库、异常复位与跨项目/跨域不可见；
- USER / PROJECT / GLOBAL PAT 通知、/workspaces/my、下载票据、WS、批量域角色脱敏矩阵，
  以及成员降权/角色禁用后的实时吊销与旧令牌 API/WS 拒绝；
- NEW-01、A1-06/R1-04、R2-03、A3-06/R1-08/R1-09 两条独立 AsyncSession/连接并发。
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import WebSocketDisconnect
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from test_rbac_and_onboarding import (
    _admin_headers,
    _domain,
    _make_user,
    _project,
    _role,
)

from agent_eval.api.v1 import candidates as candidates_api
from agent_eval.api.v1 import workspaces as workspaces_api
from agent_eval.api.v1 import ws as ws_module
from agent_eval.api.v1.workspaces import MemberUpdate, update_member
from agent_eval.core.config import settings
from agent_eval.core.context import (
    CurrentUser,
    current_domain_id_var,
    current_project_id_var,
    project_context,
    rls_bypass_var,
)
from agent_eval.core.control_store import control_store
from agent_eval.core.event_bus import event_bus
from agent_eval.core.exceptions import ConflictError, NotFoundError
from agent_eval.core.permissions import ALL_PERMISSION_CODES, PLATFORM_PERMISSION_CODES
from agent_eval.core.security import decode_access_token, hash_api_token
from agent_eval.db.base import now as db_now
from agent_eval.db.session import (
    SessionLocal,
    engine,
    open_bypass_session,
    temporary_bypass_rls,
)
from agent_eval.main import app
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import CaseCandidate
from agent_eval.models.execution import ExecutionRecord
from agent_eval.models.notification import NotificationDelivery, NotificationEvent
from agent_eval.models.task import BatchTask
from agent_eval.models.test_case import TestCase as CaseModel
from agent_eval.models.user import (
    SysAuditLog,
    SysPermission,
    SysRole,
    SysUser,
    sys_role_permission,
    sys_user_role,
)
from agent_eval.models.workspace import (
    AgentDomain,
    DomainMember,
    Project,
    ProjectInvite,
    ProjectMember,
    SysApiToken,
)
from agent_eval.schemas.ops import CandidateUpdate
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.asset_collaboration import (
    _lock_pending_asset_approvals,
    complete_pending_asset_approvals,
)
from agent_eval.services.auth import service as auth_service
from agent_eval.services.case_flow import service as case_flow_service
from agent_eval.services.engine import queue as queue_module
from agent_eval.services.engine import scheduler as scheduler_module
from agent_eval.services.engine.scheduler import scheduler
from agent_eval.services.workspaces import onboarding as onboarding_service

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_rls]

BASE = "http://t/api/v1"
PASSWORD = "Str0ng-Passw0rd!"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)


async def _max_audit_id() -> int:
    async with open_bypass_session() as db:
        return int((await db.scalar(select(func.max(SysAuditLog.id)))) or 0)


async def _purge_audits_after(max_id: int) -> None:
    async with open_bypass_session() as db:
        await db.execute(delete(SysAuditLog).where(SysAuditLog.id > int(max_id)))
        await db.commit()


async def _purge_users(user_ids: list[int]) -> None:
    ids = [int(item) for item in user_ids if item is not None]
    if not ids:
        return
    async with open_bypass_session() as db:
        await db.execute(delete(SysApiToken).where(SysApiToken.user_id.in_(ids)))
        await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(ids)))
        await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(ids)))
        await db.execute(delete(sys_user_role).where(sys_user_role.c.user_id.in_(ids)))
        await db.execute(delete(SysUser).where(SysUser.id.in_(ids)))
        await db.commit()


async def _admin_actor() -> CurrentUser:
    async with open_bypass_session() as db:
        row = (
            await db.execute(
                select(SysUser.id, SysUser.username).where(
                    SysUser.username == settings.admin_username
                )
            )
        ).one()
    return CurrentUser(
        id=int(row[0]),
        username=str(row[1]),
        display_name="管理员",
        roles=frozenset({"SYSTEM_ADMIN"}),
        permissions=frozenset(ALL_PERMISSION_CODES),
        platform_permissions=frozenset(PLATFORM_PERMISSION_CODES),
        is_admin=True,
    )


def _global_actor() -> CurrentUser:
    return CurrentUser(
        id=1,
        username="global-domain-admin",
        display_name="全局令牌管理员",
        roles=frozenset(),
        permissions=frozenset({"project:members:manage", "domain:manage"}),
        is_admin=True,
        is_pat=True,
        is_global_admin_token=True,
        token_scope_type="GLOBAL",
        token_scopes=frozenset({"project:members:manage", "domain:manage"}),
    )


async def _create_notifications(
    db: Any,
    *,
    user_id: int,
    sfx: str,
    projects: list[tuple[str, Project]],
) -> dict[str, int]:
    deliveries: dict[str, int] = {}
    for tag, project in projects:
        event = NotificationEvent(
            event_uid=f"stage2-{sfx}-{tag}",
            event_type="task.completed",
            category="TASK",
            project_id=int(project.id),
            project_code=project.code,
            title=f"{tag} title {sfx}",
            message=f"{tag} body",
            owner_user_id=user_id,
        )
        db.add(event)
        await db.flush()
        delivery = NotificationDelivery(
            event_id=int(event.id),
            user_id=user_id,
            delivery_kind="INBOX",
            status="SENT",
        )
        db.add(delivery)
        await db.flush()
        deliveries[tag] = int(delivery.id)
    return deliveries


async def _create_task(db: Any, *, project_id: int, code: str, name: str) -> int:
    task = BatchTask(
        project_id=project_id,
        code=code,
        name=name,
        status="COMPLETED",
        task_role="RUN",
        control_state="FINISHED",
        case_ids=[],
        total_cases=0,
        concurrency=1,
    )
    db.add(task)
    await db.flush()
    return int(task.id)


def _bearer(raw_token: str, project_id: int | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {raw_token}"}
    if project_id is not None:
        headers["X-Project-Id"] = str(int(project_id))
    return headers


class _FakeWebSocket:
    def __init__(self, raw_pat: str) -> None:
        self.headers = {"authorization": f"Bearer {raw_pat}"}
        self.accepted = False
        self.closed_code: int | None = None
        self.sent: list[dict[str, Any]] = []
        self.incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def accept(self) -> None:
        self.accepted = True

    async def close(self, code: int = 1000) -> None:
        self.closed_code = code

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)

    async def receive_json(self) -> dict[str, Any]:
        message = await self.incoming.get()
        if message is None:
            raise WebSocketDisconnect()
        return message


async def _wait_for(predicate: Any, *, timeout: float = 4.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return bool(predicate())


# --------------------------------------------------------------------------- #
# 1. 低权限 agenteval_app + FORCE RLS：跨阶段资产审批自动完结与 bypass 复位
# --------------------------------------------------------------------------- #
async def test_rls_asset_approval_bypass_persists_audit_and_resets() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    approval_id: int | None = None
    decoy_id: int | None = None
    try:
        async with engine.connect() as conn:
            role_row = (
                await conn.execute(
                    text(
                        "SELECT current_user, rolsuper, rolbypassrls "
                        "FROM pg_roles WHERE rolname = current_user"
                    )
                )
            ).first()
            rls_row = (
                await conn.execute(
                    text(
                        "SELECT relrowsecurity, relforcerowsecurity "
                        "FROM pg_class WHERE relname = 'approval_request'"
                    )
                )
            ).first()
            await conn.rollback()
        from sqlalchemy.engine import make_url

        assert role_row is not None
        assert role_row[0] == make_url(settings.sync_database_url).username
        assert role_row[1] is False and role_row[2] is False
        assert rls_row is not None and tuple(rls_row) == (True, True)

        reviewer_row: tuple[int, str]
        async with open_bypass_session() as db:
            bill = await _domain(db, "ask-bill")
            bill_dev = await _project(db, "ask-bill-dev")
            plan = await _domain(db, "ask-plan")
            plan_dev = await _project(db, "ask-plan-dev")
            cause = await _domain(db, "ask-cause")
            cause_dev = await _project(db, "ask-cause-dev")
            reviewer_row = (
                await db.execute(
                    select(SysUser.id, SysUser.username).where(
                        SysUser.username == settings.admin_username
                    )
                )
            ).one()
            resource_id = 880_000 + int(sfx[:4], 16)
            approval = ApprovalRequest(
                kind="ASSET_PUBLISH",
                category="ASSET",
                status="PENDING",
                target_scope="PROJECT",
                source_domain_id=plan.id,
                source_project_id=plan_dev.id,
                target_domain_id=plan.id,
                target_project_id=plan_dev.id,
                resource_type="prompt_template",
                resource_id=resource_id,
                title=f"跨阶段资产直办 {sfx}",
                summary="pending asset approval",
                requested_by_name="requester",
                detail_json={"changelog": f"stage2-{sfx}"},
            )
            decoy = ApprovalRequest(
                kind="ASSET_PUBLISH",
                category="ASSET",
                status="PENDING",
                target_scope="PROJECT",
                source_domain_id=cause.id,
                source_project_id=cause_dev.id,
                target_domain_id=cause.id,
                target_project_id=cause_dev.id,
                resource_type="prompt_template",
                resource_id=resource_id,
                title=f"跨域干扰审批 {sfx}",
                summary="decoy",
                requested_by_name="requester",
            )
            db.add_all([approval, decoy])
            await db.flush()
            approval_id, decoy_id = int(approval.id), int(decoy.id)
            ids = {
                "bill_dev": int(bill_dev.id),
                "bill_domain": int(bill.id),
                "plan_domain": int(plan.id),
                "resource_id": resource_id,
            }
            await db.commit()

        reviewer = CurrentUser(
            id=int(reviewer_row[0]),
            username=str(reviewer_row[1]),
            display_name="reviewer",
            roles=frozenset({"SYSTEM_ADMIN"}),
            permissions=frozenset(ALL_PERMISSION_CODES),
            is_admin=True,
        )

        # 普通项目上下文（bill-dev）下，RLS 必须看不到跨项目/跨域的审批行。
        with project_context(
            ids["bill_dev"], "DEV", domain_id=ids["bill_domain"], bypass_rls=False
        ):
            async with SessionLocal() as scoped:
                hidden_count = await scoped.scalar(
                    select(func.count())
                    .select_from(ApprovalRequest)
                    .where(ApprovalRequest.id.in_([approval_id, decoy_id]))
                )
                assert int(hidden_count or 0) == 0

                # _lock_pending_asset_approvals 仅在受控短作用域 bypass 内可见并可锁。
                async with temporary_bypass_rls(scoped):
                    locked = await _lock_pending_asset_approvals(
                        scoped,
                        kind="ASSET_PUBLISH",
                        resource_type="prompt_template",
                        resource_id=ids["resource_id"],
                        target_domain_id=ids["plan_domain"],
                    )
                    assert [int(row.id) for row in locked] == [approval_id]
                    assert rls_bypass_var.get() is True
                    assert (
                        await scoped.scalar(
                            text("SELECT current_setting('app.bypass_rls', true)")
                        )
                        == "on"
                    )
                assert rls_bypass_var.get() is False
                assert (
                    await scoped.scalar(
                        text("SELECT current_setting('app.bypass_rls', true)")
                    )
                    == "off"
                )
                assert current_project_id_var.get() == ids["bill_dev"]
                assert current_domain_id_var.get() == ids["bill_domain"]
                assert int(
                    await scoped.scalar(
                        select(func.count())
                        .select_from(ApprovalRequest)
                        .where(ApprovalRequest.id.in_([approval_id, decoy_id]))
                    )
                    or 0
                ) == 0

                # complete_pending_asset_approvals 在 bypass 内更新审批 + 写审计并 flush。
                completed = await complete_pending_asset_approvals(
                    scoped,
                    kind="ASSET_PUBLISH",
                    resource_type="prompt_template",
                    resource_id=ids["resource_id"],
                    reviewer=reviewer,
                    result_resource_id=990_001,
                    target_domain_id=ids["plan_domain"],
                )
                assert [int(row.id) for row in completed] == [approval_id]
                assert completed[0].status == "APPROVED"
                assert rls_bypass_var.get() is False
                assert (
                    await scoped.scalar(
                        text("SELECT current_setting('app.bypass_rls', true)")
                    )
                    == "off"
                )
                # 退出 bypass 后普通查询立即恢复隔离，绝不看到跨项目/跨域审批。
                assert int(
                    await scoped.scalar(
                        select(func.count())
                        .select_from(ApprovalRequest)
                        .where(ApprovalRequest.id.in_([approval_id, decoy_id]))
                    )
                    or 0
                ) == 0
                await scoped.commit()

        # 落库校验：仅目标审批自动完结并写入审计；跨域 decoy 保持 PENDING。
        async with open_bypass_session() as db:
            persisted = await db.get(ApprovalRequest, approval_id)
            decoy = await db.get(ApprovalRequest, decoy_id)
            assert persisted is not None and decoy is not None
            assert persisted.status == "APPROVED"
            assert persisted.reviewer_id == reviewer.id
            assert persisted.reviewer_name == reviewer.username
            assert persisted.result_resource_id == 990_001
            assert persisted.review_comment == "持权者已直接执行，审批单自动完结"
            assert persisted.reviewed_at is not None and persisted.last_error is None
            assert decoy.status == "PENDING" and decoy.reviewed_at is None
            audits = (
                await db.execute(
                    select(SysAuditLog).where(
                        SysAuditLog.id > max_audit,
                        SysAuditLog.action == "approval.approved",
                        SysAuditLog.resource_id == str(approval_id),
                    )
                )
            ).scalars().all()
            assert audits
            audit_detail = audits[-1].detail or {}
            assert audit_detail.get("auto_completed_by_direct_action") is True
            assert audit_detail.get("result_resource_id") == 990_001
            assert audits[-1].project_id == persisted.target_project_id

        # 异常路径（业务异常 + DB 异常）退出 bypass 后严格复位且不泄漏。
        with project_context(
            ids["bill_dev"], "DEV", domain_id=ids["bill_domain"], bypass_rls=False
        ):
            async with SessionLocal() as scoped2:
                with pytest.raises(RuntimeError, match="boom"):
                    async with temporary_bypass_rls(scoped2):
                        assert rls_bypass_var.get() is True
                        assert int(
                            await scoped2.scalar(
                                select(func.count())
                                .select_from(ApprovalRequest)
                                .where(ApprovalRequest.id == approval_id)
                            )
                            or 0
                        ) == 1
                        raise RuntimeError("boom")
                assert rls_bypass_var.get() is False
                assert current_project_id_var.get() == ids["bill_dev"]
                assert current_domain_id_var.get() == ids["bill_domain"]
                assert (
                    await scoped2.scalar(
                        text("SELECT current_setting('app.bypass_rls', true)")
                    )
                    == "off"
                )
                assert int(
                    await scoped2.scalar(
                        select(func.count())
                        .select_from(ApprovalRequest)
                        .where(ApprovalRequest.id == approval_id)
                    )
                    or 0
                ) == 0

                with pytest.raises(DBAPIError):
                    async with temporary_bypass_rls(scoped2):
                        await scoped2.execute(text("SELECT 1 / 0"))
                assert rls_bypass_var.get() is False
                await scoped2.rollback()
                assert (
                    await scoped2.scalar(
                        text("SELECT current_setting('app.bypass_rls', true)")
                    )
                    == "off"
                )
                assert int(
                    await scoped2.scalar(
                        select(func.count())
                        .select_from(ApprovalRequest)
                        .where(ApprovalRequest.id == approval_id)
                    )
                    or 0
                ) == 0
    finally:
        async with open_bypass_session() as db:
            ids_to_delete = [item for item in (approval_id, decoy_id) if item is not None]
            if ids_to_delete:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(ids_to_delete))
                )
                await db.commit()
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# 2. 多租户 PAT 范围全矩阵（低权限 PG RLS）
# --------------------------------------------------------------------------- #
async def test_a1_03_user_pat_matrix_rest_ws_workspaces_and_download_ticket() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    token_id: int | None = None
    projects_info: dict[str, int] = {}
    event_ids: list[int] = []
    delivery_ids: list[int] = []
    task_ids: list[int] = []
    ws: _FakeWebSocket | None = None
    server: asyncio.Task[Any] | None = None
    try:
        async with open_bypass_session() as db:
            a = await _project(db, "ask-bill-dev")
            b = await _project(db, "ask-bill-qa")
            c = await _project(db, "ask-cause-dev")
            projects_info = {
                "a": int(a.id),
                "b": int(b.id),
                "c": int(c.id),
                "a_code": a.code,
                "b_code": b.code,
                "c_code": c.code,
            }
            user = await _make_user(
                db,
                f"stage2_user_pat_{sfx}",
                project_memberships=(
                    ("ask-bill-dev", "PROJECT_OWNER"),
                    ("ask-bill-qa", "PROJECT_OWNER"),
                    ("ask-cause-dev", "PROJECT_RUNNER"),
                ),
            )
            user_id = int(user.id)
            raw_pat = "ae_pat_" + secrets.token_urlsafe(24)
            token = SysApiToken(
                user_id=user_id,
                project_id=None,
                name=f"stage2-user-{sfx}",
                token_prefix=raw_pat[:16],
                token_hash=hash_api_token(raw_pat),
                scopes=["notification:read", "case:read", "task:read", "task:export"],
                scope_type="USER",
                allowed_project_ids=[projects_info["a"], projects_info["b"]],
                expires_at=db_now() + timedelta(days=1),
            )
            db.add(token)
            await db.flush()
            token_id = int(token.id)
            deliveries = await _create_notifications(
                db,
                user_id=user_id,
                sfx=sfx,
                projects=[("a", a), ("b", b), ("c", c)],
            )
            delivery_ids = list(deliveries.values())
            tasks: dict[str, int] = {}
            for tag, project in (("a", a), ("b", b)):
                task_id = await _create_task(
                    db,
                    project_id=int(project.id),
                    code=f"STAGE2-UPAT-{tag.upper()}-{sfx}",
                    name=f"USER PAT task {tag} {sfx}",
                )
                task_ids.append(task_id)
                tasks[tag] = task_id
            await db.commit()
        assert user_id is not None and token_id is not None
        headers = _bearer(raw_pat, projects_info["a"])

        # WS 真实鉴权：白名单 [A,B] 可见，C 永不补推/实时下发。
        async def _no_remote(*_args: Any, **_kwargs: Any) -> None:
            return None

        original_publish_remote = event_bus._publish_remote
        event_bus._publish_remote = _no_remote  # type: ignore[assignment]
        try:
            ws = _FakeWebSocket(raw_pat)
            server = asyncio.create_task(
                ws_module.notification_socket(ws, token=None, ticket=None, since_id=0)
            )
            assert await _wait_for(lambda: any(f.get("type") == "ready" for f in ws.sent))
            ready = next(f for f in ws.sent if f.get("type") == "ready")
            assert ready["data"]["unread_count"] == 2
            replay_frames = [
                f for f in ws.sent if f.get("type") == "notification.created"
            ]
            replay_projects = {
                (f.get("data") or {}).get("project_id") for f in replay_frames
            }
            assert replay_projects == {projects_info["a"], projects_info["b"]}
            assert projects_info["c"] not in replay_projects
            assert {int(f["data"]["inbox_delivery_id"]) for f in replay_frames} == {
                deliveries["a"],
                deliveries["b"],
            }

            # 实时帧：C 被过滤，B 正常下发。
            await event_bus.publish_notification(
                user_id,
                {
                    "type": "notification.created",
                    "data": {
                        "project_id": projects_info["c"],
                        "delivery_id": deliveries["c"],
                        "title": "c live",
                    },
                },
            )
            await event_bus.publish_notification(
                user_id,
                {
                    "type": "notification.created",
                    "data": {
                        "project_id": projects_info["b"],
                        "delivery_id": deliveries["b"],
                        "title": "b live",
                    },
                },
            )
            assert await _wait_for(
                lambda: any(
                    (f.get("data") or {}).get("title") == "b live"
                    for f in ws.sent
                    if f.get("type") == "notification.created"
                )
            )
            assert not any(
                (f.get("data") or {}).get("title") == "c live" for f in ws.sent
            )

            # WS ack：白名单外 C 不标记；白名单内 B 标记成功。
            ws.incoming.put_nowait({"type": "ack", "delivery_id": deliveries["c"]})
            await asyncio.sleep(0.05)
            ws.incoming.put_nowait({"type": "ack", "delivery_id": deliveries["a"]})
            assert await _wait_for(
                lambda: sum(
                    1 for f in ws.sent if f.get("type") == "notification.read"
                )
                >= 1
            )
            async with open_bypass_session() as db:
                c_delivery = await db.get(NotificationDelivery, deliveries["c"])
                a_delivery = await db.get(NotificationDelivery, deliveries["a"])
                assert c_delivery is not None and c_delivery.read_at is None
                assert a_delivery is not None and a_delivery.read_at is not None
            ws.incoming.put_nowait(None)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(server, timeout=2.0)
            ws = None
            server = None
        finally:
            if server is not None and not server.done():
                server.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await server
            event_bus._publish_remote = original_publish_remote  # type: ignore[assignment]

        # 重置 B/C 未读，用于 REST 矩阵验证。
        async with open_bypass_session() as db:
            for delivery in (
                await db.execute(
                    select(NotificationDelivery).where(
                        NotificationDelivery.id.in_(delivery_ids)
                    )
                )
            ).scalars().all():
                delivery.read_at = None
            await db.commit()

        async with _client() as client:
            inbox = await client.get("/notifications", headers=headers)
            assert inbox.status_code == 200, inbox.text
            body = inbox.json()
            assert body["total"] == 2
            assert body["unread_count"] == 2
            assert {item["project_id"] for item in body["items"]} == {
                projects_info["a"],
                projects_info["b"],
            }

            # 显式 project_id=C 与白名单取交集返回空，绝不泄漏。
            cross_inbox = await client.get(
                "/notifications",
                headers=headers,
                params={"project_id": projects_info["c"]},
            )
            assert cross_inbox.status_code == 200, cross_inbox.text
            assert cross_inbox.json()["total"] == 0
            assert cross_inbox.json()["unread_count"] == 0
            assert cross_inbox.json()["items"] == []

            deliveries_resp = await client.get(
                "/notifications/deliveries",
                headers=headers,
                params={"delivery_kind": "INBOX"},
            )
            assert deliveries_resp.status_code == 200, deliveries_resp.text
            del_body = deliveries_resp.json()
            assert del_body["total"] == 2
            assert {row["project_id"] for row in del_body["items"]} == {
                projects_info["a"],
                projects_info["b"],
            }

            # 单条已读：C 404；B 在白名单内（即便 Header 绑定 A）成功。
            cross_read = await client.post(
                f"/notifications/{deliveries['c']}/read", headers=headers
            )
            assert cross_read.status_code == 404, cross_read.text
            async with open_bypass_session() as db:
                c_row = await db.get(NotificationDelivery, deliveries["c"])
                assert c_row is not None and c_row.read_at is None

            b_read = await client.post(
                f"/notifications/{deliveries['b']}/read", headers=headers
            )
            assert b_read.status_code == 200, b_read.text
            assert b_read.json()["unread_count"] == 1

            # read-all 只影响 [A,B]，C 保持未读。
            read_all = await client.post("/notifications/read-all", headers=headers)
            assert read_all.status_code == 200, read_all.text
            async with open_bypass_session() as db:
                rows = {
                    int(row.id): row
                    for row in (
                        await db.execute(
                            select(NotificationDelivery).where(
                                NotificationDelivery.id.in_(delivery_ids)
                            )
                        )
                    ).scalars().all()
                }
                assert rows[deliveries["a"]].read_at is not None
                assert rows[deliveries["b"]].read_at is not None
                assert rows[deliveries["c"]].read_at is None

            # /workspaces/my：Header 绑定 A 时仍可见 [A,B]，不含 C；Header C 403。
            ws_my = await client.get("/workspaces/my", headers=headers)
            assert ws_my.status_code == 200, ws_my.text
            codes = {
                project["code"]
                for domain in ws_my.json()["domains"]
                for project in domain["projects"]
            }
            assert codes == {projects_info["a_code"], projects_info["b_code"]}
            assert projects_info["c_code"] not in codes
            ws_cross = await client.get(
                "/workspaces/my", headers=_bearer(raw_pat, projects_info["c"])
            )
            assert ws_cross.status_code in (403, 404), ws_cross.text

            # 下载票据：A/B 均可签发且票据锁定对应项目；C 被拒。
            issued_a = await client.post("/auth/download-ticket", headers=headers)
            assert issued_a.status_code == 200, issued_a.text
            assert issued_a.json()["project_id"] == projects_info["a"]
            ticket_a = issued_a.json()["ticket"]
            payload_a = decode_access_token(ticket_a)
            assert payload_a["project_id"] == projects_info["a"]
            assert payload_a["token_scope_type"] == "USER"
            assert sorted(payload_a["allowed_project_ids"]) == sorted(
                [projects_info["a"], projects_info["b"]]
            )

            issued_b = await client.post(
                "/auth/download-ticket", headers=_bearer(raw_pat, projects_info["b"])
            )
            assert issued_b.status_code == 200, issued_b.text
            assert issued_b.json()["project_id"] == projects_info["b"]

            denied_c = await client.post(
                "/auth/download-ticket", headers=_bearer(raw_pat, projects_info["c"])
            )
            assert denied_c.status_code in (403, 404), denied_c.text

            # 票据自身锁定项目 A：可下载 A 任务，不串到 B（404），Header 冲突 403。
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=BASE
            ) as anon:
                own_export = await anon.get(
                    f"/tasks/{tasks['a']}/export",
                    params={"ticket": ticket_a, "format": "jsonl"},
                )
                assert own_export.status_code == 200, own_export.text
                cross_export = await anon.get(
                    f"/tasks/{tasks['b']}/export",
                    params={"ticket": ticket_a, "format": "jsonl"},
                )
                assert cross_export.status_code == 404, cross_export.text
                mismatch_export = await anon.get(
                    f"/tasks/{tasks['a']}/export",
                    params={"ticket": ticket_a, "format": "jsonl"},
                    headers={"X-Project-Id": str(projects_info["b"])},
                )
                assert mismatch_export.status_code == 403, mismatch_export.text

            # 受保护 API 对非白名单 C 严格 403/404。
            protected = await client.get(
                "/cases", headers=_bearer(raw_pat, projects_info["c"])
            )
            assert protected.status_code in (403, 404), protected.text
    finally:
        if server is not None and not server.done():
            server.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await server
        if ws is not None:
            ws.incoming.put_nowait(None)
        async with open_bypass_session() as db:
            if delivery_ids:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.id.in_(delivery_ids)
                    )
                )
            if event_ids:
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.id.in_(event_ids))
                )
            # 清理本测试的通知事件（按 event_uid 前缀）
            await db.execute(
                delete(NotificationEvent).where(
                    NotificationEvent.event_uid.like(f"stage2-{sfx}-%")
                )
            )
            if task_ids:
                await db.execute(delete(BatchTask).where(BatchTask.id.in_(task_ids)))
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            await db.commit()
        if user_id is not None:
            await _purge_users([user_id])
        await _purge_audits_after(max_audit)

async def test_a1_03_project_pat_locked_never_crosses_project() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    token_id: int | None = None
    event_ids: list[int] = []
    delivery_ids: list[int] = []
    task_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            a = await _project(db, "ask-bill-dev")
            b = await _project(db, "ask-bill-qa")
            a_id, b_id = int(a.id), int(b.id)
            user = await _make_user(
                db,
                f"stage2_proj_pat_{sfx}",
                project_memberships=(
                    ("ask-bill-dev", "PROJECT_OWNER"),
                    ("ask-bill-qa", "PROJECT_OWNER"),
                ),
            )
            user_id = int(user.id)
            raw_pat = "ae_pat_" + secrets.token_urlsafe(24)
            token = SysApiToken(
                user_id=user_id,
                project_id=a_id,
                name=f"stage2-project-{sfx}",
                token_prefix=raw_pat[:16],
                token_hash=hash_api_token(raw_pat),
                scopes=["notification:read", "case:read", "task:read", "task:export"],
                scope_type="PROJECT",
                expires_at=db_now() + timedelta(days=1),
            )
            db.add(token)
            await db.flush()
            token_id = int(token.id)
            deliveries = await _create_notifications(
                db,
                user_id=user_id,
                sfx=sfx,
                projects=[("a", a), ("b", b)],
            )
            delivery_ids = list(deliveries.values())
            task_a = await _create_task(
                db,
                project_id=a_id,
                code=f"STAGE2-PPAT-A-{sfx}",
                name=f"PROJECT PAT A {sfx}",
            )
            task_b = await _create_task(
                db,
                project_id=b_id,
                code=f"STAGE2-PPAT-B-{sfx}",
                name=f"PROJECT PAT B {sfx}",
            )
            task_ids = [task_a, task_b]
            await db.commit()

        # 无 Header：PROJECT PAT 自动绑定 A；通知/投递只见 A。
        no_header = _bearer(raw_pat)
        async with _client() as client:
            inbox = await client.get("/notifications", headers=no_header)
            assert inbox.status_code == 200, inbox.text
            assert inbox.json()["total"] == 1
            assert [item["project_id"] for item in inbox.json()["items"]] == [a_id]
            assert inbox.json()["unread_count"] == 1

            deliveries_resp = await client.get(
                "/notifications/deliveries",
                headers=no_header,
                params={"delivery_kind": "INBOX"},
            )
            assert deliveries_resp.status_code == 200, deliveries_resp.text
            assert deliveries_resp.json()["total"] == 1
            assert deliveries_resp.json()["items"][0]["project_id"] == a_id

            # B 的投递行绝不可被操作/清除。
            cross_read = await client.post(
                f"/notifications/{deliveries['b']}/read", headers=no_header
            )
            assert cross_read.status_code == 404, cross_read.text
            read_all = await client.post("/notifications/read-all", headers=no_header)
            assert read_all.status_code == 200, read_all.text
            async with open_bypass_session() as db:
                row_a = await db.get(NotificationDelivery, deliveries["a"])
                row_b = await db.get(NotificationDelivery, deliveries["b"])
                assert row_a is not None and row_a.read_at is not None
                assert row_b is not None and row_b.read_at is None

            # 携带 X-Project-Id: B → 严格 403（任何受保护接口都不越界）。
            cross_headers = _bearer(raw_pat, b_id)
            for path in ("/cases", "/notifications", "/workspaces/my"):
                resp = await client.get(path, headers=cross_headers)
                assert resp.status_code == 403, (path, resp.text)

            # 导出预检：锁定 A 可预检 A 任务；B 任务在 RLS 下 404，Header B 直接 403。
            ok_preflight = await client.get(
                "/auth/export-preflight",
                headers=_bearer(raw_pat, a_id),
                params={"target": "task_results", "target_id": task_a},
            )
            assert ok_preflight.status_code == 200, ok_preflight.text
            hidden_preflight = await client.get(
                "/auth/export-preflight",
                headers=_bearer(raw_pat, b_id),
                params={"target": "task_results", "target_id": task_b},
            )
            assert hidden_preflight.status_code in (403, 404), hidden_preflight.text
            cross_preflight = await client.get(
                "/auth/export-preflight",
                headers=no_header,
                params={"target": "task_results", "target_id": task_b},
            )
            assert cross_preflight.status_code == 404, cross_preflight.text

            # 下载票据锁定 A；Header B 拒签；票据下载 B 任务 404，不串项目。
            issued = await client.post("/auth/download-ticket", headers=no_header)
            assert issued.status_code == 200, issued.text
            assert issued.json()["project_id"] == a_id
            ticket = issued.json()["ticket"]
            payload = decode_access_token(ticket)
            assert payload["project_id"] == a_id
            assert payload["token_scope_type"] == "PROJECT"
            denied = await client.post("/auth/download-ticket", headers=cross_headers)
            assert denied.status_code == 403, denied.text
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=BASE
            ) as anon:
                own_export = await anon.get(
                    f"/tasks/{task_a}/export",
                    params={"ticket": ticket, "format": "jsonl"},
                )
                assert own_export.status_code == 200, own_export.text
                cross_export = await anon.get(
                    f"/tasks/{task_b}/export",
                    params={"ticket": ticket, "format": "jsonl"},
                )
                assert cross_export.status_code == 404, cross_export.text
                mismatch = await anon.get(
                    f"/tasks/{task_a}/export",
                    params={"ticket": ticket, "format": "jsonl"},
                    headers={"X-Project-Id": str(b_id)},
                )
                assert mismatch.status_code == 403, mismatch.text
    finally:
        async with open_bypass_session() as db:
            if delivery_ids:
                await db.execute(
                    delete(NotificationDelivery).where(
                        NotificationDelivery.id.in_(delivery_ids)
                    )
                )
            if event_ids:
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.id.in_(event_ids))
                )
            await db.execute(
                delete(NotificationEvent).where(
                    NotificationEvent.event_uid.like(f"stage2-{sfx}-%")
                )
            )
            if task_ids:
                await db.execute(delete(BatchTask).where(BatchTask.id.in_(task_ids)))
            if token_id is not None:
                await db.execute(delete(SysApiToken).where(SysApiToken.id == token_id))
            await db.commit()
        if user_id is not None:
            await _purge_users([user_id])
        await _purge_audits_after(max_audit)


async def test_a1_04_global_domain_manage_minimized_dto_and_user_read_full() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_ids: list[int] = []
    token_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            bill = await _domain(db, "ask-bill")
            dev = await _project(db, "ask-bill-dev")
            viewer_role = await _role(db, "DOMAIN_VIEWER")
            member_role = await _role(db, "PROJECT_VIEWER")
            target = await _make_user(
                db,
                f"stage2_global_{sfx}",
            )
            target.email = f"target-{sfx}@example.com"
            target.phone = f"1390000{sfx[:4]}"
            db.add(
                ProjectMember(
                    project_id=int(dev.id),
                    user_id=int(target.id),
                    role_id=int(member_role.id),
                )
            )
            await db.commit()
            target_id = int(target.id)
            user_ids.append(target_id)
            domain_id = int(bill.id)
            viewer_id = int(viewer_role.id)
            target_email, target_phone = target.email, target.phone

        async with _client() as client:
            admin = await _admin_headers(client)
            minted_manage = await client.post(
                "/auth/tokens",
                headers=admin,
                json={
                    "name": f"stage2-global-manage-{sfx}",
                    "scopes": ["domain:manage"],
                    "scope_type": "GLOBAL",
                    "expires_in_days": 1,
                },
            )
            assert minted_manage.status_code == 201, minted_manage.text
            token_ids.append(int(minted_manage.json()["id"]))
            manage_headers = {
                "Authorization": f"Bearer {minted_manage.json()['token']}"
            }

            # 仅 domain:manage：GET /users/{id} 403；PUT 域名角色成功但响应脱敏。
            forbidden = await client.get(f"/users/{target_id}", headers=manage_headers)
            assert forbidden.status_code == 403, forbidden.text
            minimized = await client.put(
                f"/users/{target_id}/domain-roles",
                headers=manage_headers,
                json={
                    "assignments": [
                        {"domain_id": domain_id, "role_id": viewer_id}
                    ]
                },
            )
            assert minimized.status_code == 200, minimized.text
            body = minimized.json()
            assert body["id"] == target_id
            assert body["username"] == f"stage2_global_{sfx}"
            assert body["status"] == "ACTIVE"
            assert body["email"] is None and body["phone"] is None
            assert body["roles"] == []
            assert body["projects"] == [] and body["project_count"] == 0
            assert body["domain_count"] == 1 and len(body["domains"]) == 1
            assert target_email not in minimized.text
            assert target_phone not in minimized.text
            # 最小化 DTO 不回显任何平台角色（PLATFORM_MEMBER 亦被裁剪）。
            assert "PLATFORM_MEMBER" not in minimized.text

            minted_full = await client.post(
                "/auth/tokens",
                headers=admin,
                json={
                    "name": f"stage2-global-full-{sfx}",
                    "scopes": ["domain:manage", "user:read"],
                    "scope_type": "GLOBAL",
                    "expires_in_days": 1,
                },
            )
            assert minted_full.status_code == 201, minted_full.text
            token_ids.append(int(minted_full.json()["id"]))
            full_headers = {
                "Authorization": f"Bearer {minted_full.json()['token']}"
            }
            detail = await client.get(
                f"/users/{target_id}", headers=full_headers
            )
            assert detail.status_code == 200, detail.text
            assert detail.json()["email"] == target_email
            assert detail.json()["phone"] == target_phone
            assert "PLATFORM_MEMBER" in {
                item["code"] if isinstance(item, dict) else item
                for item in detail.json()["roles"]
            }
            full = await client.put(
                f"/users/{target_id}/domain-roles",
                headers=full_headers,
                json={
                    "assignments": [
                        {"domain_id": domain_id, "role_id": viewer_id}
                    ]
                },
            )
            assert full.status_code == 200, full.text
            full_body = full.json()
            assert full_body["email"] == target_email
            assert full_body["phone"] == target_phone
            assert "PLATFORM_MEMBER" in {
                item["code"] if isinstance(item, dict) else item
                for item in full_body["roles"]
            }
            assert full_body["project_count"] == 1
            assert len(full_body["projects"]) == 1
    finally:
        async with open_bypass_session() as db:
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            if user_ids:
                await db.execute(delete(DomainMember).where(DomainMember.user_id.in_(user_ids)))
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids)))
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids))
                )
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            await db.commit()
        await _purge_audits_after(max_audit)


async def test_r2_01_member_downgrade_revokes_pat_and_rejects_old_rest_ws() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    token_ids: list[int] = []
    event_uids: list[str] = []
    ws: _FakeWebSocket | None = None
    server: asyncio.Task[Any] | None = None
    try:
        async with open_bypass_session() as db:
            a = await _project(db, "ask-bill-dev")
            b = await _project(db, "ask-bill-qa")
            a_id, b_id = int(a.id), int(b.id)
            user = await _make_user(
                db,
                f"stage2_r201_{sfx}",
                project_memberships=(
                    ("ask-bill-dev", "PROJECT_OWNER"),
                    ("ask-bill-qa", "PROJECT_OWNER"),
                ),
            )
            user_id = int(user.id)
            member_id = int(
                await db.scalar(
                    select(ProjectMember.id).where(
                        ProjectMember.project_id == a_id,
                        ProjectMember.user_id == user_id,
                    )
                )
            )
            raw_project = "ae_pat_" + secrets.token_urlsafe(24)
            raw_user = "ae_pat_" + secrets.token_urlsafe(24)
            tok_project = SysApiToken(
                user_id=user_id,
                project_id=a_id,
                name=f"stage2-r201-proj-{sfx}",
                token_prefix=raw_project[:16],
                token_hash=hash_api_token(raw_project),
                scopes=["case:read", "notification:read"],
                scope_type="PROJECT",
                expires_at=db_now() + timedelta(days=1),
            )
            tok_user = SysApiToken(
                user_id=user_id,
                project_id=None,
                name=f"stage2-r201-user-{sfx}",
                token_prefix=raw_user[:16],
                token_hash=hash_api_token(raw_user),
                scopes=["case:read", "notification:read"],
                scope_type="USER",
                allowed_project_ids=[a_id, b_id],
                expires_at=db_now() + timedelta(days=1),
            )
            db.add_all([tok_project, tok_user])
            await db.flush()
            token_ids = [int(tok_project.id), int(tok_user.id)]
            # 为用户准备 A/B 各一条未读通知，用于 WS 范围收敛断言。
            for tag, project in (("a", a), ("b", b)):
                event = NotificationEvent(
                    event_uid=f"stage2-r201-{sfx}-{tag}",
                    event_type="task.completed",
                    category="TASK",
                    project_id=int(project.id),
                    project_code=project.code,
                    title=f"r201 {tag} {sfx}",
                    message="body",
                    owner_user_id=user_id,
                )
                db.add(event)
                await db.flush()
                event_uids.append(event.event_uid)
                db.add(
                    NotificationDelivery(
                        event_id=int(event.id),
                        user_id=user_id,
                        delivery_kind="INBOX",
                        status="SENT",
                    )
                )
            await db.commit()

        async with _client() as client:
            # 降权前旧令牌全部可用。
            ok_proj_a = await client.get("/cases", headers=_bearer(raw_project, a_id))
            assert ok_proj_a.status_code == 200, ok_proj_a.text
            ok_proj_b = await client.get("/cases", headers=_bearer(raw_project, b_id))
            assert ok_proj_b.status_code == 403, ok_proj_b.text
            ok_user_a = await client.get("/cases", headers=_bearer(raw_user, a_id))
            assert ok_user_a.status_code == 200, ok_user_a.text
            ok_user_b = await client.get("/cases", headers=_bearer(raw_user, b_id))
            assert ok_user_b.status_code == 200, ok_user_b.text

            admin = await _admin_headers(client)
            resp = await client.patch(
                f"/workspaces/projects/{a_id}/members/{member_id}",
                headers=admin,
                json={"role_code": "PROJECT_VIEWER"},
            )
            assert resp.status_code == 200, resp.text

        # 实时吊销 + 白名单收敛已落库。
        async with open_bypass_session() as db:
            project_token = await db.get(SysApiToken, token_ids[0])
            user_token = await db.get(SysApiToken, token_ids[1])
            assert project_token is not None and project_token.revoked_at is not None
            assert user_token is not None and user_token.revoked_at is None
            assert list(user_token.allowed_project_ids or []) == [b_id]

        async with _client() as client:
            # 旧 PROJECT PAT 访问受保护 API 立即 401。
            revoked_api = await client.get("/cases", headers=_bearer(raw_project, a_id))
            assert revoked_api.status_code == 401, revoked_api.text

        # 旧 PROJECT PAT WS 建连即被 4401 拒绝。
        ws = _FakeWebSocket(raw_project)
        await ws_module.notification_socket(ws, token=None, ticket=None, since_id=None)
        assert ws.accepted is True
        assert ws.closed_code == 4401, ws.closed_code
        ws = None

        # USER PAT 白名单收敛后：A 403、B 200；WS ready 仅统计 B。
        async with _client() as client:
            narrowed_a = await client.get("/cases", headers=_bearer(raw_user, a_id))
            assert narrowed_a.status_code == 403, narrowed_a.text
            narrowed_b = await client.get("/cases", headers=_bearer(raw_user, b_id))
            assert narrowed_b.status_code == 200, narrowed_b.text

        async def _no_remote(*_args: Any, **_kwargs: Any) -> None:
            return None

        original_publish_remote = event_bus._publish_remote
        event_bus._publish_remote = _no_remote  # type: ignore[assignment]
        try:
            ws = _FakeWebSocket(raw_user)
            server = asyncio.create_task(
                ws_module.notification_socket(ws, token=None, ticket=None, since_id=None)
            )
            assert await _wait_for(lambda: any(f.get("type") == "ready" for f in ws.sent))
            ready = next(f for f in ws.sent if f.get("type") == "ready")
            assert ready["data"]["unread_count"] == 1
            ws.incoming.put_nowait(None)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(server, timeout=2.0)
            ws = None
            server = None
        finally:
            if server is not None and not server.done():
                server.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await server
            event_bus._publish_remote = original_publish_remote  # type: ignore[assignment]
    finally:
        if ws is not None:
            ws.incoming.put_nowait(None)
        async with open_bypass_session() as db:
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            if event_uids:
                await db.execute(
                    delete(NotificationEvent).where(NotificationEvent.event_uid.in_(event_uids))
                )
            await db.commit()
        if user_id is not None:
            await _purge_users([user_id])
        await _purge_audits_after(max_audit)


async def test_r2_01_custom_role_disabled_revokes_pat_and_rejects_old_rest_ws() -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    user_id: int | None = None
    role_id: int | None = None
    token_ids: list[int] = []
    try:
        async with open_bypass_session() as db:
            dev = await _project(db, "ask-bill-dev")
            dev_id = int(dev.id)
            perm_ids = (
                await db.execute(
                    select(SysPermission.id).where(
                        SysPermission.code.in_(
                            ["project:read", "project:tokens:self", "case:read", "notification:read"]
                        )
                    )
                )
            ).scalars().all()
            role = SysRole(
                code=f"STAGE2_CUSTOM_{sfx.upper()}",
                name=f"stage2 custom {sfx}",
                is_system=False,
                status="ACTIVE",
                scope="PROJECT",
            )
            db.add(role)
            await db.flush()
            role_id = int(role.id)
            for permission_id in perm_ids:
                await db.execute(
                    sys_role_permission.insert().values(
                        role_id=role_id, permission_id=int(permission_id)
                    )
                )
            user = await _make_user(db, f"stage2_role_pat_{sfx}")
            user_id = int(user.id)
            db.add(ProjectMember(project_id=dev_id, user_id=user_id, role_id=role_id))
            raw_project = "ae_pat_" + secrets.token_urlsafe(24)
            raw_user = "ae_pat_" + secrets.token_urlsafe(24)
            tok_project = SysApiToken(
                user_id=user_id,
                project_id=dev_id,
                name=f"stage2-role-proj-{sfx}",
                token_prefix=raw_project[:16],
                token_hash=hash_api_token(raw_project),
                scopes=["case:read", "notification:read"],
                scope_type="PROJECT",
                expires_at=db_now() + timedelta(days=1),
            )
            tok_user = SysApiToken(
                user_id=user_id,
                project_id=None,
                name=f"stage2-role-user-{sfx}",
                token_prefix=raw_user[:16],
                token_hash=hash_api_token(raw_user),
                scopes=["case:read", "notification:read"],
                scope_type="USER",
                allowed_project_ids=[dev_id],
                expires_at=db_now() + timedelta(days=1),
            )
            db.add_all([tok_project, tok_user])
            await db.flush()
            token_ids = [int(tok_project.id), int(tok_user.id)]
            await db.commit()

        async with _client() as client:
            admin = await _admin_headers(client)
            before_proj = await client.get("/cases", headers=_bearer(raw_project, dev_id))
            assert before_proj.status_code == 200, before_proj.text
            before_user = await client.get("/cases", headers=_bearer(raw_user, dev_id))
            assert before_user.status_code == 200, before_user.text
            resp = await client.patch(
                f"/roles/{role_id}", headers=admin, json={"status": "DISABLED"}
            )
            assert resp.status_code == 200, resp.text

        async with open_bypass_session() as db:
            project_token = await db.get(SysApiToken, token_ids[0])
            user_token = await db.get(SysApiToken, token_ids[1])
            assert project_token is not None and project_token.revoked_at is not None
            assert user_token is not None and user_token.revoked_at is not None

        async with _client() as client:
            for raw in (raw_project, raw_user):
                denied = await client.get("/cases", headers=_bearer(raw, dev_id))
                assert denied.status_code == 401, denied.text

        # 旧 PROJECT/USER PAT 的 WS 建连均被 4401 拒绝。
        for raw in (raw_project, raw_user):
            ws = _FakeWebSocket(raw)
            await ws_module.notification_socket(ws, token=None, ticket=None, since_id=None)
            assert ws.accepted is True
            assert ws.closed_code == 4401, ws.closed_code
    finally:
        async with open_bypass_session() as db:
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            if user_id is not None:
                await db.execute(delete(ProjectMember).where(ProjectMember.user_id == user_id))
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id == user_id)
                )
                await db.execute(delete(SysUser).where(SysUser.id == user_id))
            if role_id is not None:
                await db.execute(
                    delete(sys_role_permission).where(
                        sys_role_permission.c.role_id == role_id
                    )
                )
                await db.execute(delete(SysRole).where(SysRole.id == role_id))
            await db.commit()
        await _purge_audits_after(max_audit)


# --------------------------------------------------------------------------- #
# 3. 真实双连接 PG 并发
# --------------------------------------------------------------------------- #
async def _make_member_user(
    username: str, project_id: int, role_code: str
) -> tuple[int, CurrentUser]:
    from agent_eval.core.security import hash_password

    async with open_bypass_session() as db:
        role = (
            await db.execute(select(SysRole).where(SysRole.code == role_code))
        ).scalar_one()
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
        user_id = int(user.id)
        db.add(
            ProjectMember(
                project_id=project_id, user_id=user_id, role_id=int(role.id)
            )
        )
        await db.commit()
    return user_id, CurrentUser(
        id=user_id,
        username=username,
        display_name=username,
        roles=frozenset({role_code}),
        permissions=frozenset(),
        is_admin=False,
        project_id=project_id,
    )


async def test_new_01_candidate_patch_vs_case_approval_two_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    async with open_bypass_session() as db:
        qa = await _project(db, "ask-bill-qa")
        dev = await _project(db, "ask-bill-dev")
        qa_id, dev_id = int(qa.id), int(dev.id)
    qa_owner_id, qa_owner = await _make_member_user(
        f"stage2_new01_qa_{sfx}", qa_id, "PROJECT_OWNER"
    )
    dev_owner_id, dev_owner = await _make_member_user(
        f"stage2_new01_dev_{sfx}", dev_id, "PROJECT_OWNER"
    )
    candidate_ids: list[int] = []
    approval_ids: list[int] = []
    target_codes: list[str] = []

    original_inflight = candidates_api.lock_candidate_inflight_approvals

    async def _run_mode(mode: str) -> None:
        tag = f"{mode}-{sfx}"
        code = f"CAND-NEW01-{tag}"
        draft = {
            "code": code,
            "name": f"NEW-01 {tag}",
            "case_type": "SINGLE",
            "query": f"并发候选问题 {tag}",
            "expected_answer": f"初始答案 {tag}",
        }
        async with open_bypass_session() as db:
            candidate = CaseCandidate(
                project_id=qa_id,
                source="TRACE",
                raw_question=f"并发候选问题 {tag}",
                draft=draft,
                status="NEW",
            )
            db.add(candidate)
            await db.flush()
            candidate_id = int(candidate.id)
            await db.commit()
        candidate_ids.append(candidate_id)
        promotion = await case_flow_service.transfer_candidate_to_dev(
            candidate_id, operator=qa_owner, note=f"提交 {tag}"
        )
        approval_id = int(promotion.id)
        approval_ids.append(approval_id)
        target_codes.append(code)
        svc = ApprovalService()
        if mode == "resubmit":
            await svc.request_changes(
                approval_id, user=dev_owner, comment="请补充期望口径"
            )

        started = asyncio.Event()
        release = asyncio.Event()
        gated_once = False

        async def _gated_inflight(db: Any, cid: int) -> Any:
            nonlocal gated_once
            if not gated_once:
                gated_once = True
                started.set()
                await release.wait()
            return await original_inflight(db, cid)

        monkeypatch.setattr(
            candidates_api, "lock_candidate_inflight_approvals", _gated_inflight
        )
        try:
            async def _patch_task() -> Any:
                async with open_bypass_session() as db:
                    payload = (
                        CandidateUpdate(
                            draft={
                                **draft,
                                "expected_answer": f"补充后答案 {tag}",
                            },
                            note=f"patch {tag}",
                        )
                        if mode == "resubmit"
                        else CandidateUpdate(note=f"并发 patch {tag}")
                    )
                    return await candidates_api.update_candidate(
                        candidate_id, payload, db=db, operator="qa-owner"
                    )

            async def _approval_task() -> Any:
                async with open_bypass_session() as db:
                    if mode == "pending_approve":
                        return await svc.approve(
                            approval_id, user=dev_owner, db=db
                        )
                    if mode == "pending_reject":
                        return await svc.reject(
                            approval_id,
                            user=dev_owner,
                            comment="并发拒绝原因",
                            db=db,
                        )
                    if mode == "pending_withdraw":
                        return await svc.withdraw(
                            approval_id, user=qa_owner, comment="并发撤回", db=db
                        )
                    return await svc.resubmit(
                        approval_id, user=qa_owner, comment="补充后重提", db=db
                    )

            patch_task = asyncio.create_task(_patch_task())
            assert await asyncio.wait_for(started.wait(), timeout=5.0)
            other_task = asyncio.create_task(_approval_task())
            await asyncio.sleep(0.05)
            # 锁序修复后另一事务在候选行锁处等待，绝不先占审批行造成死锁。
            assert other_task.done() is False
            release.set()
            patch_result, other_result = await asyncio.gather(
                patch_task, other_task, return_exceptions=True
            )
        finally:
            monkeypatch.setattr(
                candidates_api,
                "lock_candidate_inflight_approvals",
                original_inflight,
            )

        for result in (patch_result, other_result):
            if isinstance(result, BaseException):
                assert not isinstance(result, DBAPIError), repr(result)
                assert "deadlock" not in str(result).lower(), repr(result)
                assert "40P01" not in str(result), repr(result)

        async with open_bypass_session() as db:
            approval_row = await db.get(ApprovalRequest, approval_id)
            candidate_row = await db.get(CaseCandidate, candidate_id)
            assert approval_row is not None and candidate_row is not None
            detail = approval_row.detail_json or {}
            snapshot = detail.get("source_snapshot") or {}

            if mode == "pending_approve":
                assert isinstance(patch_result, ConflictError)
                assert isinstance(other_result, dict)
                assert other_result["status"] == "APPROVED"
                assert approval_row.status == "APPROVED"
                assert candidate_row.status == "PROMOTED"
                assert candidate_row.promoted_case_id is not None
                target_case = await db.get(
                    CaseModel, int(candidate_row.promoted_case_id)
                )
                assert target_case is not None and target_case.code == code
                assert snapshot.get("expected_answer") == draft["expected_answer"]
                assert detail.get("source_candidate_id") == candidate_id
            elif mode == "pending_reject":
                assert isinstance(patch_result, ConflictError)
                assert isinstance(other_result, dict)
                assert other_result["status"] == "REJECTED"
                assert approval_row.status == "REJECTED"
                assert candidate_row.status == "REJECTED"
                assert candidate_row.promoted_case_id is None
                assert snapshot.get("expected_answer") == draft["expected_answer"]
            elif mode == "pending_withdraw":
                assert isinstance(patch_result, ConflictError)
                assert isinstance(other_result, dict)
                assert other_result["status"] == "WITHDRAWN"
                assert approval_row.status == "WITHDRAWN"
                assert candidate_row.status == "NEW"
                assert snapshot.get("expected_answer") == draft["expected_answer"]
            else:
                assert not isinstance(patch_result, BaseException), repr(patch_result)
                assert getattr(patch_result, "id", None) == candidate_id
                assert isinstance(other_result, dict)
                assert other_result["status"] == "PENDING"
                assert approval_row.status == "PENDING"
                assert candidate_row.status == "TRIAGED"
                # 源快照与候选最新 draft 必须一致，不得出现旧快照/丢失 patch。
                assert candidate_row.draft["expected_answer"] == f"补充后答案 {tag}"
                assert snapshot.get("expected_answer") == f"补充后答案 {tag}"
                assert (approval_row.source_hash or "") != ""

    try:
        for mode in (
            "pending_approve",
            "pending_reject",
            "pending_withdraw",
            "resubmit",
        ):
            await _run_mode(mode)
    finally:
        await _purge_users([qa_owner_id, dev_owner_id])
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(
                        ApprovalRequest.id.in_(approval_ids)
                    )
                )
            if candidate_ids:
                await db.execute(
                    delete(CaseCandidate).where(
                        CaseCandidate.id.in_(candidate_ids)
                    )
                )
            if target_codes:
                case_ids = list(
                    (
                        await db.execute(
                            select(CaseModel.id).where(
                                CaseModel.code.in_(target_codes)
                            )
                        )
                    ).scalars().all()
                )
                if case_ids:
                    from agent_eval.models.test_case import TestCaseRevision

                    await db.execute(
                        delete(TestCaseRevision).where(
                            TestCaseRevision.case_id.in_(case_ids)
                        )
                    )
                    await db.execute(
                        delete(CaseModel).where(CaseModel.id.in_(case_ids))
                    )
            await db.commit()
        await _purge_audits_after(max_audit)


async def test_a1_06_r1_04_user_registration_vs_disable_two_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    admin = await _admin_actor()
    user_ids: list[int] = []
    approval_ids: list[int] = []
    try:
        async def _setup_pending() -> tuple[int, int]:
            async with open_bypass_session() as db:
                target = await _make_user(
                    db, f"stage2_pending_{sfx}_{len(user_ids)}"
                )
                target.status = "PENDING"
                user_id = int(target.id)
                approval = ApprovalRequest(
                    kind="USER_REGISTRATION",
                    category="ACCESS",
                    status="PENDING",
                    target_scope="PLATFORM",
                    resource_type="sys_user",
                    resource_id=user_id,
                    title=f"stage2 pending {sfx}",
                    summary="pending registration",
                    requested_by_id=user_id,
                    requested_by_name=target.username,
                    detail_json={"user_id": user_id},
                )
                db.add(approval)
                await db.flush()
                approval_id = int(approval.id)
                await db.commit()
            user_ids.append(user_id)
            approval_ids.append(approval_id)
            return user_id, approval_id

        # 场景 1：update_user 先持目标用户行锁；approve 在预锁用户处等待，不死锁。
        user_id, approval_id = await _setup_pending()
        acquired = asyncio.Event()
        release = asyncio.Event()
        original_lock = auth_service._lock_user_rows_for_update
        lock_calls = 0

        async def _gated_lock(db: Any, ids: list[int], **kwargs: Any) -> None:
            nonlocal lock_calls
            await original_lock(db, ids, **kwargs)
            lock_calls += 1
            if lock_calls == 1:
                acquired.set()
                await release.wait()

        monkeypatch.setattr(
            auth_service, "_lock_user_rows_for_update", _gated_lock
        )
        try:
            async def _disable_task() -> Any:
                async with open_bypass_session() as db:
                    return await auth_service.update_user(
                        db,
                        user_id=user_id,
                        display_name=None,
                        email=None,
                        phone=None,
                        status="DISABLED",
                        actor=admin,
                    )

            async def _approve_task() -> Any:
                async with open_bypass_session() as db:
                    return await ApprovalService().approve(
                        approval_id, user=admin, db=db
                    )

            disable_task = asyncio.create_task(_disable_task())
            assert await asyncio.wait_for(acquired.wait(), timeout=5.0)
            approve_task = asyncio.create_task(_approve_task())
            await asyncio.sleep(0.05)
            assert approve_task.done() is False
            release.set()
            disable_result, approve_result = await asyncio.gather(
                disable_task, approve_task, return_exceptions=True
            )
        finally:
            monkeypatch.setattr(
                auth_service, "_lock_user_rows_for_update", original_lock
            )
        assert not isinstance(disable_result, BaseException), repr(disable_result)
        assert isinstance(approve_result, ConflictError), repr(approve_result)
        async with open_bypass_session() as db:
            user_row = await db.get(SysUser, user_id)
            approval_row = await db.get(ApprovalRequest, approval_id)
            assert user_row is not None and approval_row is not None
            assert user_row.status == "DISABLED"
            assert user_row.token_version >= 2
            assert approval_row.status == "REJECTED"
            assert approval_row.reviewer_name == admin.username
            audits = (
                await db.execute(
                    select(SysAuditLog).where(
                        SysAuditLog.id > max_audit,
                        SysAuditLog.action == "approval.rejected",
                        SysAuditLog.resource_id == str(approval_id),
                    )
                )
            ).scalars().all()
            assert audits

        # 场景 2：approve 先持目标用户行锁；update_user 等待后执行，无死锁且终态一致。
        user_id2, approval_id2 = await _setup_pending()
        acquired2 = asyncio.Event()
        release2 = asyncio.Event()
        original_prelock = ApprovalService._prelock_approval_membership_targets
        prelock_calls = 0

        async def _gated_prelock(
            self: ApprovalService, session: Any, row: Any
        ) -> None:
            nonlocal prelock_calls
            await original_prelock(self, session, row)
            prelock_calls += 1
            if prelock_calls == 1:
                acquired2.set()
                await release2.wait()

        monkeypatch.setattr(
            ApprovalService,
            "_prelock_approval_membership_targets",
            _gated_prelock,
        )
        try:
            async def _approve_task2() -> Any:
                async with open_bypass_session() as db:
                    return await ApprovalService().approve(
                        approval_id2, user=admin, db=db
                    )

            async def _disable_task2() -> Any:
                async with open_bypass_session() as db:
                    return await auth_service.update_user(
                        db,
                        user_id=user_id2,
                        display_name=None,
                        email=None,
                        phone=None,
                        status="DISABLED",
                        actor=admin,
                    )

            approve_task2 = asyncio.create_task(_approve_task2())
            assert await asyncio.wait_for(acquired2.wait(), timeout=5.0)
            disable_task2 = asyncio.create_task(_disable_task2())
            await asyncio.sleep(0.05)
            assert disable_task2.done() is False
            release2.set()
            approve_result2, disable_result2 = await asyncio.gather(
                approve_task2, disable_task2, return_exceptions=True
            )
        finally:
            monkeypatch.setattr(
                ApprovalService,
                "_prelock_approval_membership_targets",
                original_prelock,
            )
        assert not isinstance(approve_result2, BaseException), repr(approve_result2)
        assert not isinstance(disable_result2, BaseException), repr(disable_result2)
        async with open_bypass_session() as db:
            user_row2 = await db.get(SysUser, user_id2)
            approval_row2 = await db.get(ApprovalRequest, approval_id2)
            assert user_row2 is not None and approval_row2 is not None
            assert user_row2.status == "DISABLED"
            assert approval_row2.status in {"APPROVED", "REJECTED"}
            assert user_row2.status != "PENDING"
    finally:
        await _purge_users(user_ids)
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            await db.commit()
        await _purge_audits_after(max_audit)


async def test_a1_06_project_and_domain_deactivation_vs_member_change_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    admin = await _admin_actor()
    domain_ids: list[int] = []
    project_ids: list[int] = []
    user_ids: list[int] = []
    token_ids: list[int] = []
    invite_ids: list[int] = []
    approval_ids: list[int] = []
    try:
        from agent_eval.core.security import hash_password

        # --- A) 项目停用级联 vs 项目成员降权 ---
        async with open_bypass_session() as db:
            domain = AgentDomain(
                code=f"st2proj{sfx}",
                name=f"stage2 project domain {sfx}",
                is_active=True,
            )
            db.add(domain)
            await db.flush()
            did = int(domain.id)
            domain_ids.append(did)
            dev = Project(
                domain_id=did,
                code=f"st2proj{sfx}-dev",
                name=f"stage2 dev {sfx}",
                stage="DEV",
                is_active=True,
            )
            qa = Project(
                domain_id=did,
                code=f"st2proj{sfx}-qa",
                name=f"stage2 qa {sfx}",
                stage="QA",
                is_active=True,
            )
            db.add_all([dev, qa])
            await db.flush()
            dev_id, qa_id = int(dev.id), int(qa.id)
            project_ids.extend([dev_id, qa_id])
            owner_role = await _role(db, "PROJECT_OWNER")
            runner_role = await _role(db, "PROJECT_RUNNER")
            user = SysUser(
                username=f"stage2_cascade_{sfx}",
                username_lower=f"stage2_cascade_{sfx}",
                display_name=f"stage2 cascade {sfx}",
                password_hash=hash_password(PASSWORD),
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            db.add(user)
            await db.flush()
            uid = int(user.id)
            user_ids.append(uid)
            member = ProjectMember(
                project_id=dev_id, user_id=uid, role_id=int(owner_role.id)
            )
            db.add(member)
            await db.flush()
            member_id = int(member.id)
            db.add(
                ProjectMember(
                    project_id=qa_id, user_id=uid, role_id=int(runner_role.id)
                )
            )
            raw_proj = "ae_pat_" + secrets.token_urlsafe(24)
            raw_user = "ae_pat_" + secrets.token_urlsafe(24)
            tp = SysApiToken(
                user_id=uid,
                project_id=dev_id,
                name=f"stage2-cascade-proj-{sfx}",
                token_prefix=raw_proj[:16],
                token_hash=hash_api_token(raw_proj),
                scopes=["case:read"],
                scope_type="PROJECT",
                expires_at=db_now() + timedelta(days=1),
            )
            tu = SysApiToken(
                user_id=uid,
                project_id=None,
                name=f"stage2-cascade-user-{sfx}",
                token_prefix=raw_user[:16],
                token_hash=hash_api_token(raw_user),
                scopes=["case:read"],
                scope_type="USER",
                allowed_project_ids=[dev_id, qa_id],
                expires_at=db_now() + timedelta(days=1),
            )
            db.add_all([tp, tu])
            await db.flush()
            token_ids.extend([int(tp.id), int(tu.id)])
            invite = ProjectInvite(
                target_type="PROJECT",
                project_id=dev_id,
                role_id=int(runner_role.id),
                code_prefix="STG2",
                code_hash=secrets.token_hex(16),
                max_uses=1,
                used_count=0,
                created_by=uid,
            )
            db.add(invite)
            await db.flush()
            invite_ids.append(int(invite.id))
            approval = ApprovalRequest(
                kind="JOIN_PROJECT",
                category="ACCESS",
                status="PENDING",
                target_scope="PROJECT",
                source_domain_id=did,
                target_domain_id=did,
                source_project_id=dev_id,
                target_project_id=dev_id,
                resource_type="project",
                resource_id=dev_id,
                title=f"stage2 pending join {sfx}",
                requested_by_id=uid,
                requested_by_name=user.username,
                detail_json={
                    "requested_role_id": int(runner_role.id),
                    "requested_role_code": "PROJECT_RUNNER",
                },
            )
            db.add(approval)
            await db.flush()
            approval_ids.append(int(approval.id))
            await db.commit()

        acquired = asyncio.Event()
        release = asyncio.Event()
        original_lock_project = onboarding_service.lock_project_row_for_update
        original_ws_lock = workspaces_api.lock_project_row_for_update
        project_lock_calls = 0

        async def _gated_project_lock(db: Any, pid: int) -> None:
            nonlocal project_lock_calls
            await original_lock_project(db, pid)
            project_lock_calls += 1
            if project_lock_calls == 1:
                acquired.set()
                await release.wait()

        monkeypatch.setattr(
            onboarding_service, "lock_project_row_for_update", _gated_project_lock
        )
        monkeypatch.setattr(
            workspaces_api, "lock_project_row_for_update", _gated_project_lock
        )
        try:
            async def _deactivate_project() -> Any:
                async with open_bypass_session() as db:
                    project = await db.get(Project, dev_id)
                    assert project is not None
                    project.is_active = False
                    counts = await onboarding_service.cascade_project_deactivated(
                        db, project_id=dev_id, actor=admin
                    )
                    await db.commit()
                    return counts

            async def _downgrade_member() -> Any:
                async with open_bypass_session() as db:
                    return await update_member(
                        project_id=dev_id,
                        member_id=member_id,
                        payload=MemberUpdate(role_code="PROJECT_VIEWER"),
                        db=db,
                        user=admin,
                    )

            t_deact = asyncio.create_task(_deactivate_project())
            assert await asyncio.wait_for(acquired.wait(), timeout=5.0)
            t_member = asyncio.create_task(_downgrade_member())
            await asyncio.sleep(0.05)
            assert t_member.done() is False
            release.set()
            deact_result, member_result = await asyncio.gather(
                t_deact, t_member, return_exceptions=True
            )
        finally:
            monkeypatch.setattr(
                onboarding_service,
                "lock_project_row_for_update",
                original_lock_project,
            )
            monkeypatch.setattr(
                workspaces_api, "lock_project_row_for_update", original_ws_lock
            )
        assert not isinstance(deact_result, BaseException), repr(deact_result)
        # A-01：项目停用先提交并释放锁后，并发成员降权锁后重读项目已停用并干净拒绝（无死锁、不写停用项目）。
        assert isinstance(member_result, NotFoundError), repr(member_result)
        async with open_bypass_session() as db:
            project_row = await db.get(Project, dev_id)
            member_row = await db.get(ProjectMember, member_id)
            approval_row = await db.get(ApprovalRequest, approval_ids[0])
            invite_row = await db.get(ProjectInvite, invite_ids[0])
            project_token = await db.get(SysApiToken, token_ids[0])
            user_token = await db.get(SysApiToken, token_ids[1])
            assert project_row is not None and project_row.is_active is False
            assert member_row is not None
            assert approval_row is not None and approval_row.status == "STALE"
            assert invite_row is not None and invite_row.revoked_at is not None
            assert project_token is not None and project_token.revoked_at is not None
            assert user_token is not None and user_token.revoked_at is None
            assert list(user_token.allowed_project_ids or []) == [qa_id]

        # --- B) 域停用级联 vs 域成员降权 ---
        async with open_bypass_session() as db:
            domain2 = AgentDomain(
                code=f"st2dom{sfx}",
                name=f"stage2 domain {sfx}",
                is_active=True,
            )
            db.add(domain2)
            await db.flush()
            did2 = int(domain2.id)
            domain_ids.append(did2)
            dev2 = Project(
                domain_id=did2,
                code=f"st2dom{sfx}-dev",
                name=f"stage2 dom dev {sfx}",
                stage="DEV",
                is_active=True,
            )
            qa2 = Project(
                domain_id=did2,
                code=f"st2dom{sfx}-qa",
                name=f"stage2 dom qa {sfx}",
                stage="QA",
                is_active=True,
            )
            db.add_all([dev2, qa2])
            await db.flush()
            dev2_id, qa2_id = int(dev2.id), int(qa2.id)
            project_ids.extend([dev2_id, qa2_id])
            dom_owner_role = await _role(db, "DOMAIN_OWNER")
            dom_viewer_role = await _role(db, "DOMAIN_VIEWER")
            user2 = SysUser(
                username=f"stage2_dom_cascade_{sfx}",
                username_lower=f"stage2_dom_cascade_{sfx}",
                display_name=f"stage2 dom cascade {sfx}",
                password_hash=hash_password(PASSWORD),
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            db.add(user2)
            await db.flush()
            uid2 = int(user2.id)
            user_ids.append(uid2)
            db.add(
                DomainMember(
                    domain_id=did2,
                    user_id=uid2,
                    role_id=int(dom_owner_role.id),
                )
            )
            raw_proj2 = "ae_pat_" + secrets.token_urlsafe(24)
            raw_user2 = "ae_pat_" + secrets.token_urlsafe(24)
            tp2 = SysApiToken(
                user_id=uid2,
                project_id=dev2_id,
                name=f"stage2-dom-proj-{sfx}",
                token_prefix=raw_proj2[:16],
                token_hash=hash_api_token(raw_proj2),
                scopes=["case:read"],
                scope_type="PROJECT",
                expires_at=db_now() + timedelta(days=1),
            )
            tu2 = SysApiToken(
                user_id=uid2,
                project_id=None,
                name=f"stage2-dom-user-{sfx}",
                token_prefix=raw_user2[:16],
                token_hash=hash_api_token(raw_user2),
                scopes=["case:read"],
                scope_type="USER",
                allowed_project_ids=[dev2_id, qa2_id],
                expires_at=db_now() + timedelta(days=1),
            )
            db.add_all([tp2, tu2])
            await db.flush()
            token_ids.extend([int(tp2.id), int(tu2.id)])
            invite2 = ProjectInvite(
                target_type="DOMAIN",
                domain_id=did2,
                role_id=int(dom_viewer_role.id),
                code_prefix="STG2",
                code_hash=secrets.token_hex(16),
                max_uses=1,
                used_count=0,
                created_by=uid2,
            )
            db.add(invite2)
            await db.flush()
            invite_ids.append(int(invite2.id))
            approval2 = ApprovalRequest(
                kind="JOIN_DOMAIN",
                category="ACCESS",
                status="PENDING",
                target_scope="DOMAIN",
                source_domain_id=did2,
                target_domain_id=did2,
                resource_type="domain",
                resource_id=did2,
                title=f"stage2 pending join domain {sfx}",
                requested_by_id=uid2,
                requested_by_name=user2.username,
                detail_json={
                    "requested_role_id": int(dom_viewer_role.id),
                    "requested_role_code": "DOMAIN_VIEWER",
                },
            )
            db.add(approval2)
            await db.flush()
            approval_ids.append(int(approval2.id))
            await db.commit()

        acquired2 = asyncio.Event()
        release2 = asyncio.Event()
        original_lock_domain = onboarding_service.lock_domain_row_for_update
        domain_lock_calls = 0

        async def _gated_domain_lock(db: Any, did_arg: int) -> None:
            nonlocal domain_lock_calls
            await original_lock_domain(db, did_arg)
            domain_lock_calls += 1
            if domain_lock_calls == 1:
                acquired2.set()
                await release2.wait()

        monkeypatch.setattr(
            onboarding_service, "lock_domain_row_for_update", _gated_domain_lock
        )
        try:
            async def _deactivate_domain() -> Any:
                async with open_bypass_session() as db:
                    domain_row = await db.get(AgentDomain, did2)
                    assert domain_row is not None
                    domain_row.is_active = False
                    counts = await onboarding_service.cascade_domain_deactivated(
                        db, domain_id=did2, actor=admin
                    )
                    await db.commit()
                    return counts

            async def _downgrade_domain_member() -> Any:
                async with open_bypass_session() as db:
                    result = await onboarding_service.upsert_domain_member(
                        db,
                        domain_id=did2,
                        user_id=uid2,
                        role_id=int(dom_viewer_role.id),
                        actor=admin,
                    )
                    await db.commit()
                    return result

            t_dom = asyncio.create_task(_deactivate_domain())
            assert await asyncio.wait_for(acquired2.wait(), timeout=5.0)
            t_dom_member = asyncio.create_task(_downgrade_domain_member())
            await asyncio.sleep(0.05)
            assert t_dom_member.done() is False
            release2.set()
            dom_result, dom_member_result = await asyncio.gather(
                t_dom, t_dom_member, return_exceptions=True
            )
        finally:
            monkeypatch.setattr(
                onboarding_service,
                "lock_domain_row_for_update",
                original_lock_domain,
            )
        assert not isinstance(dom_result, BaseException), repr(dom_result)
        # A-01：业务域停用先提交并释放锁后，并发域成员变更锁后重读域已停用并干净拒绝（无死锁、不写停用域）。
        assert isinstance(dom_member_result, NotFoundError), repr(
            dom_member_result
        )
        async with open_bypass_session() as db:
            dom_row = await db.get(AgentDomain, did2)
            dom_member = await db.scalar(
                select(DomainMember).where(
                    DomainMember.domain_id == did2,
                    DomainMember.user_id == uid2,
                )
            )
            approval2_row = await db.get(ApprovalRequest, approval_ids[-1])
            invite2_row = await db.get(ProjectInvite, invite_ids[-1])
            project_token2 = await db.get(SysApiToken, token_ids[-2])
            user_token2 = await db.get(SysApiToken, token_ids[-1])
            assert dom_row is not None and dom_row.is_active is False
            assert dom_member is not None
            # 域已停用，并发成员降权被安全拒绝，成员角色保持原值未被改写。
            assert int(dom_member.role_id) == int(dom_owner_role.id)
            assert approval2_row is not None and approval2_row.status == "STALE"
            assert invite2_row is not None and invite2_row.revoked_at is not None
            assert project_token2 is not None and project_token2.revoked_at is not None
            # DOMAIN_OWNER -> DOMAIN_VIEWER 失去令牌资格，USER PAT 同步吊销。
            assert user_token2 is not None and user_token2.revoked_at is not None
    finally:
        async with open_bypass_session() as db:
            if token_ids:
                await db.execute(delete(SysApiToken).where(SysApiToken.id.in_(token_ids)))
            if invite_ids:
                await db.execute(
                    delete(ProjectInvite).where(ProjectInvite.id.in_(invite_ids))
                )
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if project_ids:
                await db.execute(
                    delete(ProjectMember).where(
                        ProjectMember.project_id.in_(project_ids)
                    )
                )
                await db.execute(delete(Project).where(Project.id.in_(project_ids)))
            if domain_ids:
                await db.execute(
                    delete(DomainMember).where(
                        DomainMember.domain_id.in_(domain_ids)
                    )
                )
                await db.execute(
                    delete(AgentDomain).where(AgentDomain.id.in_(domain_ids))
                )
            await db.commit()
        await _purge_users(user_ids)
        await _purge_audits_after(max_audit)


async def test_r2_03_concurrent_sole_owner_change_and_remove_keep_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    admin = await _admin_actor()
    global_actor = _global_actor()
    domain_ids: list[int] = []
    project_ids: list[int] = []
    user_ids: list[int] = []
    try:
        from agent_eval.core.security import hash_password

        async with open_bypass_session() as db:
            domain = AgentDomain(
                code=f"st2own{sfx}",
                name=f"stage2 owner domain {sfx}",
                is_active=True,
            )
            db.add(domain)
            await db.flush()
            did = int(domain.id)
            domain_ids.append(did)
            project = Project(
                domain_id=did,
                code=f"st2own{sfx}-dev",
                name=f"stage2 owner project {sfx}",
                stage="DEV",
                is_active=True,
            )
            db.add(project)
            await db.flush()
            pid = int(project.id)
            project_ids.append(pid)
            owner_role = await _role(db, "PROJECT_OWNER")
            runner_role = await _role(db, "PROJECT_RUNNER")
            dom_owner_role = await _role(db, "DOMAIN_OWNER")
            dom_viewer_role = await _role(db, "DOMAIN_VIEWER")
            user_a = SysUser(
                username=f"stage2_owner_a_{sfx}",
                username_lower=f"stage2_owner_a_{sfx}",
                display_name=f"owner a {sfx}",
                password_hash=hash_password(PASSWORD),
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            user_b = SysUser(
                username=f"stage2_owner_b_{sfx}",
                username_lower=f"stage2_owner_b_{sfx}",
                display_name=f"owner b {sfx}",
                password_hash=hash_password(PASSWORD),
                status="ACTIVE",
                must_change_password=False,
                token_version=1,
            )
            db.add_all([user_a, user_b])
            await db.flush()
            ua, ub = int(user_a.id), int(user_b.id)
            user_ids.extend([ua, ub])
            member_a = ProjectMember(
                project_id=pid, user_id=ua, role_id=int(owner_role.id)
            )
            member_b = ProjectMember(
                project_id=pid, user_id=ub, role_id=int(runner_role.id)
            )
            db.add_all([member_a, member_b])
            await db.flush()
            member_a_id, member_b_id = int(member_a.id), int(member_b.id)
            db.add(
                DomainMember(
                    domain_id=did, user_id=ua, role_id=int(dom_owner_role.id)
                )
            )
            db.add(
                DomainMember(
                    domain_id=did, user_id=ub, role_id=int(dom_viewer_role.id)
                )
            )
            await db.commit()
            dom_viewer_role_id = int(dom_viewer_role.id)

        async def _owners_project() -> set[int]:
            async with open_bypass_session() as db:
                rows = (
                    await db.execute(
                        select(ProjectMember.user_id)
                        .join(SysRole, SysRole.id == ProjectMember.role_id)
                        .where(
                            ProjectMember.project_id == pid,
                            SysRole.code == "PROJECT_OWNER",
                        )
                    )
                ).scalars().all()
                return {int(x) for x in rows}

        async def _owners_domain() -> set[int]:
            async with open_bypass_session() as db:
                rows = (
                    await db.execute(
                        select(DomainMember.user_id)
                        .join(SysRole, SysRole.id == DomainMember.role_id)
                        .where(
                            DomainMember.domain_id == did,
                            SysRole.code == "DOMAIN_OWNER",
                        )
                    )
                ).scalars().all()
                return {int(x) for x in rows}

        # 项目：双连接并发降权唯一 OWNER（两次不同降权）-> 均被最后负责人保护拒绝。
        acquired = asyncio.Event()
        release = asyncio.Event()
        original_ws_lock = workspaces_api.lock_project_row_for_update
        calls = 0

        async def _gated_ws_lock(db: Any, pid_arg: int) -> None:
            nonlocal calls
            await original_ws_lock(db, pid_arg)
            calls += 1
            if calls == 1:
                acquired.set()
                await release.wait()

        monkeypatch.setattr(
            workspaces_api, "lock_project_row_for_update", _gated_ws_lock
        )
        try:
            async def _update_a(role_code: str) -> Any:
                async with open_bypass_session() as db:
                    return await update_member(
                        project_id=pid,
                        member_id=member_a_id,
                        payload=MemberUpdate(role_code=role_code),
                        db=db,
                        user=global_actor,
                    )

            t1 = asyncio.create_task(_update_a("PROJECT_VIEWER"))
            assert await asyncio.wait_for(acquired.wait(), timeout=5.0)
            t2 = asyncio.create_task(_update_a("PROJECT_RUNNER"))
            await asyncio.sleep(0.05)
            release.set()
            r1, r2 = await asyncio.gather(t1, t2, return_exceptions=True)
        finally:
            monkeypatch.setattr(
                workspaces_api, "lock_project_row_for_update", original_ws_lock
            )
        for result in (r1, r2):
            assert isinstance(result, ConflictError), repr(result)
            assert "最后一位负责人" in str(result)
        assert await _owners_project() == {ua}

        # 项目：并发降权 A 与提拔 B -> 最终至少保留 1 位 OWNER，绝不出现零 OWNER。
        acquired2 = asyncio.Event()
        release2 = asyncio.Event()
        calls2 = 0

        async def _gated_ws_lock2(db: Any, pid_arg: int) -> None:
            nonlocal calls2
            await original_ws_lock(db, pid_arg)
            calls2 += 1
            if calls2 == 1:
                acquired2.set()
                await release2.wait()

        monkeypatch.setattr(
            workspaces_api, "lock_project_row_for_update", _gated_ws_lock2
        )
        try:
            async def _demote_a() -> Any:
                async with open_bypass_session() as db:
                    return await update_member(
                        project_id=pid,
                        member_id=member_a_id,
                        payload=MemberUpdate(role_code="PROJECT_VIEWER"),
                        db=db,
                        user=global_actor,
                    )

            async def _promote_b() -> Any:
                async with open_bypass_session() as db:
                    return await update_member(
                        project_id=pid,
                        member_id=member_b_id,
                        payload=MemberUpdate(role_code="PROJECT_OWNER"),
                        db=db,
                        user=admin,
                    )

            t_demote = asyncio.create_task(_demote_a())
            assert await asyncio.wait_for(acquired2.wait(), timeout=5.0)
            t_promote = asyncio.create_task(_promote_b())
            await asyncio.sleep(0.05)
            release2.set()
            demote_result, promote_result = await asyncio.gather(
                t_demote, t_promote, return_exceptions=True
            )
        finally:
            monkeypatch.setattr(
                workspaces_api, "lock_project_row_for_update", original_ws_lock
            )
        assert not isinstance(promote_result, BaseException), repr(promote_result)
        if isinstance(demote_result, BaseException):
            assert isinstance(demote_result, ConflictError), repr(demote_result)
        owners_project = await _owners_project()
        assert owners_project, "并发修改后项目不得出现零负责人"
        assert ub in owners_project

        # 域：双连接并发移除/降权唯一 DOMAIN_OWNER -> 均须被最后负责人保护拒绝。
        acquired3 = asyncio.Event()
        release3 = asyncio.Event()
        original_dom_lock = onboarding_service.lock_domain_row_for_update
        calls3 = 0

        async def _gated_dom_lock(db: Any, did_arg: int) -> None:
            nonlocal calls3
            await original_dom_lock(db, did_arg)
            calls3 += 1
            if calls3 == 1:
                acquired3.set()
                await release3.wait()

        monkeypatch.setattr(
            onboarding_service, "lock_domain_row_for_update", _gated_dom_lock
        )
        try:
            async def _dom_demote_a() -> Any:
                async with open_bypass_session() as db:
                    return await onboarding_service.upsert_domain_member(
                        db,
                        domain_id=did,
                        user_id=ua,
                        role_id=dom_viewer_role_id,
                        actor=global_actor,
                    )

            async def _dom_remove_a() -> Any:
                async with open_bypass_session() as db:
                    return await onboarding_service.remove_domain_member(
                        db, domain_id=did, user_id=ua, actor=global_actor
                    )

            t3 = asyncio.create_task(_dom_demote_a())
            assert await asyncio.wait_for(acquired3.wait(), timeout=5.0)
            t4 = asyncio.create_task(_dom_remove_a())
            await asyncio.sleep(0.05)
            release3.set()
            r3, r4 = await asyncio.gather(t3, t4, return_exceptions=True)
        finally:
            monkeypatch.setattr(
                onboarding_service, "lock_domain_row_for_update", original_dom_lock
            )
        for result in (r3, r4):
            assert isinstance(result, ConflictError), repr(result)
            assert "最后一位负责人" in str(result)
        assert await _owners_domain() == {ua}
    finally:
        async with open_bypass_session() as db:
            if user_ids:
                await db.execute(
                    delete(ProjectMember).where(ProjectMember.user_id.in_(user_ids))
                )
                await db.execute(
                    delete(DomainMember).where(DomainMember.user_id.in_(user_ids))
                )
                await db.execute(
                    delete(sys_user_role).where(sys_user_role.c.user_id.in_(user_ids))
                )
                await db.execute(delete(SysUser).where(SysUser.id.in_(user_ids)))
            if project_ids:
                await db.execute(delete(Project).where(Project.id.in_(project_ids)))
            if domain_ids:
                await db.execute(
                    delete(AgentDomain).where(AgentDomain.id.in_(domain_ids))
                )
            await db.commit()
        await _purge_audits_after(max_audit)


async def _create_run_fixture(
    sfx: str, *, exec_status: str = "PASSED"
) -> dict[str, int]:
    async with open_bypass_session() as db:
        project = await _project(db, "ask-bill-dev")
        pid = int(project.id)
        did = int(project.domain_id)
        stage = str(project.stage)
        case = CaseModel(
            project_id=pid,
            code=f"STAGE2-A306-{sfx}",
            name=f"stage2 A306 case {sfx}",
            case_type="SINGLE",
            status="ACTIVE",
            current_version=1,
            dedupe_hash=f"stage2-a306-{sfx}",
            query="concurrency",
            expected_answer="ok",
        )
        db.add(case)
        await db.flush()
        case_id = int(case.id)
        task = BatchTask(
            project_id=pid,
            code=f"STAGE2-A306-TASK-{sfx}",
            name=f"stage2 A306 task {sfx}",
            status="RUNNING",
            control_state="RUNNING",
            case_ids=[case_id],
            total_cases=1,
            concurrency=1,
            repeat_rounds=1,
        )
        db.add(task)
        await db.flush()
        task_id = int(task.id)
        db.add(
            ExecutionRecord(
                project_id=pid,
                project_stage=stage,
                trace_uid=str(uuid.uuid4()),
                task_id=task_id,
                case_id=case_id,
                case_version=1,
                source="BATCH",
                status=exec_status,
                pass_flag=exec_status == "PASSED",
                attempt_no=1,
                started_at=db_now(),
                finished_at=db_now(),
            )
        )
        await db.commit()
    await control_store.set_state(task_id, "RUNNING")
    return {
        "project_id": pid,
        "domain_id": did,
        "stage": stage,
        "case_id": case_id,
        "task_id": task_id,
    }


async def _cleanup_run_fixture(task_id: int | None, case_id: int | None) -> None:
    if task_id is not None:
        await control_store.clear(task_id)
    async with open_bypass_session() as db:
        if task_id is not None:
            from agent_eval.models.task_retry import CaseRetryRequest

            await db.execute(
                delete(CaseRetryRequest).where(CaseRetryRequest.task_id == task_id)
            )
            await db.execute(
                delete(ExecutionRecord).where(ExecutionRecord.task_id == task_id)
            )
            await db.execute(delete(BatchTask).where(BatchTask.id == task_id))
        if case_id is not None:
            await db.execute(delete(CaseModel).where(CaseModel.id == case_id))
        await db.commit()


async def test_a3_06_r1_08_r1_09_finalize_abort_retry_two_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sfx = uuid.uuid4().hex[:6]
    max_audit = await _max_audit_id()
    monkeypatch.setattr(settings, "inline_worker_enabled", False)
    created: list[tuple[int | None, int | None]] = []

    def _remember(fx: dict[str, int]) -> tuple[int, int, int]:
        created.append((fx["task_id"], fx["case_id"]))
        return fx["project_id"], fx["domain_id"], fx["task_id"]

    try:
        # A) finalize 持行锁先提交 COMPLETED；并发 abort 等到锁后按终态对齐 FINISHED。
        fx1 = await _create_run_fixture(f"{sfx}-a", exec_status="PASSED")
        pid1, did1, tid1 = _remember(fx1)
        orig_metrics_queue = queue_module.compute_task_metrics
        paused1 = asyncio.Event()
        release1 = asyncio.Event()
        first1 = True

        async def _queue_metrics_pause(db: Any, task: Any) -> Any:
            nonlocal first1
            if first1:
                first1 = False
                paused1.set()
                await release1.wait()
            return await orig_metrics_queue(db, task)

        monkeypatch.setattr(queue_module, "compute_task_metrics", _queue_metrics_pause)
        try:
            finalize_task = asyncio.create_task(queue_module.finalize_task(tid1))

            async def _abort_with_ctx(pid: int, did: int, tid: int) -> Any:
                with project_context(pid, "DEV", domain_id=did, bypass_rls=False):
                    return await scheduler.abort(tid)

            assert await asyncio.wait_for(paused1.wait(), timeout=5.0)
            abort_task = asyncio.create_task(_abort_with_ctx(pid1, did1, tid1))
            await asyncio.sleep(0.05)
            assert abort_task.done() is False
            release1.set()
            finalize_result, abort_result = await asyncio.gather(
                finalize_task, abort_task, return_exceptions=True
            )
        finally:
            monkeypatch.setattr(
                queue_module, "compute_task_metrics", orig_metrics_queue
            )
        assert not isinstance(finalize_result, BaseException), repr(finalize_result)
        assert not isinstance(abort_result, BaseException), repr(abort_result)
        assert finalize_result == "COMPLETED"
        async with open_bypass_session() as db:
            row = await db.get(BatchTask, tid1)
            assert row is not None
            assert row.status == "COMPLETED" and row.control_state == "FINISHED"
        assert await control_store.get_state(tid1) == "FINISHED"

        # B) abort 持行锁先收口 ABORTED；并发 finalize 等到锁后保持 DB/Redis 一致。
        fx2 = await _create_run_fixture(f"{sfx}-b", exec_status="PASSED")
        pid2, did2, tid2 = _remember(fx2)
        orig_sched_metrics = scheduler_module.compute_task_metrics
        paused2 = asyncio.Event()
        release2 = asyncio.Event()
        first2 = True

        async def _scheduler_metrics_pause(db: Any, task: Any) -> Any:
            nonlocal first2
            if first2:
                first2 = False
                paused2.set()
                await release2.wait()
            return await orig_sched_metrics(db, task)

        monkeypatch.setattr(
            scheduler_module, "compute_task_metrics", _scheduler_metrics_pause
        )
        try:
            abort_task2 = asyncio.create_task(_abort_with_ctx(pid2, did2, tid2))
            assert await asyncio.wait_for(paused2.wait(), timeout=5.0)
            finalize_task2 = asyncio.create_task(queue_module.finalize_task(tid2))
            await asyncio.sleep(0.05)
            assert finalize_task2.done() is False
            release2.set()
            abort_result2, finalize_result2 = await asyncio.gather(
                abort_task2, finalize_task2, return_exceptions=True
            )
        finally:
            monkeypatch.setattr(
                scheduler_module, "compute_task_metrics", orig_sched_metrics
            )
        assert not isinstance(abort_result2, BaseException), repr(abort_result2)
        assert not isinstance(finalize_result2, BaseException), repr(finalize_result2)
        async with open_bypass_session() as db:
            row2 = await db.get(BatchTask, tid2)
            assert row2 is not None
            assert row2.status == "ABORTED" and row2.control_state == "ABORTED"
        assert await control_store.get_state(tid2) == "ABORTED"

        # C) abort(no local worker) 已提交 ABORTED 后 emit 期间被 retry_failed 拉起；
        #    迟到的 abort 收尾不得把 DB/Redis 的 RUNNING 覆盖回 ABORTED。
        fx3 = await _create_run_fixture(f"{sfx}-c", exec_status="FAIL")
        pid3, did3, tid3 = _remember(fx3)
        orig_emit = scheduler_module.emit_task_terminal_notification
        emit_entered = asyncio.Event()
        emit_release = asyncio.Event()
        emit_paused = False

        async def _emit_paused(task: Any, metrics: Any = None) -> None:
            nonlocal emit_paused
            if not emit_paused and int(task.id) == tid3:
                emit_paused = True
                emit_entered.set()
                await emit_release.wait()
            await orig_emit(task, metrics)

        monkeypatch.setattr(
            scheduler_module, "emit_task_terminal_notification", _emit_paused
        )
        try:
            abort_task3 = asyncio.create_task(_abort_with_ctx(pid3, did3, tid3))
            assert await asyncio.wait_for(emit_entered.wait(), timeout=5.0)
            # abort 已提交 DB ABORTED 且 Redis=ABORTED；另一连接显式重试失败拉起。
            async with open_bypass_session() as db:
                mid_row = await db.get(BatchTask, tid3)
                assert mid_row is not None and mid_row.status == "ABORTED"
            assert await control_store.get_state(tid3) == "ABORTED"
            retry_started = await queue_module.request_task_start(
                tid3, retry_failed=True
            )
            assert retry_started is True
            emit_release.set()
            abort_result3 = await abort_task3
        finally:
            monkeypatch.setattr(
                scheduler_module, "emit_task_terminal_notification", orig_emit
            )
        assert abort_result3 is None
        async with open_bypass_session() as db:
            row3 = await db.get(BatchTask, tid3)
            assert row3 is not None
            assert row3.status == "RUNNING" and row3.control_state == "RUNNING"
            queued = int(
                await db.scalar(
                    select(func.count())
                    .select_from(ExecutionRecord)
                    .where(
                        ExecutionRecord.task_id == tid3,
                        ExecutionRecord.status == "QUEUED",
                    )
                )
                or 0
            )
            assert queued >= 1
        assert await control_store.get_state(tid3) == "RUNNING", (
            "retry_failed 已拉起 RUNNING，迟到的 abort 不得把控制面覆盖回 ABORTED"
        )

        # D) finalize commit 失败（真实双连接：abort 正在等待行锁）不得产生反向补偿分裂。
        fx4 = await _create_run_fixture(f"{sfx}-d", exec_status="PASSED")
        pid4, did4, tid4 = _remember(fx4)
        orig_open = queue_module.open_bypass_session
        orig_metrics4 = queue_module.compute_task_metrics
        paused4 = asyncio.Event()
        release4 = asyncio.Event()
        first4 = True

        class _FailCommitSession:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            async def commit(self) -> None:
                raise RuntimeError("simulated finalize commit failure")

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        @contextlib.asynccontextmanager
        async def _open_fail():
            async with orig_open() as inner:
                yield _FailCommitSession(inner)

        async def _queue_metrics_pause4(db: Any, task: Any) -> Any:
            nonlocal first4
            if first4:
                first4 = False
                paused4.set()
                await release4.wait()
            return await orig_metrics4(db, task)

        monkeypatch.setattr(queue_module, "open_bypass_session", _open_fail)
        monkeypatch.setattr(
            queue_module, "compute_task_metrics", _queue_metrics_pause4
        )
        try:
            finalize_task4 = asyncio.create_task(queue_module.finalize_task(tid4))
            assert await asyncio.wait_for(paused4.wait(), timeout=5.0)
            abort_task4 = asyncio.create_task(_abort_with_ctx(pid4, did4, tid4))
            await asyncio.sleep(0.05)
            assert abort_task4.done() is False
            release4.set()
            finalize_result4, abort_result4 = await asyncio.gather(
                finalize_task4, abort_task4, return_exceptions=True
            )
        finally:
            monkeypatch.setattr(queue_module, "open_bypass_session", orig_open)
            monkeypatch.setattr(
                queue_module, "compute_task_metrics", orig_metrics4
            )
        assert isinstance(finalize_result4, RuntimeError), repr(finalize_result4)
        assert not isinstance(abort_result4, BaseException), repr(abort_result4)
        async with open_bypass_session() as db:
            row4 = await db.get(BatchTask, tid4)
            assert row4 is not None
            assert row4.status == "ABORTED" and row4.control_state == "ABORTED"
        assert await control_store.get_state(tid4) == "ABORTED", (
            "finalize commit 失败后不得把控制面残留/回退成 RUNNING"
        )
    finally:
        for tid, cid in created:
            await _cleanup_run_fixture(tid, cid)
        await _purge_audits_after(max_audit)
