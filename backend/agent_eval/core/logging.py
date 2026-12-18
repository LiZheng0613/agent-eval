"""统一日志配置：stdout + 分服务分进程落盘 + 上下文注入 + 敏感信息脱敏。"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_eval.core.config import settings
from agent_eval.core.context import (
    current_domain_id_var,
    current_project_id_var,
    current_secret_values_var,
    execution_id_var,
    request_id_var,
    task_id_var,
    worker_id_var,
)
from agent_eval.core.secret_masker import MASK, mask_url_credentials

_CONFIGURED = False

#: JSON 日志单行输出的可选上下文字段（ARCH-005 §6.2.3）。
_CONTEXT_FIELDS = (
    "request_id",
    "project_id",
    "domain_id",
    "worker_id",
    "execution_id",
    "task_id",
)

#: Text 日志上下文字段与展示标签（保持本地开发可读性）。
_TEXT_CONTEXT_LABELS = (
    ("req", "request_id"),
    ("proj", "project_id"),
    ("domain", "domain_id"),
    ("worker", "worker_id"),
    ("task", "task_id"),
    ("exec", "execution_id"),
)

_URL_PATTERN = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+"
    r"|(?<![\w:/])/[^\s'\"<>]*(?:[?;&#%=][^\s'\"<>]+)"
    r"|(?<![\w:/])\?[^\s'\"<>]+"
    r"|(?<![\w:/])[^\s'\"<>]*%(?:25)*(?:3[bBfF]|26|23)[^\s'\"<>]*)"
)
# R5-A05 / A3-02：整段匹配认证头名称及其完整值；`quote` 分支覆盖 JSON / 引号包裹值，
# `plain` 分支覆盖 Digest / AWS4 / Negotiate 等多参数头值直至行尾或 JSON 结构边界。
_AUTH_HEADER_PATTERN = re.compile(
    r"""(?i)(["']?(?:authorization|proxy-authorization|x-api-key)["']?\s*[:=]\s*)"""
    r"""(?:(?P<quote>["'])(?P<qval>(?:\\.|[^\\\r\n])*?)(?P=quote)"""
    r"""|(?P<plain>[^\r\n}\]]*))"""
)
_AUTH_SCHEME_PATTERN = re.compile(
    r"""(?i)^(?P<scheme>aws4-[a-z0-9-]+|bearer|basic|digest|token|negotiate|ntlm|[a-z][a-z0-9_-]*)\s+"""
)
_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def _today_str() -> str:
    """当前本地日期（独立函数便于测试 mock 跨天切换）。"""
    return datetime.now().strftime("%Y-%m-%d")


def _sanitize_filename_part(value: str, *, fallback: str = "unknown") -> str:
    cleaned = _FILENAME_SAFE.sub("_", (value or "").strip()).strip("._-")
    return cleaned or fallback


def _redact_auth_header(match: re.Match[str]) -> str:
    """把认证头的整个值脱敏，保留前缀（及 scheme）与引号/换行结构。"""
    prefix = match.group(1)
    quote = match.group("quote") or ""
    raw_value = match.group("qval") if quote else (match.group("plain") or "")
    if not raw_value:
        return match.group(0)
    scheme = _AUTH_SCHEME_PATTERN.match(raw_value)
    redacted_value = f"{scheme.group('scheme')} {MASK}" if scheme else MASK
    if quote:
        return f"{prefix}{quote}{redacted_value}{quote}"
    return f"{prefix}{redacted_value}"


def _redact_text(text: str) -> str:
    """统一脱敏文本：上下文密钥替换 + URL 连接串凭据/敏感查询参数。"""
    if not text:
        return text
    redacted = text
    secrets = current_secret_values_var.get()
    if secrets:
        # 过短的值（"1" / "0" / "ok" 等）替换会破坏正常文本与 JSON 结构。
        candidates = (str(item) for item in secrets if item)
        for secret in sorted(
            (item for item in candidates if len(item) >= 4), key=len, reverse=True
        ):
            redacted = redacted.replace(secret, MASK)
    redacted = _URL_PATTERN.sub(
        lambda match: mask_url_credentials(match.group(0)), redacted
    )
    # R4-A13 / A3-02：请求头凭据（Authorization / Proxy-Authorization / X-API-Key）
    # 在 DEBUG / access 日志中同样整值脱敏。
    return _AUTH_HEADER_PATTERN.sub(_redact_auth_header, redacted)


class _BaseFormatter(logging.Formatter):
    """在输出前统一执行敏感信息脱敏。"""

    def formatMessage(self, record: logging.LogRecord) -> str:
        return _redact_text(super().formatMessage(record))

    def formatException(self, ei: Any) -> str:
        return _redact_text(super().formatException(ei))

    def formatStack(self, stack_info: str) -> str:
        return _redact_text(super().formatStack(stack_info))


class JsonFormatter(_BaseFormatter):
    """向 stdout 输出单行结构化 JSON，直接对接 K8s 日志采集。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(
                record.created, tz=UTC
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "role": getattr(record, "role", settings.app_role),
            "message": _redact_text(record.getMessage()),
        }
        for field in _CONTEXT_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(_BaseFormatter):
    """既有文本日志格式 + 末尾附加非空上下文标签。"""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

    def format(self, record: logging.LogRecord) -> str:
        base = _redact_text(super().format(record))
        tags: list[str] = []
        for label, field in _TEXT_CONTEXT_LABELS:
            value = getattr(record, field, None)
            if value is not None:
                tags.append(f"{label}={value}")
        return f"{base} [{' '.join(tags)}]" if tags else base


class ContextInjectionFilter(logging.Filter):
    """从 ContextVar 自动填充 LogRecord 上下文字段（不覆盖调用方显式 extra）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        for field, var in (
            ("request_id", request_id_var),
            ("project_id", current_project_id_var),
            ("domain_id", current_domain_id_var),
            ("worker_id", worker_id_var),
            ("execution_id", execution_id_var),
            ("task_id", task_id_var),
        ):
            if getattr(record, field, None) is None:
                value = var.get()
                if value is not None:
                    setattr(record, field, value)
        return True


class SecretRedactionFilter(logging.Filter):
    """兜底脱敏：即使在第三方 handler 之前，也不让明文密钥进入 ``record.msg``。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = _redact_text(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


class DailySizeAwareFileHandler(logging.Handler):
    """按「日期 + 进程实例」分文件、按大小分片的文件 Handler。

    每个进程独占自己的文件句柄（文件名含 hostname/worker_id 与 pid），因此
    ``api --workers 2``、蓝绿新旧容器并存时不会发生 rename / 文件锁竞争。
    日期跨天或单文件超过 ``max_bytes`` 时直接切换新文件描述符。
    """

    def __init__(
        self,
        log_dir: str | Path,
        *,
        service: str,
        instance: str | None = None,
        max_bytes: int = 100 * 1024 * 1024,
        level: int = logging.NOTSET,
        encoding: str = "utf-8",
        error_split: bool = False,
        formatter: logging.Formatter | None = None,
    ) -> None:
        super().__init__(level)
        self.log_dir = Path(log_dir)
        self.service = _sanitize_filename_part(service, fallback="app")
        self.instance = _sanitize_filename_part(
            instance or resolve_log_instance(), fallback="host"
        )
        self.max_bytes = max(1024, int(max_bytes))
        self.encoding = encoding
        self.error_split = error_split
        self._stream: Any = None
        self._current_date: str | None = None
        self._part = 0
        self._bytes = 0
        self._failed = False
        self._current_path: Path | None = None
        self.terminator = "\n"
        if formatter is not None:
            self.setFormatter(formatter)

    # -- 路径 ---------------------------------------------------------- #
    def _service_dir(self) -> Path:
        return self.log_dir / self.service

    def _build_path(self, date_str: str, part: int) -> Path:
        name = f"{self.service}-{date_str}-{self.instance}-p{os.getpid()}"
        if self.error_split:
            name = f"{self.service}-error-{date_str}-{self.instance}-p{os.getpid()}"
        if part > 0:
            name = f"{name}.{part}"
        return self._service_dir() / f"{name}.log"

    @property
    def current_path(self) -> str | None:
        return str(self._current_path) if self._current_path is not None else None

    # -- 打开/切换 ------------------------------------------------------ #
    def _open_stream(self, date_str: str, *, min_part: int = 0) -> None:
        self._close_stream()
        directory = self._service_dir()
        directory.mkdir(parents=True, exist_ok=True)
        part = max(0, int(min_part))
        while True:
            path = self._build_path(date_str, part)
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if size < self.max_bytes:
                break
            part += 1
        # append 模式保留进程重启前的同实例同日日志（同 pid 极少复用，但宁可不覆盖）。
        self._stream = path.open("a", encoding=self.encoding, errors="replace")
        self._current_path = path
        self._current_date = date_str
        self._part = part
        self._bytes = self._stream.tell()
        self._failed = False

    def _close_stream(self) -> None:
        stream = self._stream
        self._stream = None
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.close()

    def _ensure_stream(self, date_str: str) -> None:
        if self._stream is not None and self._current_date == date_str:
            return
        self._open_stream(date_str)

    def _fail_safe(self, exc: BaseException) -> None:
        if not self._failed:
            self._failed = True
            with contextlib.suppress(Exception):
                print(
                    f"[logging] 无法写入日志目录 {self.log_dir}: {exc}; 已降级为仅 stdout",
                    file=sys.stderr,
                )
        self._close_stream()

    # -- emit ----------------------------------------------------------- #
    def emit(self, record: logging.LogRecord) -> None:
        if self._failed:
            return
        try:
            message = self.format(record) + self.terminator
            data = message.encode(self.encoding, errors="replace")
            date_str = _today_str()
            if (
                self._stream is None
                or self._current_date != date_str
                or self._bytes + len(data) > self.max_bytes
            ):
                if self._stream is not None and self._current_date == date_str:
                    self._open_stream(date_str, min_part=self._part + 1)
                else:
                    self._open_stream(date_str)
            assert self._stream is not None
            self._stream.write(message)
            self._stream.flush()
            self._bytes += len(data)
        except Exception as exc:
            self._fail_safe(exc)

    def close(self) -> None:
        # 与 Handler.handle() 使用同一把锁，避免热重载/退出时关闭正在 emit 的 stream。
        self.acquire()
        try:
            self._close_stream()
            super().close()
        finally:
            self.release()


def resolve_log_service_name() -> str:
    """推导服务名：显式配置优先；worker 按阶段映射 QA/DEV，其余取 app_role。"""
    explicit = (settings.log_service_name or "").strip()
    if explicit:
        return _sanitize_filename_part(explicit, fallback="app")
    role = (settings.app_role or "api").strip().lower()
    if role == "worker":
        stage = settings.normalized_stage_filter
        if stage == "QA":
            return "worker-qa"
        if stage == "DEV":
            return "worker-dev"
        return "worker"
    return _sanitize_filename_part(role, fallback="app")


def resolve_log_instance() -> str:
    """实例标识：ContextVar worker_id > settings.worker_id > hostname。"""
    for candidate in (worker_id_var.get(), settings.worker_id, socket.gethostname()):
        if candidate and str(candidate).strip():
            return _sanitize_filename_part(str(candidate), fallback="host")
    return "host"


def _resolve_level() -> int:
    if settings.debug:
        return logging.DEBUG
    raw = (settings.log_level or "INFO").strip().upper()
    return getattr(logging, raw, logging.INFO) if isinstance(
        getattr(logging, raw, None), int
    ) else logging.INFO


def _close_existing_handlers() -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        with contextlib.suppress(Exception):
            handler.close()
    root.handlers = []


def setup_logging() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    level = _resolve_level()
    formatter: logging.Formatter
    if (settings.log_format or "text").strip().lower() == "json":
        formatter = JsonFormatter()
    else:
        formatter = TextFormatter()
    filters: tuple[logging.Filter, ...] = (
        ContextInjectionFilter(),
        SecretRedactionFilter(),
    )

    _close_existing_handlers()
    root = logging.getLogger()
    root.setLevel(level)

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setLevel(level)
    stdout_handler.setFormatter(formatter)
    for item in filters:
        stdout_handler.addFilter(item)
    root.addHandler(stdout_handler)

    log_dir = (settings.log_dir or "").strip()
    if log_dir:
        service = resolve_log_service_name()
        instance = resolve_log_instance()
        handlers = [
            DailySizeAwareFileHandler(
                log_dir,
                service=service,
                instance=instance,
                max_bytes=settings.log_file_max_bytes,
                level=level,
                formatter=formatter,
            )
        ]
        if settings.log_error_split_enabled:
            handlers.append(
                DailySizeAwareFileHandler(
                    log_dir,
                    service=service,
                    instance=instance,
                    max_bytes=settings.log_file_max_bytes,
                    level=max(logging.WARNING, level),
                    formatter=formatter,
                    error_split=True,
                )
            )
        for handler in handlers:
            for item in filters:
                handler.addFilter(item)
            root.addHandler(handler)

    # Uvicorn / FastAPI 默认 handler 全部收敛到根 Logger，避免格式割裂与重复输出。
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"):
        third_party = logging.getLogger(name)
        third_party.handlers = []
        third_party.propagate = True
        third_party.setLevel(logging.NOTSET)

    noisy_level = logging.DEBUG if settings.debug else logging.WARNING
    for name in (
        "httpx",
        "httpcore",
        "asyncpg",
        "psycopg",
        "sqlalchemy.engine",
    ):
        logging.getLogger(name).setLevel(noisy_level)

    _CONFIGURED = True


def reconfigure_logging() -> None:
    """重新读取 settings 并重建根 Logger（测试 / 热重载 / 运维显式切换）。"""
    global _CONFIGURED
    _CONFIGURED = False
    _close_existing_handlers()
    setup_logging()


def active_log_paths() -> list[str]:
    """当前进程已打开的日志文件路径（供运维健康检查观测）。"""
    paths: list[str] = []
    for handler in logging.getLogger().handlers:
        if isinstance(handler, DailySizeAwareFileHandler):
            path = handler.current_path
            if path:
                paths.append(path)
    return paths


def get_logger(name: str) -> logging.Logger:
    setup_logging()
    return logging.getLogger(name)


__all__ = (
    "ContextInjectionFilter",
    "DailySizeAwareFileHandler",
    "JsonFormatter",
    "SecretRedactionFilter",
    "TextFormatter",
    "active_log_paths",
    "get_logger",
    "reconfigure_logging",
    "resolve_log_instance",
    "resolve_log_service_name",
    "setup_logging",
)
