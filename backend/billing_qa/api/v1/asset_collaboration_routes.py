"""L2 资产统一协作路由（ARCH-001 §4.2）：按 AssetSpec 为各类资产挂载同一组端点。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from billing_qa.core.authz import require_permission
from billing_qa.core.context import CurrentUser
from billing_qa.core.security import get_current_user
from billing_qa.db.session import get_db
from billing_qa.schemas.common import MessageResponse
from billing_qa.services.asset_collaboration import (
    AssetSpec,
    asset_impact,
    collaboration_fields,
    deprecate_asset,
    fork_asset,
    promote_to_platform,
    publish_asset_to_domain,
    request_publish_asset,
    sync_upstream_asset,
    upstream_status,
)


class AssetForkRequest(BaseModel):
    code: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=128)


class AssetPublishRequest(BaseModel):
    overwrite_existing: bool = False


async def decorate_collaboration(db: AsyncSession, spec: AssetSpec, rows: list[Any], payloads: list[dict]) -> list[dict]:
    """为列表 / 详情响应补充遮蔽状态字段（upstream_updated / upstream_version 等）。"""
    status = await upstream_status(db, spec, rows) if rows else {}
    result: list[dict] = []
    for row, payload in zip(rows, payloads, strict=False):
        result.append({**payload, **collaboration_fields(row, spec, status.get(int(row.id)))})
    return result


def register_collaboration_routes(
    router: APIRouter,
    spec: AssetSpec,
    *,
    serialize,
    path_prefix: str = "",
    include: frozenset[str] | None = None,
) -> None:
    """``serialize(asset) -> dict`` 由各资产路由提供（负责密钥掩码等资产特定序列化）。

    ``include`` 选择挂载的端点子集（impact / fork / publish / request_publish / sync / promote / deprecate），
    默认全部；Prompt 复用既有 fork / publish / request-publish 端点，仅挂载补齐项。
    """
    wanted = include or frozenset(
        {"impact", "fork", "publish", "request_publish", "sync", "promote", "deprecate"}
    )
    routes_before = len(router.routes)

    @router.get(f"{path_prefix}/{{asset_id}}/impact", summary=f"{spec.label}跨阶段影响面预检")
    async def _impact(
        asset_id: int,
        db: AsyncSession = Depends(get_db),
        user: CurrentUser = Depends(get_current_user),
    ) -> dict:
        return await asset_impact(db, spec, asset_id)

    @router.post(
        f"{path_prefix}/{{asset_id}}/fork",
        status_code=201,
        summary=f"派生{spec.label}为当前阶段私有副本（脱敏）",
        dependencies=[Depends(require_permission(spec.write_perm))],
    )
    async def _fork(
        asset_id: int,
        request: Request,
        db: AsyncSession = Depends(get_db),
        user: CurrentUser = Depends(get_current_user),
        payload: AssetForkRequest | None = None,
    ) -> dict:
        asset = await fork_asset(
            db, spec, asset_id, user, target_code=payload.code if payload else None, target_name=payload.name if payload else None
        )
        _ = request
        return {**serialize(asset), **collaboration_fields(asset, spec)}

    @router.post(
        f"{path_prefix}/{{asset_id}}/publish-to-domain",
        summary=f"发布{spec.label}至业务域共享（需 domain:asset_write）",
        dependencies=[Depends(require_permission(spec.write_perm))],
    )
    async def _publish(
        asset_id: int,
        payload: AssetPublishRequest | None = None,
        db: AsyncSession = Depends(get_db),
        user: CurrentUser = Depends(get_current_user),
    ) -> dict:
        asset = await publish_asset_to_domain(db, spec, asset_id, user, overwrite=bool(payload.overwrite_existing) if payload else False)
        return {**serialize(asset), **collaboration_fields(asset, spec)}

    @router.post(
        f"{path_prefix}/{{asset_id}}/request-publish",
        response_model=MessageResponse,
        summary=f"请求将{spec.label}采纳发布至业务域共享",
        dependencies=[Depends(require_permission(spec.write_perm))],
    )
    async def _request_publish(
        asset_id: int,
        db: AsyncSession = Depends(get_db),
        user: CurrentUser = Depends(get_current_user),
    ) -> MessageResponse:
        await request_publish_asset(db, spec, asset_id, user)
        return MessageResponse(message=f"已提醒同业务域负责人采纳发布{spec.label}")

    @router.post(
        f"{path_prefix}/{{asset_id}}/sync-upstream",
        summary=f"吸收上游业务域最新{spec.label}（遮蔽告警后的 Diff 吸收）",
        dependencies=[Depends(require_permission(spec.write_perm))],
    )
    async def _sync(
        asset_id: int,
        db: AsyncSession = Depends(get_db),
        user: CurrentUser = Depends(get_current_user),
    ) -> dict:
        outcome = await sync_upstream_asset(db, spec, asset_id, user)
        asset = outcome["asset"]
        return {
            **serialize(asset),
            **collaboration_fields(asset, spec),
            "changed_fields": outcome["changed_fields"],
            "upstream_version": outcome["upstream_version"],
        }

    @router.post(
        f"{path_prefix}/{{asset_id}}/promote-platform",
        summary=f"DOMAIN → PLATFORM 提升{spec.label}（多域主管申请，超管执行）",
        dependencies=[Depends(require_permission(spec.write_perm))],
    )
    async def _promote(
        asset_id: int,
        db: AsyncSession = Depends(get_db),
        user: CurrentUser = Depends(get_current_user),
    ) -> dict:
        return await promote_to_platform(db, spec, asset_id, user)

    @router.post(
        f"{path_prefix}/{{asset_id}}/deprecate",
        summary=f"软废弃{spec.label}（存在活跃引用时唯一允许的下线方式）",
        dependencies=[Depends(require_permission(spec.write_perm))],
    )
    async def _deprecate(
        asset_id: int,
        db: AsyncSession = Depends(get_db),
        user: CurrentUser = Depends(get_current_user),
    ) -> dict:
        asset = await deprecate_asset(db, spec, asset_id, user)
        return {**serialize(asset), **collaboration_fields(asset, spec)}

    suffix_map = {
        "impact": "/impact",
        "fork": "/fork",
        "publish": "/publish-to-domain",
        "request_publish": "/request-publish",
        "sync": "/sync-upstream",
        "promote": "/promote-platform",
        "deprecate": "/deprecate",
    }
    # 仅裁剪本次调用新增且不在 include 中的路由，绝不触碰资产路由既有端点
    for key, suffix in suffix_map.items():
        if key in wanted:
            continue
        router.routes[routes_before:] = [
            route
            for route in router.routes[routes_before:]
            if not getattr(route, "path", "").endswith(suffix)
        ]