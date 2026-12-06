"""ARCH-005 WP-02：K8s 三分离探针、EventBus 自愈、JSON 日志与连接参数验收。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Self

import httpx
import pytest
import yaml

from agent_eval.core import event_bus as event_bus_module
from agent_eval.core.config import settings
from agent_eval.core.control_store import control_store
from agent_eval.core.event_bus import EventBus
from agent_eval.core.logging import JsonFormatter
from agent_eval.db import session as session_module
from agent_eval.main import app

pytestmark = pytest.mark.asyncio

_REPO_ROOT = Path(__file__).resolve().parents[2]
_K8S_BASE = _REPO_ROOT / "deploy" / "k8s" / "base"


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

    monkeypatch.setattr("agent_eval.main.SessionLocal", lambda: _BrokenSession())
    monkeypatch.setattr(control_store, "ping", _redis_down)
    async with _client() as client:
        response = await client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_health_ready_returns_503_when_shutting_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/health/ready 收到 SIGTERM 置位后立即 503，完成优雅摘流。"""
    import agent_eval.main as main_module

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

    import agent_eval.main as main_module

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
    assert "agent_eval_queue_depth" in body
    assert "agent_eval_worker_in_flight" in body
    assert "agent_eval_claim_rollback_total" in body
    assert "agent_eval_orphan_reclaim_total" in body
    assert "agent_eval_cache_requests_total" in body
    assert "agent_eval_http_request_duration_seconds" in body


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
        name="agent_eval.verify",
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
    assert payload["logger"] == "agent_eval.verify"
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


# --------------------------------------------------------------------------- #
# ARCH-005 WP-04：全栈版本底座与极简单机 K8s 清单静态/语义校验
# --------------------------------------------------------------------------- #
def _load_k8s_documents() -> list[dict[str, Any]]:
    documents: list[dict[str, Any]] = []
    files = sorted(_K8S_BASE.glob("*.yaml"))
    assert files, "deploy/k8s/base 缺少 YAML 清单"
    for path in files:
        with path.open("r", encoding="utf-8") as handle:
            for document in yaml.safe_load_all(handle):
                if document:
                    documents.append(document)
    return documents


def _iter_pod_specs(documents: list[dict[str, Any]]):
    for document in documents:
        kind = document.get("kind")
        if kind in {"Deployment", "StatefulSet", "Job"}:
            yield document, document["spec"]["template"]["spec"]


async def test_k8s_manifests_are_valid_yaml_with_required_resources() -> None:
    documents = _load_k8s_documents()
    kinds = [document.get("kind") for document in documents]
    for required in (
        "ConfigMap",
        "Secret",
        "PersistentVolumeClaim",
        "StatefulSet",
        "Job",
        "Deployment",
        "Service",
        "Ingress",
    ):
        assert required in kinds, f"缺少 {required} 资源"
    names = {document.get("metadata", {}).get("name") for document in documents}
    for required_name in (
        "postgres",
        "valkey",
        "db-init",
        "api",
        "worker-qa",
        "worker-dev",
        "cron",
        "frontend",
        "redis",
    ):
        assert required_name in names, f"缺少资源 {required_name}"


async def test_k8s_security_baseline_and_single_replica() -> None:
    documents = _load_k8s_documents()
    for document, pod_spec in _iter_pod_specs(documents):
        name = document["metadata"]["name"]
        pod_security = pod_spec.get("securityContext") or {}
        assert pod_security.get("runAsNonRoot") is True, f"{name} 必须 runAsNonRoot"
        for container in pod_spec.get("containers", []):
            security = container.get("securityContext") or {}
            assert security.get("allowPrivilegeEscalation") is False, name
            assert security.get("readOnlyRootFilesystem") is True, name
            capabilities = security.get("capabilities") or {}
            assert capabilities.get("drop") == ["ALL"], name
        if document["kind"] == "Deployment":
            assert document["spec"].get("replicas", 1) == 1, f"{name} 必须 replicas: 1"
        if (document["kind"] == "Deployment" and name in {
            "api", "worker-qa", "worker-dev", "cron"
        }):
            assert pod_spec.get("terminationGracePeriodSeconds") == 1300, name
        if name in {"api", "worker-qa", "worker-dev", "cron"}:
            assert pod_spec.get("containers"), name


async def test_k8s_api_uses_live_and_ready_probes() -> None:
    documents = _load_k8s_documents()
    api = next(
        document
        for document in documents
        if document.get("kind") == "Deployment"
        and document["metadata"]["name"] == "api"
    )
    container = api["spec"]["template"]["spec"]["containers"][0]
    assert container["livenessProbe"]["httpGet"]["path"] == "/health/live"
    assert container["readinessProbe"]["httpGet"]["path"] == "/health/ready"
    pre_stop = container.get("lifecycle", {}).get("preStop", {})
    assert pre_stop, "API 必须配置 preStop 摘流"


async def test_k8s_postgres_valkey_versions_and_volume_paths() -> None:
    documents = _load_k8s_documents()
    postgres = next(
        document
        for document in documents
        if document.get("kind") == "StatefulSet"
        and document["metadata"]["name"] == "postgres"
    )
    pg_container = postgres["spec"]["template"]["spec"]["containers"][0]
    assert pg_container["image"] == "postgres:18-alpine"
    mounts = {item["mountPath"] for item in pg_container["volumeMounts"]}
    assert "/var/lib/postgresql" in mounts
    assert "/var/lib/postgresql/data" not in mounts

    valkey = next(
        document
        for document in documents
        if document.get("kind") == "StatefulSet"
        and document["metadata"]["name"] == "valkey"
    )
    valkey_container = valkey["spec"]["template"]["spec"]["containers"][0]
    assert valkey_container["image"] == "valkey/valkey:9-alpine"
    assert "valkey-server" in " ".join(valkey_container["args"])


async def test_k8s_postgres_alpine_uid_and_pgdata_are_runtime_safe() -> None:
    """postgres:18-alpine 的 postgres 用户为 UID/GID 70，只读根文件系统下不得用 999。"""
    documents = _load_k8s_documents()
    postgres = next(
        document
        for document in documents
        if document.get("kind") == "StatefulSet"
        and document["metadata"]["name"] == "postgres"
    )
    pod_spec = postgres["spec"]["template"]["spec"]
    pod_security = pod_spec["securityContext"]
    assert pod_security["runAsUser"] == 70
    assert pod_security["runAsGroup"] == 70
    assert pod_security["fsGroup"] == 70

    container = pod_spec["containers"][0]
    assert container["image"] == "postgres:18-alpine"
    env = {item["name"]: item.get("value") for item in container["env"]}
    assert env["PGDATA"] == "/var/lib/postgresql/18/docker"
    mounts = {item["mountPath"] for item in container["volumeMounts"]}
    assert "/var/lib/postgresql" in mounts
    assert "/var/lib/postgresql/data" not in mounts


async def test_frontend_read_only_root_has_all_writable_mounts() -> None:
    """Nginx 只读根文件系统下，日志/缓存/配置/运行目录必须显式可写。"""
    documents = _load_k8s_documents()
    frontend = next(
        document
        for document in documents
        if document.get("kind") == "Deployment"
        and document["metadata"]["name"] == "frontend"
    )
    pod_spec = frontend["spec"]["template"]["spec"]
    container = pod_spec["containers"][0]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True

    volume_mounts = {
        item["mountPath"]: item for item in container["volumeMounts"]
    }
    for required in (
        "/etc/nginx/conf.d",
        "/var/cache/nginx",
        "/var/run",
        "/var/log/nginx",
        "/tmp",
    ):
        assert required in volume_mounts, f"frontend 缺少可写挂载 {required}"
    volumes = {item["name"]: item for item in pod_spec["volumes"]}
    for mount_path, mount in volume_mounts.items():
        volume = volumes[mount["name"]]
        if mount_path == "/var/log/nginx":
            # frontend 使用独立 PVC（fsGroup 101），不再共享后端 log-data / subPath。
            assert "subPath" not in mount
            assert volume["persistentVolumeClaim"]["claimName"] == "frontend-log-data"
        else:
            assert "emptyDir" in volume, mount["name"]

    prod = (
        _REPO_ROOT / "deploy" / "compose" / "docker-compose.prod.yml"
    ).read_text(encoding="utf-8")
    for tmpfs in (
        "/tmp:size=64m,mode=1777",
        "/var/cache/nginx:size=64m,mode=1777",
        "/etc/nginx/conf.d:size=4m,mode=1777",
        "/var/run:size=8m,mode=1777",
    ):
        assert tmpfs in prod, f"生产 compose frontend.tmpfs 缺少 {tmpfs}"
    # /var/log/nginx 不再使用 tmpfs，改为宿主机统一日志目录挂载。
    assert "/var/log/nginx:size=32m,mode=1777" not in prod
    assert "${LOG_HOST_DIR:-./logs}/frontend:/var/log/nginx" in prod


async def test_shared_log_volume_uses_consistent_fsgroup() -> None:
    """共享 log-data 的 Pod 必须统一 fsGroup 10001；frontend 单独使用自己的卷。"""
    documents = _load_k8s_documents()
    checked_backend = 0
    frontend = None
    for document in documents:
        if document.get("kind") not in {"Deployment", "Job", "StatefulSet"}:
            continue
        pod_spec = document["spec"]["template"]["spec"]
        volumes = pod_spec.get("volumes") or []
        claim_names = {
            volume.get("persistentVolumeClaim", {}).get("claimName")
            for volume in volumes
        }
        if document["metadata"]["name"] == "frontend":
            frontend = (pod_spec, claim_names)
        if "log-data" in claim_names:
            checked_backend += 1
            assert pod_spec["securityContext"]["fsGroup"] == 10001, document[
                "metadata"
            ]["name"]

    assert checked_backend >= 4
    assert frontend is not None
    frontend_pod_spec, frontend_claims = frontend
    assert frontend_pod_spec["securityContext"]["fsGroup"] == 101
    assert "frontend-log-data" in frontend_claims
    assert "log-data" not in frontend_claims

    pvc = (_REPO_ROOT / "deploy" / "k8s" / "base" / "pvc.yaml").read_text(
        encoding="utf-8"
    )
    assert "name: frontend-log-data" in pvc
    frontend_pvc = pvc.split("name: frontend-log-data", 1)[1]
    assert "storage: 5Gi" in frontend_pvc
    assert "ReadWriteOnce" in frontend_pvc


async def test_container_images_and_python_baseline_are_upgraded() -> None:
    backend_dockerfile = (_REPO_ROOT / "backend" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    frontend_dockerfile = (_REPO_ROOT / "frontend" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "python:3.14-slim" in backend_dockerfile
    assert "node:26-alpine" in frontend_dockerfile
    assert "nginxinc/nginx-unprivileged:1.30-alpine" in frontend_dockerfile

    pyproject = (_REPO_ROOT / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    assert 'requires-python = ">=3.14"' in pyproject
    assert 'target-version = "py314"' in pyproject
    assert '"mcp>=1.20.0,<2.0.0"' in pyproject

    for relative in (
        "backend/agent_eval/services/engine/executor.py",
        "backend/agent_eval/services/engine/queue.py",
        "backend/agent_eval/services/engine/scheduler.py",
    ):
        source = (_REPO_ROOT / relative).read_text(encoding="utf-8")
        assert "uuid.uuid7()" in source, relative


async def test_compose_uses_postgres18_valkey9_and_correct_volume() -> None:
    compose = (_REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    prod = (
        _REPO_ROOT / "deploy" / "compose" / "docker-compose.prod.yml"
    ).read_text(encoding="utf-8")
    assert "${POSTGRES_IMAGE:-postgres:18-alpine}" in compose
    assert "${CACHE_IMAGE:-valkey/valkey:9-alpine}" in compose
    assert "pg_data:/var/lib/postgresql" in compose
    assert "pg_data:/var/lib/postgresql/data" not in compose
    assert "valkey-server" in compose
    assert '"valkey-cli", "ping"' in compose
    assert "valkey-server" in prod
    assert "redis:7-alpine" not in compose
    assert "postgres:16-alpine" not in compose


async def test_nginx_blocks_public_metrics_endpoint() -> None:
    nginx = (
        _REPO_ROOT / "frontend" / "nginx" / "default.conf.template"
    ).read_text(encoding="utf-8")
    assert "location = /metrics" in nginx
    assert "return 403" in nginx

