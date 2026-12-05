"""ARCH-005 WP-02：K8s 三分离探针、EventBus 自愈、JSON 日志与连接参数验收。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Self

import httpx
import pytest

from billing_qa.core import event_bus as event_bus_module
from billing_qa.core.config import settings
from billing_qa.core.control_store import control_store
from billing_qa.core.event_bus import EventBus
from billing_qa.core.logging import JsonFormatter
from billing_qa.db import session as session_module
from billing_qa.main import app

pytestmark = pytest.mark.asyncio


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        timeout=30,
    )


async def test_health_live_has_zero_external_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """/health/live 在 PG/Valkey 全挂时仍返回 200。"""

    class _BrokenSession:
        async def __aenter__(self) -> Any:
            raise RuntimeError("db down")

        async def __aexit__(self, *_args: object) -> None:
            return None

    async def _redis_down() -> bool:
        return False

    monkeypatch.setattr("billing_qa.main.SessionLocal", lambda: _BrokenSession())
    monkeypatch.setattr(control_store, "ping", _redis_down)
    async with _client() as client:
        response = await client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_health_ready_returns_503_when_shutting_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/health/ready 收到 SIGTERM 置位后立即 503，完成优雅摘流。"""
    import billing_qa.main as main_module

    async def _ping_ok() -> bool:
        return True

    monkeypatch.setattr(control_store, "ping", _ping_ok)
    main_module.mark_shutting_down()
    try:
        async with _client() as client:
            response = await client.get("/health/ready")
    finally:
        main_module._shutting_down = False
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready"}


async def test_health_ready_returns_503_when_dependency_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """依赖断开时 Readiness 返回 503，且不暴露内部细节。"""

    async def _ping_down() -> bool:
        return False

    import billing_qa.main as main_module

    main_module._shutting_down = False
    monkeypatch.setattr(control_store, "ping", _ping_down)
    async with _client() as client:
        response = await client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready"}


async def test_public_health_keeps_minimal_contract() -> None:
    """GET /health 保留 status + redis_mode，且不含缓存命中率等内部细节。"""
    async with _client() as client:
        response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {"status", "redis_mode"}
    assert body["status"] in {"ok", "degraded"}
    text = response.text.lower()
    for banned in ("hit_ratio", "cache_hits", "cache_errors", "statement_cache"):
        assert banned not in text


async def test_metrics_endpoint_reports_cluster_queue_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "metrics_enabled", True)
    async with _client() as client:
        response = await client.get("/metrics")
    assert response.status_code == 200
    body = response.text
    assert "bqb_queue_depth" in body
    assert "bqb_worker_in_flight" in body
    assert "bqb_claim_rollback_total" in body
    assert "bqb_orphan_reclaim_total" in body
    assert "bqb_cache_requests_total" in body
    assert "bqb_http_request_duration_seconds" in body


async def test_metrics_endpoint_disabled_returns_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "metrics_enabled", False)
    async with _client() as client:
        response = await client.get("/metrics")
    assert response.status_code == 404


async def test_json_logging_emits_single_line_structured_payload() -> None:
    formatter = JsonFormatter()
    record = logging.LogRecord(
        name="billing_qa.verify",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="worker %s lost lease",
        args=("w-1",),
        exc_info=None,
    )
    record.role = settings.app_role
    record.worker_id = "w-1"
    payload = json.loads(formatter.format(record))
    assert payload["level"] == "WARNING"
    assert payload["logger"] == "billing_qa.verify"
    assert payload["message"] == "worker w-1 lost lease"
    assert payload["role"] == settings.app_role
    assert payload["worker_id"] == "w-1"
    assert "\n" not in formatter.format(record)


async def test_statement_cache_size_is_passed_to_asyncpg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "postgres_statement_cache_size", 0)
    assert session_module.resolve_connect_args() == {"statement_cache_size": 0}
    monkeypatch.setattr(settings, "postgres_statement_cache_size", 100)
    assert session_module.resolve_connect_args() == {"statement_cache_size": 100}


async def test_event_bus_reconnects_after_late_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Valkey 晚于 API 启动：EventBus 后台重连后自动恢复跨实例广播。"""
    calls = {"count": 0}
    stop_listen = asyncio.Event()

    class _FakePubSub:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def subscribe(self, _channel: str) -> None:
            return None

        async def listen(self):
            await stop_listen.wait()
            if False:  # pragma: no cover - 保持 async generator 语义
                yield {}

    class _FakeClient:
        def __init__(self, *, fail_ping: bool) -> None:
            self.fail_ping = fail_ping

        async def ping(self) -> bool:
            if self.fail_ping:
                raise ConnectionError("valkey not ready")
            return True

        def pubsub(self) -> _FakePubSub:
            return _FakePubSub()

        async def aclose(self) -> None:
            return None

    def _from_url(*_args: Any, **_kwargs: Any) -> _FakeClient:
        calls["count"] += 1
        return _FakeClient(fail_ping=calls["count"] == 1)

    monkeypatch.setattr(event_bus_module.aioredis, "from_url", _from_url)
    monkeypatch.setattr(EventBus, "RECONNECT_INITIAL_SECONDS", 0.05)
    monkeypatch.setattr(EventBus, "RECONNECT_MAX_SECONDS", 0.05)
    bus = EventBus()
    try:
        await bus.start()
        assert bus.remote_enabled is False
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not bus.remote_enabled:
            await asyncio.sleep(0.05)
        assert bus.remote_enabled is True
        # 恢复后仍可本地投递（跨实例广播已重新订阅）。
        queue = await bus.subscribe_execution(1)
        await bus.publish_execution(1, {"type": "status", "status": "PASS"})
        assert queue.get_nowait()["status"] == "PASS"
    finally:
        stop_listen.set()
        await bus.stop()
