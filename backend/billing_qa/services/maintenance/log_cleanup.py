"""统一日志目录的压缩、过期淘汰与磁盘上限兜底。

处理范围严格限制在 ``LOG_DIR`` 内部，仅识别 ``*.log`` / ``*.log.gz`` /
``*.log.gz.tmp``。设计要点：

* 当日日期文件与最近 1 小时仍在写入的 ``.log`` 视为活跃文件，不压缩不删除；
* 无日期后缀的静态文件（如 Nginx ``frontend/error.log``）永不 ``unlink``，
  超过阈值时采用「快照 gzip 归档 + truncate(0)」安全轮转；
* 次日先 gzip 压缩（保留原 mtime），再按保留天数淘汰，最后按总占用上限
  从最旧历史文件开始兜底删除。
"""

from __future__ import annotations

import contextlib
import gzip
import os
import re
import shutil
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from billing_qa.core.config import settings

_DATE_IN_NAME = re.compile(r"\d{4}-\d{2}-\d{2}")
_ACTIVE_PROTECT_SECONDS = 3600.0
_STATIC_ERROR_ROTATE_BYTES = 50 * 1024 * 1024
_COMPRESS_CHUNK_BYTES = 1024 * 1024


@dataclass(slots=True)
class LogCleanupReport:
    """一次日志清理的统计结果（可直接 JSON 序列化）。"""

    log_dir: str
    dry_run: bool
    retention_days: int
    compress_after_days: int
    max_total_mb: int
    scanned_files: int = 0
    scanned_bytes: int = 0
    compressed_files: int = 0
    compressed_bytes: int = 0
    deleted_files: int = 0
    deleted_bytes: int = 0
    rotated_static_files: int = 0
    errors: list[str] = field(default_factory=list)
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["started_at"] = self.started_at.isoformat()
        payload["finished_at"] = (
            self.finished_at.isoformat() if self.finished_at is not None else None
        )
        return payload


@dataclass(slots=True)
class _LogFile:
    path: Path
    size: int
    mtime: float
    name: str

    @property
    def is_static(self) -> bool:
        return _DATE_IN_NAME.search(self.name) is None

    def age_days(self, now: float | None = None) -> float:
        reference = now if now is not None else datetime.now().timestamp()
        return max(0.0, (reference - self.mtime) / 86400.0)

    def is_today(self, today: str) -> bool:
        return today in self.name


class LogCleanupService:
    """平台级日志清理服务（同步文件 IO，异步调用方用 ``asyncio.to_thread``）。"""

    def __init__(
        self,
        log_dir: str | Path | None = None,
        *,
        static_error_rotate_bytes: int = _STATIC_ERROR_ROTATE_BYTES,
    ) -> None:
        raw = str(log_dir if log_dir is not None else (settings.log_dir or "")).strip()
        self._configured = bool(raw)
        self.log_dir = Path(raw) if self._configured else Path()
        self.static_error_rotate_bytes = int(static_error_rotate_bytes)

    # ------------------------------------------------------------------ #
    # 扫描与统计
    # ------------------------------------------------------------------ #
    def _root(self) -> Path | None:
        if not self._configured:
            return None
        try:
            return self.log_dir.resolve()
        except OSError:
            return None

    def _scan_files(self) -> list[_LogFile]:
        root = self._root()
        if root is None or not root.is_dir():
            return []
        files: list[_LogFile] = []
        for dirpath, _dirnames, filenames in os.walk(root):
            directory = Path(dirpath)
            for name in filenames:
                if not (
                    name.endswith(".log")
                    or name.endswith(".log.gz")
                    or name.endswith(".log.gz.tmp")
                ):
                    continue
                path = directory / name
                if path.is_symlink():
                    continue
                try:
                    resolved = path.resolve()
                    resolved.relative_to(root)
                    stat = resolved.stat()
                except (OSError, ValueError):
                    continue
                files.append(
                    _LogFile(
                        path=resolved,
                        size=int(stat.st_size),
                        mtime=float(stat.st_mtime),
                        name=resolved.name,
                    )
                )
        return files

    def collect_stats(self) -> dict[str, Any]:
        """按服务目录汇总文件数与占用体积，供 ``GET /ops/logs/stats`` 使用。"""
        root = self._root()
        files = self._scan_files()
        services: dict[str, dict[str, int]] = {}
        for item in files:
            relative = item.path.relative_to(root) if root is not None else item.path
            service = relative.parts[0] if len(relative.parts) > 1 else "root"
            group = services.setdefault(service, {"files": 0, "size_bytes": 0})
            group["files"] += 1
            group["size_bytes"] += item.size
        return {
            "log_dir": str(root) if root is not None else str(self.log_dir or ""),
            "exists": bool(root is not None and root.is_dir()),
            "total_files": len(files),
            "total_size_bytes": sum(item.size for item in files),
            "services": [
                {"service": name, **values}
                for name, values in sorted(services.items())
            ],
            "policy": self._policy(),
            "generated_at": datetime.now(UTC).isoformat(),
        }

    @staticmethod
    def _policy() -> dict[str, Any]:
        return {
            "cleanup_enabled": settings.log_cleanup_enabled,
            "retention_days": settings.log_retention_days,
            "compress_after_days": settings.log_compress_after_days,
            "max_total_mb": settings.log_max_total_mb,
            "file_max_bytes": settings.log_file_max_bytes,
            "cleanup_interval_seconds": settings.log_cleanup_interval_seconds,
        }

    # ------------------------------------------------------------------ #
    # 清理主流程
    # ------------------------------------------------------------------ #
    def run(
        self,
        *,
        dry_run: bool = False,
        retention_days: int | None = None,
        compress_after_days: int | None = None,
        max_total_mb: int | None = None,
    ) -> LogCleanupReport:
        retention = max(1, int(retention_days if retention_days is not None else settings.log_retention_days))
        compress_after = max(
            0,
            int(
                compress_after_days
                if compress_after_days is not None
                else settings.log_compress_after_days
            ),
        )
        max_total = max(
            0,
            int(max_total_mb if max_total_mb is not None else settings.log_max_total_mb),
        )
        resolved_root = self._root()
        report = LogCleanupReport(
            log_dir=(
                str(resolved_root)
                if resolved_root is not None
                else (str(self.log_dir) if self._configured else "")
            ),
            dry_run=bool(dry_run),
            retention_days=retention,
            compress_after_days=compress_after,
            max_total_mb=max_total,
        )
        root = self._root()
        if root is None or not root.is_dir():
            report.finished_at = datetime.now(UTC)
            return report

        files = self._scan_files()
        report.scanned_files = len(files)
        report.scanned_bytes = sum(item.size for item in files)
        today = date.today().strftime("%Y-%m-%d")
        now_ts = datetime.now().timestamp()

        self._rotate_static(files, report, today)
        self._compress(files, report, today, compress_after, now_ts)
        # 压缩产物需要重新纳入过期淘汰扫描，确保「超过保留天数的旧 .log」
        # 不会只被压成 .log.gz 却继续占用磁盘。
        expire_files = files if dry_run else self._scan_files()
        self._expire(expire_files, report, today, retention, now_ts)
        self._enforce_total_cap(report, today, max_total, dry_run)

        if not dry_run:
            self._prune_empty_dirs()
        report.finished_at = datetime.now(UTC)
        return report

    @staticmethod
    def _is_active(item: _LogFile, today: str, now_ts: float) -> bool:
        if item.is_today(today):
            return True
        # 静态文件（error.log 等）由进程长期持有 fd：永远不压缩/删除。
        if item.is_static and item.name.endswith(".log"):
            return True
        return item.name.endswith(".log") and (now_ts - item.mtime) < _ACTIVE_PROTECT_SECONDS

    def _rotate_static(
        self, files: list[_LogFile], report: LogCleanupReport, today: str
    ) -> None:
        for item in files:
            if not (item.is_static and item.name.endswith(".log")):
                continue
            if item.size <= self.static_error_rotate_bytes:
                continue
            report.rotated_static_files += 1
            report.deleted_bytes += item.size
            if report.dry_run:
                continue
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            stem = item.path.name[:-4] or "static"
            target = item.path.with_name(f"{stem}-{timestamp}.log.gz")
            counter = 1
            while target.exists():
                target = item.path.with_name(f"{stem}-{timestamp}-{counter}.log.gz")
                counter += 1
            tmp = target.with_name(f"{target.name}.tmp")
            try:
                with item.path.open("rb") as source, gzip.open(tmp, "wb") as sink:
                    shutil.copyfileobj(source, sink, length=_COMPRESS_CHUNK_BYTES)
                os.replace(tmp, target)
                # 截断而不是 unlink：保持 Nginx 已打开的文件描述符继续可写。
                with item.path.open("r+b") as handle:
                    handle.truncate(0)
            except Exception as exc:
                report.errors.append(f"rotate {item.path}: {type(exc).__name__}: {exc}")
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)

    def _compress(
        self,
        files: list[_LogFile],
        report: LogCleanupReport,
        today: str,
        compress_after_days: int,
        now_ts: float,
    ) -> None:
        if compress_after_days < 1:
            return
        for item in files:
            if not item.name.endswith(".log") or item.is_static:
                continue
            if self._is_active(item, today, now_ts):
                continue
            if item.age_days(now_ts) < compress_after_days:
                continue
            report.compressed_files += 1
            report.compressed_bytes += item.size
            if report.dry_run:
                continue
            target = item.path.with_name(f"{item.path.name}.gz")
            tmp = target.with_name(f"{target.name}.tmp")
            try:
                with item.path.open("rb") as source, gzip.open(tmp, "wb") as sink:
                    shutil.copyfileobj(source, sink, length=_COMPRESS_CHUNK_BYTES)
                os.replace(tmp, target)
                # 保留原 mtime，后续按保留期判断仍以原始日志时间为准。
                os.utime(target, (item.mtime, item.mtime))
                item.path.unlink(missing_ok=True)
            except Exception as exc:
                report.errors.append(f"compress {item.path}: {type(exc).__name__}: {exc}")
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)

    def _expire(
        self,
        files: list[_LogFile],
        report: LogCleanupReport,
        today: str,
        retention_days: int,
        now_ts: float,
    ) -> None:
        for item in files:
            if not item.path.exists():
                continue
            if self._is_active(item, today, now_ts):
                continue
            if item.age_days(now_ts) < retention_days:
                continue
            report.deleted_files += 1
            report.deleted_bytes += item.size
            if report.dry_run:
                continue
            try:
                item.path.unlink(missing_ok=True)
            except OSError as exc:
                report.deleted_files -= 1
                report.deleted_bytes -= item.size
                report.errors.append(f"delete {item.path}: {type(exc).__name__}: {exc}")

    def _enforce_total_cap(
        self,
        report: LogCleanupReport,
        today: str,
        max_total_mb: int,
        dry_run: bool,
    ) -> None:
        if max_total_mb <= 0:
            return
        limit_bytes = max_total_mb * 1024 * 1024
        target_bytes = int(limit_bytes * 0.9)
        files = self._scan_files()
        total = sum(item.size for item in files)
        if total <= limit_bytes:
            return
        now_ts = datetime.now().timestamp()
        candidates = [
            item
            for item in files
            if not self._is_active(item, today, now_ts)
            and not (item.is_static and item.name.endswith(".log"))
        ]
        candidates.sort(key=lambda item: item.mtime)
        for item in candidates:
            if total <= target_bytes:
                break
            report.deleted_files += 1
            report.deleted_bytes += item.size
            total -= item.size
            if dry_run:
                continue
            try:
                item.path.unlink(missing_ok=True)
            except OSError as exc:
                report.deleted_files -= 1
                report.deleted_bytes -= item.size
                total += item.size
                report.errors.append(f"cap-delete {item.path}: {type(exc).__name__}: {exc}")

    def _prune_empty_dirs(self) -> None:
        root = self._root()
        if root is None or not root.is_dir():
            return
        for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
            directory = Path(dirpath)
            if directory == root:
                continue
            # 保留顶层服务目录，仅清理更深层的空日期/历史目录。
            if directory.parent == root:
                continue
            try:
                directory.rmdir()
            except OSError:
                continue


__all__ = ("LogCleanupReport", "LogCleanupService")
