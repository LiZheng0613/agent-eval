"""调用链 Trace 冷数据落盘引擎（Zstd）。

设计目标（Phase 2）：

* 单次执行独立文件，路径契约
  ``{trace_storage_dir}/p_{project_id}/{YYYY-MM}/t_{task_id_or_adhoc}/exec_{execution_id}.json.zst``；
* 同目录临时文件 + ``os.replace`` 原子替换，避免半写损坏；
* 读取时严格校验绝对路径位于根目录且首段为当前 ``p_{project_id}``，防路径穿越；
* 同步压缩/解压统一走 ``asyncio.to_thread``，不阻塞 FastAPI 事件循环。

本模块只负责文件读写，不触碰数据库；执行器与清理任务按需调用。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import zstandard as zstd

from billing_qa.core.config import settings
from billing_qa.core.context import current_secret_values_var
from billing_qa.core.logging import get_logger
from billing_qa.services.capability.placeholders import redact_secrets

logger = get_logger(__name__)

#: 写入 .json.zst 的 10 个重型字段（与规范 Phase 2 Task 2.2 一致）。
HEAVY_TRACE_FIELDS: tuple[str, ...] = (
    "request_payload",
    "response_raw",
    "raw_db_data",
    "tool_calls",
    "evidence",
    "rendered_prompt",
    "simulator_thought",
    "hidden_context_released",
    "generated_sql",
    "api_params",
)

TRACE_SCHEMA_NAME = "billing-qa/execution-trace"
TRACE_SCHEMA_VERSION = 1
TRACE_SUFFIX = ".json.zst"

_DOMAIN_CODE_RE = re.compile(r"^[a-z0-9_-]+$")
_ALLOWED_STAGES = {"dev", "qa"}


def _validate_team(domain_code: str | None, stage: str | None) -> tuple[str, str] | None:
    if not domain_code or not stage:
        return None
    code = str(domain_code).strip().lower()
    stage_lower = str(stage).strip().lower()
    if not _DOMAIN_CODE_RE.fullmatch(code):
        raise TraceStorageError("Trace 业务域编码非法")
    if stage_lower not in _ALLOWED_STAGES:
        raise TraceStorageError("Trace 团队阶段只能是 dev / qa")
    return code, stage_lower


class TraceStorageError(RuntimeError):
    """Trace 落盘/读取失败（路径非法、文件损坏、磁盘不可写等）。"""


@dataclass(frozen=True, slots=True)
class TraceFileRef:
    """一次落盘结果的相对引用与文件大小。"""

    ref: str
    size_bytes: int


class TraceFileStore:
    """按项目/月份/任务分片的 Zstd 执行轨迹存储。"""

    # ---------------------------------------------------------------- 路径
    @property
    def root(self) -> Path:
        return Path(settings.trace_storage_dir).expanduser().resolve()

    def build_ref(
        self,
        project_id: int,
        execution_id: int,
        *,
        domain_code: str | None = None,
        stage: str | None = None,
        task_id: int | None = None,
        month: str | None = None,
    ) -> str:
        """生成相对路径引用（不触盘）。"""
        project_part = f"p_{int(project_id)}"
        month_part = month or datetime.now().strftime("%Y-%m")
        task_part = f"t_{int(task_id)}" if task_id is not None else "t_adhoc"
        team = _validate_team(domain_code, stage)
        prefix = f"{team[0]}/{team[1]}/" if team else ""
        return (
            f"{prefix}{project_part}/{month_part}/{task_part}/"
            f"exec_{int(execution_id)}{TRACE_SUFFIX}"
        )

    def _project_root(
        self,
        project_id: int,
        *,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> Path:
        team = _validate_team(domain_code, stage)
        if team:
            return self.root / team[0] / team[1] / f"p_{int(project_id)}"
        return self.root / f"p_{int(project_id)}"

    def _project_roots(
        self,
        project_id: int,
        *,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> list[Path]:
        roots: list[Path] = []
        team = _validate_team(domain_code, stage)
        if team:
            roots.append(self.root / team[0] / team[1] / f"p_{int(project_id)}")
        roots.append(self.root / f"p_{int(project_id)}")
        return roots

    def _resolve(
        self,
        ref: str,
        project_id: int,
        *,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> Path:
        """把相对引用解析为绝对路径，并校验目录前缀与团队边界。"""
        if not ref or not str(ref).strip():
            raise TraceStorageError("Trace 引用为空")
        raw = str(ref).replace("\\", "/").strip()
        if os.path.isabs(raw):
            raise TraceStorageError("Trace 引用不允许绝对路径")
        parts = Path(raw).parts
        if ".." in parts:
            raise TraceStorageError("Trace 引用包含非法路径片段")
        if not raw.endswith(TRACE_SUFFIX):
            raise TraceStorageError(f"Trace 引用后缀必须为 {TRACE_SUFFIX}")
        root = self.root
        candidate = (root / raw).resolve()
        try:
            relative = candidate.relative_to(root)
        except ValueError as exc:
            raise TraceStorageError("Trace 路径越界") from exc
        expected_project = f"p_{int(project_id)}"
        team = _validate_team(domain_code, stage)
        is_legacy = bool(relative.parts) and relative.parts[0] == expected_project
        is_team = (
            team is not None
            and len(relative.parts) >= 4
            and relative.parts[0] == team[0]
            and relative.parts[1] == team[1]
            and relative.parts[2] == expected_project
        )
        if not (is_legacy or is_team):
            raise TraceStorageError("Trace 路径项目/团队前缀不匹配")
        return candidate

    # ---------------------------------------------------------------- 写入
    async def save_execution_trace(
        self,
        *,
        project_id: int,
        execution_id: int,
        task_id: int | None,
        payload: dict[str, Any],
        trace_ref: str | None = None,
        merge: bool = True,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> TraceFileRef:
        """写入/合并一份执行轨迹，返回相对引用与文件大小。"""
        ref = trace_ref or self.build_ref(
            project_id,
            execution_id,
            domain_code=domain_code,
            stage=stage,
            task_id=task_id,
        )
        path = self._resolve(
            ref, project_id, domain_code=domain_code, stage=stage
        )
        size = await asyncio.to_thread(
            self._save_sync,
            path,
            payload,
            int(project_id),
            int(execution_id),
            task_id,
            merge,
        )
        return TraceFileRef(ref=ref, size_bytes=size)

    async def write_turn_payload(
        self,
        *,
        project_id: int,
        execution_id: int,
        task_id: int | None,
        turn_index: int,
        payload: dict[str, Any],
        trace_ref: str | None = None,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> TraceFileRef:
        """把单轮重型字段合并进执行轨迹文件。"""
        patch = {
            "schema": TRACE_SCHEMA_NAME,
            "schema_version": TRACE_SCHEMA_VERSION,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "turns": {str(int(turn_index)): payload},
        }
        return await self.save_execution_trace(
            project_id=project_id,
            execution_id=execution_id,
            task_id=task_id,
            payload=patch,
            trace_ref=trace_ref,
            merge=True,
            domain_code=domain_code,
            stage=stage,
        )

    async def append_or_save_execution_trace(
        self,
        *,
        project_id: int,
        execution_id: int,
        task_id: int | None,
        payload: dict[str, Any],
        trace_ref: str | None = None,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> TraceFileRef:
        """兼容命名：合并写入执行级元数据 / 轮次载荷。"""
        return await self.save_execution_trace(
            project_id=project_id,
            execution_id=execution_id,
            task_id=task_id,
            payload=payload,
            trace_ref=trace_ref,
            merge=True,
            domain_code=domain_code,
            stage=stage,
        )

    def _save_sync(
        self,
        path: Path,
        payload: dict[str, Any],
        project_id: int,
        execution_id: int,
        task_id: int | None,
        merge: bool,
    ) -> int:
        try:
            existing: dict[str, Any] = {}
            if merge and path.exists():
                existing = self._read_sync(path)
            data = self._merge(existing, payload) if merge else dict(payload)
            data.setdefault("schema", TRACE_SCHEMA_NAME)
            data.setdefault("schema_version", TRACE_SCHEMA_VERSION)
            data.setdefault("project_id", project_id)
            data.setdefault("execution_id", execution_id)
            data.setdefault("task_id", task_id)
            data = redact_secrets(data, current_secret_values_var.get())
            raw = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
            compressor = zstd.ZstdCompressor(level=int(settings.trace_zstd_level))
            compressed = compressor.compress(raw)
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = path.with_name(f".tmp.{uuid.uuid4().hex}")
            try:
                with temp_path.open("wb") as fh:
                    fh.write(compressed)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(temp_path, path)
            finally:
                if temp_path.exists():
                    temp_path.unlink(missing_ok=True)
            return len(compressed)
        except TraceStorageError:
            raise
        except Exception as exc:  # 统一包装为可回退的存储错误
            raise TraceStorageError(f"Trace 写入失败: {type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        """浅合并，``turns`` 按轮次深合并，避免后写覆盖前轮。"""
        merged = dict(base)
        for key, value in patch.items():
            if key == "turns" and isinstance(value, dict):
                turns = dict(merged.get("turns") or {})
                turns.update(value)
                merged["turns"] = turns
            else:
                merged[key] = value
        return merged

    # ---------------------------------------------------------------- 读取
    async def read_execution_trace(
        self,
        *,
        project_id: int,
        ref: str,
        missing_ok: bool = True,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> dict[str, Any] | None:
        """读取并解压执行轨迹；文件不存在时可返回 ``None``。"""
        path = self._resolve(
            ref, project_id, domain_code=domain_code, stage=stage
        )
        try:
            return await asyncio.to_thread(self._read_sync, path)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        except TraceStorageError:
            raise
        except Exception as exc:
            raise TraceStorageError(
                f"Trace 读取失败: {type(exc).__name__}: {exc}"
            ) from exc

    @staticmethod
    def _read_sync(path: Path) -> dict[str, Any]:
        decompressor = zstd.ZstdDecompressor()
        with path.open("rb") as fh, decompressor.stream_reader(fh) as reader:
            raw = reader.read()
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise TraceStorageError("Trace 文件内容不是 JSON 对象")
        return data

    # ---------------------------------------------------------------- 清理
    async def delete_expired(
        self,
        *,
        project_id: int,
        cutoff: datetime,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> int:
        """删除该项目团队目录与历史目录中过期轨迹文件与空目录。"""
        roots = self._project_roots(
            project_id, domain_code=domain_code, stage=stage
        )
        return await asyncio.to_thread(self._delete_expired_sync, roots, cutoff)

    async def count_expired(
        self,
        *,
        project_id: int,
        cutoff: datetime,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> int:
        """统计该项目团队目录与历史目录下过期轨迹文件数。"""
        roots = self._project_roots(
            project_id, domain_code=domain_code, stage=stage
        )
        return await asyncio.to_thread(self._count_expired_sync, roots, cutoff)

    @staticmethod
    def _iter_trace_files(roots: list[Path]):
        for project_root in roots:
            if not project_root.exists():
                continue
            for path in project_root.rglob("*"):
                if path.is_file() and (
                    path.name.endswith(TRACE_SUFFIX)
                    or path.name.startswith(".tmp.")
                ):
                    yield path

    @classmethod
    def _count_expired_sync(cls, roots: list[Path], cutoff: datetime) -> int:
        cutoff_ts = cutoff.timestamp()
        total = 0
        for path in cls._iter_trace_files(roots):
            try:
                if path.stat().st_mtime < cutoff_ts:
                    total += 1
            except OSError:
                continue
        return total

    @classmethod
    def _delete_expired_sync(cls, roots: list[Path], cutoff: datetime) -> int:
        removed = 0
        cutoff_ts = cutoff.timestamp()
        for project_root in roots:
            if not project_root.exists():
                continue
            for path in project_root.rglob("*"):
                if not path.is_file():
                    continue
                if not (
                    path.name.endswith(TRACE_SUFFIX)
                    or path.name.startswith(".tmp.")
                ):
                    continue
                try:
                    if path.stat().st_mtime >= cutoff_ts:
                        continue
                    path.unlink(missing_ok=True)
                    removed += 1
                except FileNotFoundError:
                    continue
                except OSError:
                    logger.warning(
                        "删除过期 Trace 文件失败: %s", path, exc_info=True
                    )
            # 自底向上删除空目录，但只删到本团队/项目根，不碰父级域目录。
            for directory in sorted(
                (item for item in project_root.rglob("*") if item.is_dir()),
                key=lambda item: len(item.parts),
                reverse=True,
            ):
                with contextlib.suppress(OSError):
                    directory.rmdir()
            with contextlib.suppress(OSError):
                project_root.rmdir()
        return removed

    async def delete_execution_trace(
        self,
        *,
        project_id: int,
        ref: str,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> bool:
        """删除单份执行轨迹（幂等）。"""
        path = self._resolve(
            ref, project_id, domain_code=domain_code, stage=stage
        )
        return await asyncio.to_thread(self._unlink_sync, path)

    @staticmethod
    def _unlink_sync(path: Path) -> bool:
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False

    async def get_project_storage_stats(
        self,
        project_id: int,
        *,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> dict[str, int]:
        """统计该团队目录（含历史兼容目录）的文件数与总字节数。"""
        roots = self._project_roots(
            project_id, domain_code=domain_code, stage=stage
        )
        return await asyncio.to_thread(self._storage_stats_sync, roots)

    @classmethod
    def _storage_stats_sync(cls, roots: list[Path]) -> dict[str, int]:
        files = 0
        size_bytes = 0
        for path in cls._iter_trace_files(roots):
            try:
                size_bytes += int(path.stat().st_size)
                files += 1
            except OSError:
                continue
        return {"files": files, "size_bytes": size_bytes}

    def ensure_project_dir(
        self,
        project_id: int,
        *,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> Path:
        """确保项目目录存在（测试/运维辅助）。"""
        path = self._project_root(
            project_id, domain_code=domain_code, stage=stage
        )
        path.mkdir(parents=True, exist_ok=True)
        return path


trace_store = TraceFileStore()
