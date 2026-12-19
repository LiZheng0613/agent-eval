"""ARCH-009 §5.1：L2 共享资产发布 / 平台提升审批 Handler。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.asset_scope import can_manage_domain_assets
from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import (
    AppError,
    ApprovalSourceStaleError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.core.project_scope import compute_project_permissions
from agent_eval.models.enums import ApprovalKind
from agent_eval.models.workspace import AgentDomain, Project
from agent_eval.services.approvals.handlers.base import (
    ApprovalDraft,
    ApprovalHandler,
    ReviewAction,
    canonical_hash,
    inactive_scope_reason,
    redact_payload,
)
from agent_eval.services.asset_collaboration import (
    _apply_secret_strip,
    _bind_specs,
    _copy_columns,
    _is_loopback_url,
    _is_model_spec,
    _latest_prompt_version_row,
    _target_has_live_model,
    asset_impact,
    lock_asset_row,
    promote_to_platform,
    publish_asset_to_domain,
    resolve_prompt_domain_publish_target,
)

_BINDING_DONE = False


def _ensure_bindings() -> None:
    global _BINDING_DONE
    if not _BINDING_DONE:
        _bind_specs()
        _BINDING_DONE = True


def _specs() -> dict[str, Any]:
    from agent_eval.models.prompt_template import PromptTemplate
    from agent_eval.services.asset_collaboration import (
        CALIBER_SPEC,
        CAPABILITY_SPEC,
        MODEL_SPEC,
        TELEMETRY_SPEC,
        AssetSpec,
    )

    prompt_spec = AssetSpec(
        model=PromptTemplate,
        label="Prompt 模板",
        code_attr="code",
        write_perm="prompt:write",
        resource="prompt_template",
        version_attr="current_version",
    )
    return {
        spec.resource: spec
        for spec in (
            CALIBER_SPEC,
            CAPABILITY_SPEC,
            MODEL_SPEC,
            TELEMETRY_SPEC,
            prompt_spec,
        )
    }


async def _preview(db: AsyncSession, asset: Any, spec: Any) -> dict[str, Any]:
    data = _copy_columns(asset)
    _apply_secret_strip(data, spec)
    if spec.resource == "prompt_template":
        # ARCH-009 R2-P1-01：Prompt 的正文 / 变量 / 变更说明存于不可变版本行，
        # 必须纳入预览与 source_hash，否则改正文不升版本时审批人看不到差异。
        version_row = await _latest_prompt_version_row(db, asset)
        if version_row is not None:
            data["content"] = version_row.content
            data["variables"] = version_row.variables
            data["changelog"] = version_row.changelog
            data["version"] = int(version_row.version)
    return redact_payload(data)


def _loopback_fields(asset: Any) -> list[str]:
    return [
        field
        for field in ("base_url", "endpoint_url", "serve_url")
        if _is_loopback_url(getattr(asset, field, None))
    ]


async def _capability_warnings(db: AsyncSession, asset: Any) -> list[str]:
    """ANTI-P1-05 / R2-P1-01：Capability 绑定数据源完整性提示（QA 可读）。"""
    from agent_eval.models.capability import DataSource

    warnings: list[str] = []
    source_code = str(getattr(asset, "source_code", None) or "").strip() or None
    source_id = getattr(asset, "source_id", None)
    if not source_code and source_id is not None:
        data_source = await db.get(DataSource, int(source_id))
        if data_source is None:
            warnings.append("绑定的私有数据源不存在，发布后需在目标域补齐同名数据源")
        else:
            source_code = str(data_source.code)
    if not source_code:
        warnings.append("未声明逻辑数据源编码（source_code），跨阶段执行将无法就近路由")
    elif source_id is not None:
        data_source = await db.get(DataSource, int(source_id))
        if data_source is not None and str(data_source.code) != source_code:
            warnings.append(
                f"物理数据源编码 {data_source.code} 与逻辑编码 {source_code} 不一致"
            )
    status = str(getattr(asset, "status", "") or "").upper()
    if status != "CERTIFIED":
        warnings.append(f"取数能力当前状态为 {status or 'UNKNOWN'}，尚未认证")
    return warnings


class AssetHandler(ApprovalHandler):
    kinds = frozenset(
        {ApprovalKind.ASSET_PUBLISH.value, ApprovalKind.ASSET_PROMOTE_PLATFORM.value}
    )

    async def prepare(
        self,
        db: AsyncSession,
        *,
        kind: str,
        payload: dict[str, Any],
        user: CurrentUser,
        project: ProjectInfo | None,
    ) -> list[ApprovalDraft]:
        _ensure_bindings()
        specs = _specs()
        resource_type = str(payload.get("resource_type") or "").strip()
        spec = specs.get(resource_type)
        if spec is None:
            raise ValidationError("不支持的资产类型")
        resource_id = payload.get("resource_id")
        if not isinstance(resource_id, int):
            raise ValidationError("resource_id 必填")
        if project is None:
            raise ValidationError("缺少项目上下文，无法提交资产审批")
        # A-04：停用项目或停用业务域禁止提交 / 重提资产审批。
        project_row = await db.get(Project, int(project.id))
        if project_row is None or not project_row.is_active:
            raise ConflictError("项目不存在或已停用，不能提交资产审批")
        domain_row = await db.get(AgentDomain, int(project_row.domain_id))
        if domain_row is None or not domain_row.is_active:
            raise ConflictError("所属业务域不存在或已停用，不能提交资产审批")
        asset = await db.get(spec.model, resource_id)
        if asset is None:
            raise NotFoundError("资产不存在")
        if getattr(asset, "deprecated_at", None) is not None:
            raise ValidationError("已废弃资产不能申请发布 / 提升")

        loopback = _loopback_fields(asset)
        if loopback:
            raise ValidationError(
                f"资产包含回环地址字段 {', '.join(loopback)}，禁止发布 / 提升"
            )

        if kind == ApprovalKind.ASSET_PUBLISH.value:
            if asset.project_id is None or int(asset.project_id) != int(project.id):
                raise ValidationError("仅本阶段私有资产可以申请发布至业务域")
            # ANTI-P1-01：发起前提——申请人必须持有对应模块写权，不能把越权决策
            # 成本转嫁给审批人。
            perms, _ = await compute_project_permissions(db, user, project_row)
            if spec.write_perm not in perms:
                raise ForbiddenError(f"申请发布需要 {spec.write_perm} 权限")
            domain_id = int(project.domain_id)
            if spec.resource == "prompt_template":
                # A2-01：审批预检与直办发布同口径，先解析同域 forked_from_id 血缘父模板，
                # 未命中再回退按 code 查找，避免改名 fork 展示错误的目标资产。
                existing, _lineage_parent = await resolve_prompt_domain_publish_target(
                    db, asset, domain_id
                )
            else:
                existing = (
                    await db.execute(
                        select(spec.model).where(
                            spec.model.project_id.is_(None),  # type: ignore[attr-defined]
                            spec.model.domain_id == domain_id,  # type: ignore[attr-defined]
                            getattr(spec.model, spec.code_attr)
                            == str(getattr(asset, spec.code_attr)),
                        )
                    )
                ).scalar_one_or_none()
            impact = await asset_impact(db, spec, resource_id)
            target_scope = "DOMAIN"
            target_domain_id = domain_id
            target_project_id = None
            dedupe = f"ASSET_PUB:{resource_type}:{resource_id}:D:{domain_id}"
            title = f"共享资产发布申请 · {spec.label} {getattr(asset, spec.code_attr)}"
            summary = (
                f"{user.username} 申请将 {spec.label} {getattr(asset, spec.code_attr)}"
                " 发布至业务域共享"
            )
        else:
            if asset.project_id is not None or asset.domain_id is None:
                raise ValidationError("仅业务域共享资产可以申请提升至平台")
            if int(asset.domain_id) != int(project.domain_id):
                raise ForbiddenError("只能提升本业务域共享资产")
            # ANTI-P1-01：平台提升的发起前提是持源域 domain:asset_write。
            if not await can_manage_domain_assets(db, user, int(asset.domain_id)):
                raise ForbiddenError("申请平台提升需要源域 domain:asset_write 权限")
            existing = (
                await db.execute(
                    select(spec.model).where(  # type: ignore[attr-defined]
                        getattr(spec.model, spec.code_attr)
                        == str(getattr(asset, spec.code_attr)),
                        spec.model.project_id.is_(None),  # type: ignore[attr-defined]
                        spec.model.domain_id.is_(None),  # type: ignore[attr-defined]
                    )
                )
            ).scalar_one_or_none()
            impact = await asset_impact(db, spec, resource_id)
            target_scope = "PLATFORM"
            target_domain_id = None
            target_project_id = None
            dedupe = f"ASSET_PROM:{resource_type}:{resource_id}:PLATFORM"
            title = f"平台共享提升申请 · {spec.label} {getattr(asset, spec.code_attr)}"
            summary = (
                f"{user.username} 申请将业务域共享 {spec.label}"
                f" {getattr(asset, spec.code_attr)} 提升为平台共享"
            )

        overwrite = bool(payload.get("overwrite_existing"))
        version_attr = spec.version_attr
        source_version = int(getattr(asset, version_attr, 1) or 1)
        target_existing_id = int(existing.id) if existing is not None else None
        target_domain_id_for_conflict = (
            int(project.domain_id) if kind == ApprovalKind.ASSET_PUBLISH.value else None
        )
        single_active_conflict = bool(
            _is_model_spec(spec)
            and await _target_has_live_model(
                db,
                spec,
                _copy_columns(asset),
                project_id=None,
                domain_id=target_domain_id_for_conflict,
                exclude_id=target_existing_id,
            )
        )
        source_preview = await _preview(db, asset, spec)
        target_existing_preview = (
            await _preview(db, existing, spec) if existing is not None else None
        )
        warnings: list[str] = []
        if spec.resource == "capability":
            warnings.extend(await _capability_warnings(db, asset))
        detail = {
            "overwrite_existing": overwrite,
            "target_existing_id": target_existing_id,
            "target_exists": existing is not None,
            "target_existing_version": (
                int(getattr(existing, version_attr, 1) or 1)
                if existing is not None and hasattr(existing, version_attr)
                else None
            ),
            "impact_snapshot": impact,
            "stripped_secret_fields": sorted(spec.secret_fields),
            "dependency_warnings": [
                f"该资产被 {impact['total']} 条活跃用例引用"
            ]
            if impact.get("total")
            else [],
            "warnings": warnings,
            "single_active_conflict": single_active_conflict,
            "changelog": str(payload.get("changelog") or "")[:512] or None,
            "source_preview": source_preview,
            "target_existing_preview": target_existing_preview,
        }
        if kind == ApprovalKind.ASSET_PROMOTE_PLATFORM.value:
            detail["source_scope"] = "DOMAIN"
        return [
            ApprovalDraft(
                kind=kind,
                category="ASSET",
                target_scope=target_scope,
                title=title[:255],
                summary=summary,
                resource_type=resource_type,
                resource_id=resource_id,
                resource_code=str(getattr(asset, spec.code_attr))[:128],
                source_domain_id=int(asset.domain_id) if asset.domain_id else domain_id,
                source_project_id=int(asset.project_id) if asset.project_id else None,
                target_domain_id=target_domain_id,
                target_project_id=target_project_id,
                source_version=source_version,
                source_updated_at=getattr(asset, "updated_at", None),
                source_hash=canonical_hash(source_preview),
                dedupe_key=dedupe,
                detail_json=detail,
                submit_note=payload.get("note"),
            )
        ]

    async def stale(self, db: AsyncSession, approval: Any) -> bool:
        _ensure_bindings()
        if await inactive_scope_reason(db, approval) is not None:
            return True
        spec = _specs().get(str(approval.resource_type))
        if spec is None or approval.resource_id is None:
            return True
        asset = await db.get(spec.model, int(approval.resource_id))
        if asset is None or getattr(asset, "deprecated_at", None) is not None:
            return True
        version_attr = spec.version_attr
        if approval.source_version is not None and int(
            getattr(asset, version_attr, 1) or 1
        ) != int(approval.source_version):
            return True
        if approval.source_hash:
            current = canonical_hash(await _preview(db, asset, spec))
            if current != approval.source_hash:
                return True
        return False

    async def execute(
        self,
        db: AsyncSession,
        approval: Any,
        *,
        reviewer: CurrentUser,
        action: ReviewAction,
    ) -> int | None:
        _ensure_bindings()
        spec = _specs().get(str(approval.resource_type))
        if spec is None or approval.resource_id is None:
            raise AppError("审批单关联资产类型不受支持", code="UNSUPPORTED_ASSET")
        # A-04：执行前复核源 / 目标项目与业务域仍活跃，禁止向停用租户写入资产。
        if await inactive_scope_reason(db, approval) is not None:
            raise ApprovalSourceStaleError("审批关联项目或业务域已停用，审批单已置为 STALE")
        # A-03：先持有源资产行锁并 populate_existing 重读最新行，再复核版本与摘要漂移；
        # 校验必须在任何写入之前完成，避免发布已漂移的新版本。
        locked_source = await lock_asset_row(
            db, spec, int(approval.resource_id), allow_bypass=True, required=False
        )
        if (
            locked_source is None
            or getattr(locked_source, "deprecated_at", None) is not None
        ):
            raise ApprovalSourceStaleError("源资产已删除或废弃，审批单已置为 STALE")
        version_attr = spec.version_attr
        if approval.source_version is not None and int(
            getattr(locked_source, version_attr, 1) or 1
        ) != int(approval.source_version):
            raise ApprovalSourceStaleError()
        if approval.source_hash:
            current_hash = canonical_hash(await _preview(db, locked_source, spec))
            if current_hash != approval.source_hash:
                raise ApprovalSourceStaleError()
        if approval.kind == ApprovalKind.ASSET_PROMOTE_PLATFORM.value:
            outcome = await promote_to_platform(
                db,
                spec,
                int(approval.resource_id),
                reviewer,
                credential_patch=action.credential_patch,
                confirm_no_auth=action.confirm_no_auth,
                complete_pending=False,
                current_approval_id=int(approval.id),
                # AUDIT-011：资产写入与审批单终态同事务提交
                commit=False,
            )
            return int(outcome.get("id") or 0) or None
        target = await publish_asset_to_domain(
            db,
            spec,
            int(approval.resource_id),
            reviewer,
            overwrite=bool(
                action.overwrite_existing
                or (approval.detail_json or {}).get("overwrite_existing")
            ),
            credential_patch=action.credential_patch,
            confirm_no_auth=action.confirm_no_auth,
            complete_pending=False,
            current_approval_id=int(approval.id),
            commit=False,
        )
        publish_event_info = getattr(target, "_domain_publish_event_info", None)
        if publish_event_info:
            approval._domain_publish_event_info = publish_event_info  # type: ignore[attr-defined]
        return int(target.id) if target is not None else None


__all__ = ["AssetHandler"]
