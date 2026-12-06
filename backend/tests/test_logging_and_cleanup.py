"""统一日志输出、上下文注入、脱敏、请求 ID 与日志清理验收。"""

from __future__ import annotations

import gzip
import logging
import os
import re
import uuid
from datetime import date, datetime
from pathlib import Path

import httpx
import pytest

from agent_eval.core.config import settings
from agent_eval.core.context import (
    current_secret_values_var,
    execution_id_var,
    log_context,
    request_id_var,
    task_id_var,
    worker_id_var,
)
from agent_eval.core.exceptions import ConflictError
from agent_eval.core.logging import (
    ContextInjectionFilter,
    DailySizeAwareFileHandler,
    SecretRedactionFilter,
    TextFormatter,
    active_log_paths,
    get_logger,
    reconfigure_logging,
)
from agent_eval.main import app
from agent_eval.ops_cli import main as ops_cli_main
from agent_eval.services.maintenance import log_cleanup as log_cleanup_module
from agent_eval.services.maintenance.log_cleanup import (
    _LOCK_FILE_NAME,
    LogCleanupService,
    _exclusive_cleanup_lock,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TODAY = date.today().strftime("%Y-%m-%d")


@pytest.fixture
def file_logging(tmp_path: Path):
    """把根 Logger 切到临时目录，结束后恢复测试默认的 stdout-only 模式。"""
    old = (
        settings.log_dir,
        settings.log_format,
        settings.log_level,
        settings.debug,
        settings.log_service_name,
        settings.log_file_max_bytes,
        settings.log_error_split_enabled,
    )
    settings.log_dir = str(tmp_path / "logs")
    settings.log_format = "json"
    settings.log_level = "DEBUG"
    settings.debug = False
    settings.log_service_name = "api"
    settings.log_file_max_bytes = 100 * 1024 * 1024
    settings.log_error_split_enabled = True
    reconfigure_logging()
    try:
        yield tmp_path / "logs"
    finally:
        (
            settings.log_dir,
            settings.log_format,
            settings.log_level,
            settings.debug,
            settings.log_service_name,
            settings.log_file_max_bytes,
            settings.log_error_split_enabled,
        ) = old
        reconfigure_logging()


def _log_files(root: Path, pattern: str = "*.log") -> list[Path]:
    return sorted(root.rglob(pattern))


def test_file_logging_writes_stdout_and_split_error(file_logging: Path) -> None:
    logger = get_logger("agent_eval.tests.logging.file")
    logger.info("hello-file-%s", "ok")
    logger.warning("warn-file-%s", "split")

    files = _log_files(file_logging)
    assert files, "应至少生成一个按服务分目录的日志文件"
    assert any("api-error-" in item.name for item in files), "WARNING+ 应分流到 error 日志"
    content = "\n".join(item.read_text(encoding="utf-8") for item in files)
    assert "hello-file-ok" in content
    assert "warn-file-split" in content
    assert len(active_log_paths()) >= 2


def test_file_logging_fail_safe_degrades_to_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    old_dir, old_split = settings.log_dir, settings.log_error_split_enabled
    settings.log_dir = str(blocked)
    settings.log_error_split_enabled = False
    try:
        reconfigure_logging()
        # 不抛异常即视为 Fail-Safe 生效；stderr 会输出一次性告警。
        get_logger("agent_eval.tests.logging.failsafe").info("still-alive")
        captured = capsys.readouterr()
        assert "still-alive" in captured.out
        assert "降级为仅 stdout" in captured.err
        assert active_log_paths() == []
    finally:
        settings.log_dir = old_dir
        settings.log_error_split_enabled = old_split
        reconfigure_logging()


def test_size_and_date_rotation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    formatter = TextFormatter()
    handler = DailySizeAwareFileHandler(
        tmp_path,
        service="unit",
        instance="inst",
        max_bytes=1024,
        formatter=formatter,
    )
    logger = logging.getLogger("agent_eval.tests.rotation")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    try:
        monkeypatch.setattr("agent_eval.core.logging._today_str", lambda: "2026-12-05")
        for index in range(12):
            logger.info("%03d-%s", index, "x" * 120)
        monkeypatch.setattr("agent_eval.core.logging._today_str", lambda: "2026-12-06")
        logger.info("next-day-entry")
    finally:
        handler.close()
        logger.handlers = []

    logged = _log_files(tmp_path, "unit-*.log")
    assert len(logged) >= 3, f"按大小/跨天应产生多个分片: {logged}"
    assert any("2026-12-05" in item.name for item in logged)
    assert any("2026-12-06" in item.name for item in logged)
    assert any(f"-p{os.getpid()}" in item.name for item in logged)
    assert all(item.name.startswith("unit-") for item in logged)


def test_size_rotation_does_not_append_to_previous_part(tmp_path: Path) -> None:
    """当前分片未满但下一条会超限时，必须新开 part，而不是回到 part=0。"""
    handler = DailySizeAwareFileHandler(
        tmp_path,
        service="sizeedge",
        instance="inst",
        max_bytes=1024,
        formatter=logging.Formatter("%(message)s"),
    )
    logger = logging.getLogger("agent_eval.tests.rotation.edge")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    try:
        logger.info("%s", "x" * 1000)
        logger.info("%s", "y" * 100)
    finally:
        handler.close()
        logger.handlers = []

    logged = _log_files(tmp_path, "sizeedge-*.log")
    assert len(logged) == 2, f"应切到 .1.log，而不是追加回 part=0: {logged}"
    assert any(item.name.endswith(".1.log") for item in logged)
    assert all(item.stat().st_size <= 1024 for item in logged)


def test_two_instances_never_share_file(tmp_path: Path) -> None:
    handlers = [
        DailySizeAwareFileHandler(
            tmp_path, service="api", instance="alpha", formatter=TextFormatter()
        ),
        DailySizeAwareFileHandler(
            tmp_path, service="api", instance="beta", formatter=TextFormatter()
        ),
    ]
    for index, handler in enumerate(handlers):
        record = logging.LogRecord(
            "agent_eval.tests.multi", logging.INFO, __file__, 1, f"m{index}", (), None
        )
        handler.emit(record)
    paths = [handler.current_path for handler in handlers]
    for handler in handlers:
        handler.close()
    assert all(paths)
    assert paths[0] != paths[1]


def test_log_context_injection_and_reset() -> None:
    with log_context(
        request_id="rid-1", worker_id="w-1", project_id=3, task_id=7, execution_id=9
    ):
        record = logging.LogRecord(
            "agent_eval.tests.context", logging.INFO, __file__, 1, "ctx", (), None
        )
        assert ContextInjectionFilter().filter(record) is True
        assert record.request_id == "rid-1"
        assert record.worker_id == "w-1"
        assert record.project_id == 3
        assert record.task_id == 7
        assert record.execution_id == 9
        with log_context(task_id=8):
            inner = logging.LogRecord(
                "agent_eval.tests.context", logging.INFO, __file__, 1, "inner", (), None
            )
            ContextInjectionFilter().filter(inner)
            assert inner.task_id == 8
        assert task_id_var.get() == 7
    assert request_id_var.get() is None
    assert worker_id_var.get() is None
    assert task_id_var.get() is None
    assert execution_id_var.get() is None


def test_secret_and_url_credentials_are_redacted() -> None:
    token = current_secret_values_var.set(frozenset({"supersecret-value"}))
    try:
        record = logging.LogRecord(
            "agent_eval.tests.redact",
            logging.WARNING,
            __file__,
            1,
            "token=%s url=%s",
            ("supersecret-value", "redis://:plain-password@cache:6379/0?token=abc123"),
            None,
        )
        ContextInjectionFilter().filter(record)
        SecretRedactionFilter().filter(record)
        text = TextFormatter().format(record)
    finally:
        current_secret_values_var.reset(token)
    assert "supersecret-value" not in text
    assert "plain-password" not in text
    assert "abc123" not in text
    assert "***" in text


def test_short_secret_values_and_repeated_urls_are_redacted_safely() -> None:
    token = current_secret_values_var.set(frozenset({"1", "0", "ok", "long-secret"}))
    try:
        record = logging.LogRecord(
            "agent_eval.tests.redact.short",
            logging.INFO,
            __file__,
            1,
            "flag=1 zero=0 status=ok password=long-secret "
            "url=http://user:plain@db:5432/x?token=abc123 "
            "again=http://user:plain@db:5432/x?token=abc123",
            (),
            None,
        )
        SecretRedactionFilter().filter(record)
        text = TextFormatter().format(record)
    finally:
        current_secret_values_var.reset(token)
    # 短值不应被替换成 ***，否则会破坏正常文本/JSON 字段。
    assert "flag=1 zero=0 status=ok" in text
    assert "long-secret" not in text
    assert "plain" not in text
    assert "abc123" not in text
    assert text.count("http://user:***@db:5432/x?token=") == 2
    assert text.count("token=%2A%2A%2A") == 2


async def test_unhandled_error_keeps_validated_request_id() -> None:
    """500 响应头/响应体/日志都必须使用已校验的 request_id。"""
    from fastapi import FastAPI

    from agent_eval.main import request_id_middleware, unhandled_error_handler

    probe = FastAPI()
    probe.middleware("http")(request_id_middleware)
    probe.add_exception_handler(Exception, unhandled_error_handler)

    @probe.get("/__test_unhandled_boom")
    def _boom() -> None:
        raise RuntimeError("boom")

    transport = httpx.ASGITransport(app=probe, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        no_header = await client.get("/__test_unhandled_boom")
        valid = await client.get(
            "/__test_unhandled_boom", headers={"X-Request-ID": "incoming-123"}
        )
        invalid = await client.get(
            "/__test_unhandled_boom", headers={"X-Request-ID": "bad id!"}
        )

    generated = no_header.headers["X-Request-ID"]
    assert no_header.status_code == 500
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,64}", generated)
    assert no_header.json()["request_id"] == generated

    assert valid.status_code == 500
    assert valid.headers["X-Request-ID"] == "incoming-123"
    assert valid.json()["request_id"] == "incoming-123"

    assert invalid.status_code == 500
    sanitized = invalid.headers["X-Request-ID"]
    assert sanitized != "bad id!"
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,64}", sanitized)
    assert invalid.json()["request_id"] == sanitized


async def test_request_id_header_roundtrip_and_validation() -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        valid = await client.get("/health/live", headers={"X-Request-ID": "abc.123_-X"})
        assert valid.headers["X-Request-ID"] == "abc.123_-X"
        invalid = await client.get("/health/live", headers={"X-Request-ID": "bad id!"})
    generated = invalid.headers["X-Request-ID"]
    assert generated != "bad id!"
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,64}", generated)


def _write_log(
    path: Path, *, size: int = 32, age_days: float = 0.0
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    timestamp = datetime.now().timestamp() - age_days * 86400
    os.utime(path, (timestamp, timestamp))
    return path


def test_cleanup_active_protection_and_compression(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    active_today = _write_log(root / "api" / f"api-{_TODAY}-h-p1.log", age_days=3)
    active_recent = _write_log(root / "api" / "api-2020-01-01-h-p1.log", age_days=0)
    old = _write_log(root / "api" / "api-2020-01-02-h-p1.log", age_days=4)

    report = LogCleanupService(root).run(
        dry_run=False, compress_after_days=1, retention_days=14, max_total_mb=0
    )
    assert report.compressed_files == 1
    assert active_today.exists()
    assert active_recent.exists()
    assert not old.exists()
    archived = old.with_name(old.name + ".gz")
    assert archived.exists()
    assert not list(root.rglob("*.tmp")), "临时压缩文件必须清理"
    mtime_delta = abs(archived.stat().st_mtime - (datetime.now().timestamp() - 4 * 86400))
    assert mtime_delta < 120, "压缩归档应保留原 mtime"


def test_cleanup_retention_and_total_cap(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    expired = _write_log(root / "worker-qa" / "worker-qa-2020-01-01-h-p1.log", age_days=40)
    LogCleanupService(root).run(
        dry_run=False, compress_after_days=0, retention_days=14, max_total_mb=0
    )
    assert not expired.exists()
    assert not expired.with_name(expired.name + ".gz").exists()

    files = [
        _write_log(root / "api" / f"api-2020-01-0{index}-h-p1.log.gz", size=600_000, age_days=index * 10 + 5)
        for index in (1, 2, 3)
    ]
    report = LogCleanupService(root).run(
        dry_run=False, compress_after_days=0, retention_days=365, max_total_mb=1
    )
    remaining = [item for item in _log_files(root, "*.log.gz") if item.exists()]
    assert report.deleted_files >= 1
    assert sum(item.stat().st_size for item in remaining) <= int(1 * 1024 * 1024 * 0.9)
    assert not files[-1].exists(), "总占用超限应优先删除最旧文件"


def test_cleanup_static_error_rotation_and_dry_run(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    error_log = _write_log(root / "frontend" / "error.log", size=256, age_days=10)
    service = LogCleanupService(root, static_error_rotate_bytes=32)

    preview = service.run(
        dry_run=True, compress_after_days=1, retention_days=14, max_total_mb=0
    )
    assert preview.rotated_static_files == 1
    assert error_log.exists() and error_log.stat().st_size == 256

    report = service.run(
        dry_run=False, compress_after_days=1, retention_days=14, max_total_mb=0
    )
    assert report.rotated_static_files == 1
    assert error_log.exists() and error_log.stat().st_size == 0, "静态日志应截断而非 unlink"
    archives = list((root / "frontend").glob("error-*.log.gz"))
    assert archives
    with gzip.open(archives[0], "rb") as handle:
        assert handle.read() == b"x" * 256


def test_cleanup_static_rotation_permission_denied_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "logs"
    error_log = _write_log(root / "frontend" / "error.log", size=256, age_days=10)
    # 模拟 cron（10001）对 Nginx（101）创建的 0644 文件无写权限。
    os.chmod(error_log, 0o444)
    real_open = log_cleanup_module._open_nofollow

    def fake_open(path: Path, *, write: bool = False):
        if write and Path(path).resolve() == error_log.resolve():
            raise PermissionError("Permission denied")
        return real_open(path, write=write)

    monkeypatch.setattr(log_cleanup_module, "_open_nofollow", fake_open)
    try:
        report = LogCleanupService(
            root, static_error_rotate_bytes=32
        ).run(dry_run=False, compress_after_days=1, retention_days=14, max_total_mb=0)
    finally:
        os.chmod(error_log, 0o644)

    assert report.errors
    assert report.rotated_static_files == 0
    assert report.deleted_bytes == 0
    assert error_log.exists() and error_log.stat().st_size == 256
    assert not list((root / "frontend").glob("error-*.log.gz"))


def test_cleanup_dry_run_counts_match_apply(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    first = _write_log(
        root / "api" / "api-2020-01-01-h-p1.log", size=600_000, age_days=5
    )
    second = _write_log(
        root / "api" / "api-2020-01-02-h-p1.log", size=600_000, age_days=5
    )
    service = LogCleanupService(root)

    preview = service.run(
        dry_run=True, compress_after_days=0, retention_days=1, max_total_mb=1
    )
    assert preview.scanned_files == 2
    assert preview.deleted_files == 2
    assert preview.deleted_bytes == 1_200_000
    assert preview.deleted_files <= preview.scanned_files
    assert preview.deleted_bytes <= preview.scanned_bytes

    applied = service.run(
        dry_run=False, compress_after_days=0, retention_days=1, max_total_mb=1
    )
    assert applied.deleted_files == preview.deleted_files
    assert applied.deleted_bytes == preview.deleted_bytes
    assert not first.exists() and not second.exists()


def test_cleanup_lock_rejects_concurrent_apply(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    root.mkdir(parents=True)
    service = LogCleanupService(root)
    with _exclusive_cleanup_lock(root / _LOCK_FILE_NAME), pytest.raises(ConflictError):
        service.run(dry_run=False, retention_days=1, max_total_mb=0)
    # dry-run 不需要跨进程互斥，锁被占用时仍应可执行。
    preview = service.run(dry_run=True, retention_days=1, max_total_mb=0)
    assert preview.dry_run is True


def test_cleanup_dry_run_does_not_modify_disk(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    old = _write_log(root / "cron" / "cron-2020-01-01-h-p1.log", age_days=30)
    report = LogCleanupService(root).run(
        dry_run=True, compress_after_days=1, retention_days=14, max_total_mb=0
    )
    assert report.compressed_files >= 1
    assert old.exists()
    assert not old.with_name(old.name + ".gz").exists()


def test_cleanup_collect_stats_groups_by_service(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    _write_log(root / "api" / "api-2026-12-06-h-p1.log", size=10)
    _write_log(root / "cron" / "cron-2026-12-06-h-p1.log", size=20)
    stats = LogCleanupService(root).collect_stats()
    assert stats["total_files"] == 2
    assert stats["total_size_bytes"] == 30
    services = {item["service"]: item for item in stats["services"]}
    assert services["api"]["files"] == 1
    assert services["cron"]["size_bytes"] == 20


def test_ops_cli_cleanup_logs_dry_run_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "logs"
    old = _write_log(root / "api" / "api-2020-01-01-h-p1.log", age_days=30)
    previous = settings.log_dir
    settings.log_dir = str(root)
    try:
        code = ops_cli_main(["cleanup-logs", "--dry-run", "--json"])
    finally:
        settings.log_dir = previous
    import json

    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload["dry_run"] is True
    assert payload["compressed_files"] >= 1
    assert old.exists()


async def test_ops_log_endpoints_require_platform_permissions(
    tmp_path: Path,
) -> None:
    from test_rbac_and_onboarding import _login, _make_user

    from agent_eval.core.control_store import control_store
    from agent_eval.db.session import open_bypass_session
    from agent_eval.services.auth.seed import sync_auth_seed

    root = tmp_path / "logs"
    _write_log(root / "api" / f"api-{_TODAY}-h-p1.log", size=16)
    old_dir = settings.log_dir
    settings.log_dir = str(root)
    suffix = uuid.uuid4().hex[:8]
    username = f"log_member_{suffix}"
    try:
        async with open_bypass_session() as db:
            await sync_auth_seed(db)
            await _make_user(db, username)
            await db.commit()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test/api/v1"
        ) as client:
            member_token, member_headers = await _login(client, username)
            denied_stats = await client.get("/ops/logs/stats", headers=member_headers)
            denied_cleanup = await client.post(
                "/ops/logs/cleanup", headers=member_headers, json={"dry_run": True}
            )
            admin = await client.post(
                "/auth/login",
                json={
                    "username": settings.admin_username,
                    "password": settings.admin_password,
                },
            )
            admin_headers = {"Authorization": f"Bearer {admin.json()['access_token']}"}
            stats = await client.get("/ops/logs/stats", headers=admin_headers)
            cleanup = await client.post(
                "/ops/logs/cleanup",
                headers=admin_headers,
                json={"dry_run": True},
            )
            health = await client.get("/ops/health", headers=admin_headers)
            lock_token = uuid.uuid4().hex
            assert await control_store.acquire_lock(
                "cron:log-cleanup", lock_token, 60
            )
            try:
                busy = await client.post(
                    "/ops/logs/cleanup",
                    headers=admin_headers,
                    json={"dry_run": True},
                )
            finally:
                await control_store.release_lock("cron:log-cleanup", lock_token)
        assert member_token
        assert denied_stats.status_code == 403
        assert denied_cleanup.status_code == 403
        assert stats.status_code == 200, stats.text
        assert stats.json()["total_files"] >= 1
        assert cleanup.status_code == 200, cleanup.text
        assert cleanup.json()["dry_run"] is True
        assert busy.status_code == 409, busy.text
        assert health.status_code == 200
        assert health.json()["log_dir"] == str(root)
        assert health.json()["log_files"] >= 0
        assert "active_log_paths" in health.json()
    finally:
        settings.log_dir = old_dir


def test_deploy_templates_include_unified_logging() -> None:
    nginx = (_REPO_ROOT / "frontend" / "nginx" / "default.conf.template").read_text(
        encoding="utf-8"
    )
    assert "map $time_iso8601 $logdate" in nginx
    # 正则中的 {n} 量词必须加引号，否则 Nginx 会把 { 解析为块起始。
    assert '"~^(?<ymd>\\d{4}-\\d{2}-\\d{2})"' in nginx
    assert "open_log_file_cache" in nginx
    assert "access-$logdate.log" in nginx
    assert "access_log /dev/stdout" not in nginx
    assert "access_log /var/log/nginx/access-$logdate.log ws_safe;" in nginx
    assert "error_log  /var/log/nginx/error.log warn;" in nginx
    assert "error_log  stderr warn;" in nginx

    frontend_dockerfile = (
        _REPO_ROOT / "frontend" / "Dockerfile"
    ).read_text(encoding="utf-8")
    assert "05-log-perms.sh" in frontend_dockerfile
    log_perms = (
        _REPO_ROOT / "frontend" / "nginx" / "05-log-perms.sh"
    ).read_text(encoding="utf-8")
    assert "chmod 0666" in log_perms
    assert "error.log" in log_perms

    compose = (_REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    prod = (
        _REPO_ROOT / "deploy" / "compose" / "docker-compose.prod.yml"
    ).read_text(encoding="utf-8")
    assert "LOG_DIR: ${LOG_DIR:-/data/logs}" in compose
    assert "${LOG_HOST_DIR:-./logs}:/data/logs" in compose
    assert "LOG_SERVICE_NAME: worker-qa" in compose
    assert "${LOG_HOST_DIR:-./logs}/frontend:/var/log/nginx" in compose
    assert "${LOG_HOST_DIR:-./logs}:/data/logs" in prod
    assert "${LOG_HOST_DIR:-./logs}/frontend:/var/log/nginx" in prod
    assert "/var/log/nginx:size=32m,mode=1777" not in prod

    configmap = (
        _REPO_ROOT / "deploy" / "k8s" / "base" / "configmap.yaml"
    ).read_text(encoding="utf-8")
    assert "LOG_DIR: /data/logs" in configmap
    assert "LOG_RETENTION_DAYS" in configmap
    pvc = (_REPO_ROOT / "deploy" / "k8s" / "base" / "pvc.yaml").read_text(
        encoding="utf-8"
    )
    assert "name: log-data" in pvc
    assert "name: frontend-log-data" in pvc

    release = (_REPO_ROOT / "deploy" / "scripts" / "release.sh").read_text(
        encoding="utf-8"
    )
    assert "ensure_log_dirs()" in release
    # 父目录需可穿透，且允许 UID 10001 创建日志清理锁。
    assert 'chown 10001:10001 "${LOG_HOST_PATH}"' in release
    assert '.log_cleanup.lock' in release
    assert 'LOG_SERVICE_NAME=api' in release
    assert 'LOG_SERVICE_NAME="${service_name}"' in release
    assert "${LOG_HOST_PATH}:/data/logs" in release
    assert 'chmod 0666 "${LOG_HOST_PATH}/frontend/error.log"' in release
