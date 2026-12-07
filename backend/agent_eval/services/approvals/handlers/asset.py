"""ARCH-009 §5.1：L2 共享资产发布 / 平台提升审批 Handler。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_eval.core.context import CurrentUser, ProjectInfo
from agent_eval.core.exceptions import (
    AppError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from agent_eval.models.enums import ApprovalKind
from agent_eval.services.approvals.handlers.base import (
    ApprovalDraft,
    ApprovalHandler,
    ReviewAction,
    canonical_hash,
    redact_payload,
)
from agent_eval.services.asset_collaboration import (
    _apply_secret_strip,
    _bind_specs,
    _copy_columns,
    _is_loopback_url,
    _is_model_spec,
    _target_has_live_model,
    asset_impact,
    promote_to_platform,
    publish_asset_to_domain,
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


def _preview(asset: Any, spec: Any) -> dict[str, Any]:
    data = _copy_columns(asset)
    _apply_secret_strip(data, spec)
    return redact_payload(data)


def _loopback_fields(asset: Any) -> list[str]:
    return [
        field
        for field in ("base_url", "endpoint_url")
        if _is_loopback_url(getattr(asset, field, None))
    ]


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
        asset = await db.get(spec.model, resource_id)
        if asset is None:
            raise NotFoundError("资产不存在")

        loopback = _loopback_fields(asset)
        if loopback:
            raise ValidationError(
                f"资产包含回环地址字段 {', '.join(loopback)}，禁止发布 / 提升"
            )

        if kind == ApprovalKind.ASSET_PUBLISH.value:
            if asset.project_id is None or int(asset.project_id) != int(project.id):
                raise ValidationError("仅本阶段私有资产可以申请发布至业务域")
            domain_id = int(project.domain_id)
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
        detail = {
            "overwrite_existing": overwrite,
            "target_existing_id": target_existing_id,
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
            "single_active_conflict": single_active_conflict,
            "changelog": str(payload.get("changelog") or "")[:512] or None,
            "source_preview": _preview(asset, spec),
            "target_existing_preview": (
                _preview(existing, spec) if existing is not None else None
            ),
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
                source_hash=canonical_hash(_preview(asset, spec)),
                dedupe_key=dedupe,
                detail_json=detail,
                submit_note=payload.get("note"),
            )
        ]

    async def stale(self, db: AsyncSession, approval: Any) -> bool:
        _ensure_bindings()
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
            current = canonical_hash(_preview(asset, spec))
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
        )
        return int(target.id) if target is not None else None

    @staticmethod
    def _apply_patch(asset: Any, spec: Any, patch: dict[str, Any]) -> None:
        from agent_eval.core.crypto import encrypt_value

        if _is_model_spec(spec):
            for field in ("api_key", "serve_password"):
                raw = patch.get(field)
                if raw:
                    setattr(asset, f"{field}_encrypted", encrypt_value(str(raw)))
                    if hasattr(asset, "is_active"):
                        asset.is_active = True
        if spec.resource == "telemetry_provider" and isinstance(
            patch.get("auth_config"), dict
        ):
            from agent_eval.services.asset_collaboration import _encrypt_auth_tree

            asset.auth_config = _encrypt_auth_tree(patch["auth_config"])
            if hasattr(asset, "is_active"):
                asset.is_active = True


__all__ = ["AssetHandler"]
