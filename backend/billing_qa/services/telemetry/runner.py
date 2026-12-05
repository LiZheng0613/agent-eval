"""Telemetry 采集执行器：把 SPI 结果转换为冷盘多轨补丁。"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime
from typing import Any

from billing_qa.services.telemetry.base import (
    TelemetryCollectContext,
    TelemetryCollectResult,
    TurnInputSnapshot,
    TurnTelemetryPatch,
)
from billing_qa.services.telemetry.client import managed_client
from billing_qa.services.telemetry.registry import create_telemetry_provider


def provider_settings(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return row
    return {
        "provider_type": getattr(row, "provider_type", "GENERIC_HTTP"),
        "base_url": getattr(row, "base_url", ""),
        "auth_config": getattr(row, "auth_config", None),
        "collector_config": getattr(row, "collector_config", None) or {},
        "sync_timeout_seconds": getattr(row, "sync_timeout_seconds", 3.0) or 3.0,
        "async_retry_delays": getattr(row, "async_retry_delays", None),
        "is_active": bool(getattr(row, "is_active", True)),
    }


def build_turn_snapshots(turns: list[Any]) -> tuple[TurnInputSnapshot, ...]:
    def _get(item: Any, key: str, default: Any = None) -> Any:
        if isinstance(item, dict):
            return item.get(key, default)
        return getattr(item, key, default)

    snapshots: list[TurnInputSnapshot] = []
    for turn in turns:
        created = _get(turn, "created_at") or datetime.now()
        snapshots.append(
            TurnInputSnapshot(
                turn_index=int(_get(turn, "turn_index", 0) or 0),
                query=str(_get(turn, "query", "") or ""),
                final_answer=_get(turn, "final_answer"),
                session_id=_get(turn, "session_id"),
                started_at=created,
                finished_at=created,
                request_payload=_get(turn, "request_payload"),
                response_metadata=_get(turn, "response_raw"),
            )
        )
    return tuple(snapshots)


def build_context(
    *,
    execution_id: int,
    trace_uid: str,
    project_id: int,
    session_id: str | None,
    started_at: datetime,
    finished_at: datetime | None,
    hook_variables: dict[str, Any] | None,
    request_variables: dict[str, Any] | None,
    binding_config: dict[str, Any] | None,
    provider_config: dict[str, Any] | None,
    turns: list[Any],
    http_client: Any,
) -> TelemetryCollectContext:
    return TelemetryCollectContext(
        execution_id=execution_id,
        trace_uid=trace_uid,
        project_id=project_id,
        session_id=session_id,
        started_at=started_at,
        finished_at=finished_at,
        hook_variables=dict(hook_variables or {}),
        request_variables=dict(request_variables or {}),
        binding_config=dict(binding_config or {}),
        provider_config=dict(provider_config or {}),
        turns=build_turn_snapshots(turns),
        http_client=http_client,
    )


async def collect_session_sync(
    row: Any,
    ctx_factory,
    *,
    timeout_seconds: float | None = None,
) -> TelemetryCollectResult:
    """阶段 A：严格超时执行同步轨道采集；异常由调用方统一降级。"""
    settings = provider_settings(row)
    provider = create_telemetry_provider(
        str(settings["provider_type"]), settings.get("collector_config") or {}
    )
    timeout = float(
        timeout_seconds
        if timeout_seconds is not None
        else settings.get("sync_timeout_seconds") or 3.0
    )
    async with managed_client(
        base_url=str(settings["base_url"]),
        auth_config=settings.get("auth_config"),
        timeout_seconds=max(timeout, 1.0),
        verify_ssl=bool(settings.get("verify_ssl", True)),
    ) as client:
        ctx = ctx_factory(client)
        return await asyncio.wait_for(provider.collect_session_sync(ctx), timeout=timeout)


async def collect_turns_async(
    row: Any,
    ctx_factory,
    *,
    timeout_seconds: float = 30.0,
) -> TelemetryCollectResult:
    """阶段 B：异步详情采集（超时由调度器控制，异常统一收敛）。"""
    settings = provider_settings(row)
    provider = create_telemetry_provider(
        str(settings["provider_type"]), settings.get("collector_config") or {}
    )
    async with managed_client(
        base_url=str(settings["base_url"]),
        auth_config=settings.get("auth_config"),
        timeout_seconds=timeout_seconds,
        verify_ssl=bool(settings.get("verify_ssl", True)),
    ) as client:
        ctx = ctx_factory(client)
        return await asyncio.wait_for(
            provider.collect_turns_async(ctx), timeout=timeout_seconds
        )


def patches_to_payload(
    patches: list[TurnTelemetryPatch],
) -> dict[str, Any]:
    """把插件补丁转换成 ``.json.zst`` 的 turns.{idx}.telemetry_tracks 结构。"""
    turns: dict[str, Any] = {}
    for patch in patches:
        track_map = {
            key: asdict(track) for key, track in patch.tracks.items() if track
        }
        if not track_map:
            continue
        existing = turns.setdefault(str(int(patch.turn_index)), {"telemetry_tracks": {}})
        existing["telemetry_tracks"].update(track_map)
        if patch.extra:
            existing["telemetry_extra"] = patch.extra
    return {"turns": turns}


def result_meta(
    result: TelemetryCollectResult,
    *,
    track_keys: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "status": result.status,
        "partial": result.is_partial,
        "reason": result.reason,
        "tracks": track_keys or [],
        "meta": result.meta,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }


__all__ = [
    "build_context",
    "build_turn_snapshots",
    "collect_session_sync",
    "collect_turns_async",
    "patches_to_payload",
    "provider_settings",
    "result_meta",
]
