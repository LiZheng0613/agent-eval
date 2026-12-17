"""R1-WP04 回归：统一审批通过的 L2 资产发布补发领域事件（R1-A36）。"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, select
from test_unified_approvals import _admin, _project_info, _qa_lead

from agent_eval.core.context import ProjectInfo, current_project_var
from agent_eval.db.session import open_bypass_session
from agent_eval.models.approval import ApprovalRequest
from agent_eval.models.candidate import Caliber
from agent_eval.models.notification import NotificationDelivery, NotificationEvent
from agent_eval.models.prompt_template import PromptTemplate, PromptTemplateVersion
from agent_eval.services.approvals import ApprovalService
from agent_eval.services.asset_collaboration import (
    CALIBER_SPEC,
    emit_domain_publish_event,
    publish_asset_to_domain,
)

pytestmark = pytest.mark.asyncio


async def _cleanup_events(resource_ids: list[str]) -> None:
    async with open_bypass_session() as db:
        event_ids = list(
            (
                await db.execute(
                    select(NotificationEvent.id).where(
                        NotificationEvent.resource_type.in_(
                            ["caliber", "prompt_template"]
                        ),
                        NotificationEvent.resource_id.in_(resource_ids or ["-1"]),
                    )
                )
            ).scalars().all()
        )
        if event_ids:
            await db.execute(
                delete(NotificationDelivery).where(
                    NotificationDelivery.event_id.in_([int(i) for i in event_ids])
                )
            )
            await db.execute(
                delete(NotificationEvent).where(
                    NotificationEvent.id.in_([int(i) for i in event_ids])
                )
            )
        await db.commit()


async def test_a36_approval_asset_publish_emits_events_once_and_direct_is_idempotent() -> None:
    admin = await _admin()
    qa_lead = await _qa_lead()
    dev = await _project_info("ask-bill-dev")
    suffix = uuid.uuid4().hex[:8]
    caliber_key = f"R1A36-CAL-{suffix}"
    direct_key = f"R1A36-DIRECT-{suffix}"
    prompt_code = f"R1A36-PROMPT-{suffix}"
    created_caliber_ids: list[int] = []
    created_prompt_ids: list[int] = []
    approval_ids: list[int] = []
    event_resource_ids: list[str] = []
    svc = ApprovalService()
    try:
        # 1) Caliber 首次发布（审批路径）-> asset.domain_created，仅 1 条。
        async with open_bypass_session() as db:
            source = Caliber(
                key=caliber_key,
                name="R1A36 口径",
                definition="v1",
                project_id=dev.id,
                domain_id=None,
            )
            db.add(source)
            await db.commit()
            source_id = int(source.id)
            created_caliber_ids.append(source_id)

        rows = await svc.submit(
            kind="ASSET_PUBLISH",
            payload={"resource_type": "caliber", "resource_id": source_id},
            user=admin,
            project=dev,
        )
        approval_id = int(rows[0].id)
        approval_ids.append(approval_id)
        await svc.approve(approval_id, user=qa_lead)
        async with open_bypass_session() as db:
            approval_row = await db.get(ApprovalRequest, approval_id)
            assert approval_row is not None
            assert approval_row.status == "APPROVED"
            target_id = int(approval_row.result_resource_id or 0)
            assert target_id > 0
            created_caliber_ids.append(target_id)
            event_resource_ids.append(str(target_id))
            events = list(
                (
                    await db.execute(
                        select(NotificationEvent).where(
                            NotificationEvent.event_type == "asset.domain_created",
                            NotificationEvent.resource_type == "caliber",
                            NotificationEvent.resource_id == str(target_id),
                        )
                    )
                ).scalars().all()
            )
        assert len(events) == 1
        created_event = events[0]
        assert (created_event.payload_json or {}).get("action") == "created"
        assert (created_event.payload_json or {}).get("source_id") == source_id
        assert (created_event.event_uid or "").startswith("evt_ap_")
        assert len(created_event.event_uid or "") <= 64

        # 2) 覆盖发布（审批路径）-> asset.domain_updated。
        async with open_bypass_session() as db:
            source = await db.get(Caliber, source_id)
            assert source is not None
            source.definition = "v2"
            await db.commit()
        rows = await svc.submit(
            kind="ASSET_PUBLISH",
            payload={
                "resource_type": "caliber",
                "resource_id": source_id,
                "overwrite_existing": True,
            },
            user=admin,
            project=dev,
        )
        approval_id = int(rows[0].id)
        approval_ids.append(approval_id)
        await svc.approve(approval_id, user=qa_lead)
        async with open_bypass_session() as db:
            updated_events = list(
                (
                    await db.execute(
                        select(NotificationEvent).where(
                            NotificationEvent.event_type == "asset.domain_updated",
                            NotificationEvent.resource_type == "caliber",
                            NotificationEvent.resource_id == str(target_id),
                        )
                    )
                ).scalars().all()
            )
        assert len(updated_events) == 1
        assert (updated_events[0].payload_json or {}).get("target_version") == 2

        # 3) Prompt 发布（审批路径）-> prompt.publish_domain。
        async with open_bypass_session() as db:
            template = PromptTemplate(
                code=prompt_code,
                name="R1A36 Prompt",
                template_type="LLM_JUDGE",
                current_version=1,
                project_id=dev.id,
                domain_id=None,
            )
            db.add(template)
            await db.flush()
            db.add(
                PromptTemplateVersion(
                    template_id=template.id,
                    version=1,
                    content="hello {{question}}",
                    variables=["question"],
                    changelog="v1",
                    project_id=dev.id,
                    domain_id=None,
                )
            )
            await db.commit()
            template_id = int(template.id)
            created_prompt_ids.append(template_id)
        rows = await svc.submit(
            kind="ASSET_PUBLISH",
            payload={"resource_type": "prompt_template", "resource_id": template_id},
            user=admin,
            project=dev,
        )
        approval_id = int(rows[0].id)
        approval_ids.append(approval_id)
        await svc.approve(approval_id, user=qa_lead)
        async with open_bypass_session() as db:
            approval_row = await db.get(ApprovalRequest, approval_id)
            assert approval_row is not None
            target_prompt_id = int(approval_row.result_resource_id or 0)
            assert target_prompt_id > 0
            created_prompt_ids.append(target_prompt_id)
            event_resource_ids.append(str(target_prompt_id))
            prompt_events = list(
                (
                    await db.execute(
                        select(NotificationEvent).where(
                            NotificationEvent.event_type == "prompt.publish_domain",
                            NotificationEvent.resource_type == "prompt_template",
                            NotificationEvent.resource_id == str(target_prompt_id),
                        )
                    )
                ).scalars().all()
            )
        assert len(prompt_events) == 1

        # 4) 直接发布路径同样发射 1 条，且相同 event_uid 重放不重复。
        async with open_bypass_session() as db:
            direct_source = Caliber(
                key=direct_key,
                name="R1A36 直发口径",
                definition="direct",
                project_id=dev.id,
                domain_id=None,
            )
            db.add(direct_source)
            await db.commit()
            direct_source_id = int(direct_source.id)
            created_caliber_ids.append(direct_source_id)

        project_info = ProjectInfo(
            id=int(dev.id),
            code=dev.code,
            stage=dev.stage,
            domain_id=int(dev.domain_id),
        )
        async with open_bypass_session() as db:
            project_token = current_project_var.set(project_info)
            try:
                direct_target = await publish_asset_to_domain(
                    db, CALIBER_SPEC, direct_source_id, admin, commit=True
                )
                direct_target_id = int(direct_target.id)
                created_caliber_ids.append(direct_target_id)
                event_resource_ids.append(str(direct_target_id))
            finally:
                current_project_var.reset(project_token)

        async with open_bypass_session() as db:
            direct_events = list(
                (
                    await db.execute(
                        select(NotificationEvent).where(
                            NotificationEvent.event_type == "asset.domain_created",
                            NotificationEvent.resource_type == "caliber",
                            NotificationEvent.resource_id == str(direct_target_id),
                        )
                    )
                ).scalars().all()
            )
            assert len(direct_events) == 1
            direct_event = direct_events[0]
            # 确定性 event_uid：相同发布元信息重放不新增第二条事件。
            replay_info = {
                "event_type": "asset.domain_created",
                "action": "created",
                "resource_type": "caliber",
                "label": CALIBER_SPEC.label,
                "project_id": int(dev.id),
                "domain_id": int(dev.domain_id),
                "target_id": direct_target_id,
                "target_version": 1,
                "source_id": direct_source_id,
                "code": direct_key,
                "event_uid": direct_event.event_uid,
            }
        replayed_id = await emit_domain_publish_event(replay_info, actor=admin)
        assert replayed_id == int(direct_event.id)
        async with open_bypass_session() as db:
            assert (
                await db.scalar(
                    select(NotificationEvent.id)
                    .where(
                        NotificationEvent.event_type == "asset.domain_created",
                        NotificationEvent.resource_type == "caliber",
                        NotificationEvent.resource_id == str(direct_target_id),
                    )
                    .with_only_columns(NotificationEvent.id)
                )
            ) is not None
            count = len(
                list(
                    (
                        await db.execute(
                            select(NotificationEvent.id).where(
                                NotificationEvent.event_type == "asset.domain_created",
                                NotificationEvent.resource_type == "caliber",
                                NotificationEvent.resource_id == str(direct_target_id),
                            )
                        )
                    ).scalars().all()
                )
            )
            assert count == 1
    finally:
        await _cleanup_events(event_resource_ids)
        async with open_bypass_session() as db:
            if approval_ids:
                await db.execute(
                    delete(ApprovalRequest).where(ApprovalRequest.id.in_(approval_ids))
                )
            if created_prompt_ids:
                await db.execute(
                    delete(PromptTemplateVersion).where(
                        PromptTemplateVersion.template_id.in_(created_prompt_ids)
                    )
                )
                await db.execute(
                    delete(PromptTemplate).where(
                        PromptTemplate.id.in_(created_prompt_ids)
                    )
                )
            if created_caliber_ids:
                await db.execute(
                    delete(Caliber).where(Caliber.id.in_(created_caliber_ids))
                )
            await db.commit()
