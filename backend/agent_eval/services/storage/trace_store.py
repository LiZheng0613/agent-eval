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
import contextvars
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import zstandard as zstd

from agent_eval.core.config import settings
from agent_eval.core.context import current_secret_values_var
from agent_eval.core.crypto import DecryptionError, decrypt_value, encrypt_value
from agent_eval.core.logging import get_logger
from agent_eval.core.secret_masker import mask_nested
from agent_eval.services.capability.placeholders import redact_secrets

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
    # ARCH-006：外部调用链多轨数据仅落冷盘，PG turn_trace 零新增列
    "telemetry_tracks",
)

#: 同步阶段已产出、异步回填绝不允许覆盖的轮次字段（ARCH-006 §4.3 Merge Safety）。
_PROTECTED_TURN_FIELDS: frozenset[str] = frozenset(
    {
        "query",
        "final_answer",
        "tool_calls",
        "generated_sql",
        "raw_db_data",
        "latency_ms",
        "ttft_ms",
        "session_id",
        "intent",
        "api_params",
        "case_snapshot",
        "simulator_thought",
        "rendered_prompt",
    }
)

TRACE_SCHEMA_NAME = "agent-eval/execution-trace"
TRACE_SCHEMA_VERSION = 1
TRACE_SUFFIX = ".json.zst"
#: journal 文件后缀（``exec_{id}.journal.json.zst``）：与主文件同目录追加重放轮次
JOURNAL_SUFFIX = ".journal" + TRACE_SUFFIX
#: 阶段 A 运行期动态密钥旁路文件后缀（Fernet 加密，永不对外返回）
SECRETS_SUFFIX = ".secrets.enc"

_DOMAIN_CODE_RE = re.compile(r"^[a-z0-9_-]+$")
_ALLOWED_STAGES = {"dev", "qa"}

#: P1-3：整份 Trace 写入前保留的安全余量（占解压硬上限的比例）。
TRACE_WRITE_BUDGET_RATIO = 0.9

# ---------------------------------------------------------------------- #
# ARCH-008 §4.7：Trace 写盘独立线程池 + 按事件循环懒绑定信号量
# ---------------------------------------------------------------------- #
_write_executors: WeakKeyDictionary[Any, ThreadPoolExecutor] = WeakKeyDictionary()
_write_semaphores: WeakKeyDictionary[Any, asyncio.Semaphore] = WeakKeyDictionary()
#: R2-P3-2：当前 Task 持有写盘许可的深度。使用 Task 作为 key（而不是
#: ``ContextVar``），避免 ``asyncio.create_task()`` 子任务继承父任务 depth>0
#: 后绕过信号量。仅同一 Task 的嵌套调用可重入。
_write_permit_depths: WeakKeyDictionary[Any, int] = WeakKeyDictionary()
_trace_metrics: dict[str, float] = {
    "inflight": 0,
    "total": 0,
    "wait_ms_sum": 0.0,
    "wait_ms_count": 0,
}
_metrics_lock = threading.Lock()


def _write_executor() -> ThreadPoolExecutor:
    loop = asyncio.get_running_loop()
    executor = _write_executors.get(loop)
    if executor is None:
        executor = ThreadPoolExecutor(
            max_workers=max(1, int(settings.trace_write_concurrency)),
            thread_name_prefix="trace-write",
        )
        _write_executors[loop] = executor
    return executor


async def _run_write(fn, /, *args):
    # R2-P3-2：写盘入口自身获取许可，保证绕过 ``_save_turn`` / ``_finalize``
    # 直接调用 ``save_execution_trace`` / ``write_turn_payload`` 的路径同样受限；
    # 同一 Task 的嵌套调用由 ``write_permit`` 的可重入计数放行，不会自锁。
    async with write_permit():
        # 独立线程池不会自动复制 ContextVar；手动复制以保留当前执行的运行期密钥
        # 脱敏集合（否则写盘线程会以空集合脱敏，导致 Token 明文落盘）。
        context = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(
            _write_executor(), context.run, fn, *args
        )


def _write_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _write_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(
            max(1, int(settings.trace_write_concurrency))
        )
        _write_semaphores[loop] = semaphore
    return semaphore


@asynccontextmanager
async def write_permit():
    """Trace 写入许可（进程内、按事件循环隔离、同一 Task 可重入）。

    调用方必须在**获取 DB 会话之前**进入该上下文：任意时刻最多
    ``TRACE_WRITE_CONCURRENCY`` 个协程同时进入 DB 事务，其余协程零占用
    DB 连接与行锁，彻底避免「锁内等写盘拖死连接池」。

    R2-P3-2：重入只允许同一 ``asyncio.Task``（按 Task 计数），
    ``create_task`` 创建的子任务不继承许可，必须重新 acquire。
    """
    task = asyncio.current_task()
    depth = _write_permit_depths.get(task, 0) if task is not None else 0
    if depth > 0:
        _write_permit_depths[task] = depth + 1
        try:
            yield
        finally:
            _write_permit_depths[task] = depth
        return
    semaphore = _write_semaphore()
    started = time.perf_counter()
    await semaphore.acquire()
    waited_ms = max(0.0, (time.perf_counter() - started) * 1000.0)
    with _metrics_lock:
        _trace_metrics["inflight"] += 1
        _trace_metrics["total"] += 1
        _trace_metrics["wait_ms_sum"] += waited_ms
        _trace_metrics["wait_ms_count"] += 1
    if task is not None:
        _write_permit_depths[task] = 1
    try:
        yield
    finally:
        if task is not None:
            _write_permit_depths.pop(task, None)
        with _metrics_lock:
            _trace_metrics["inflight"] = max(0, _trace_metrics["inflight"] - 1)
        semaphore.release()


def trace_write_metrics() -> dict[str, float]:
    """返回当前进程 Trace 写盘观测值（供 Worker 心跳与 /metrics）。"""
    with _metrics_lock:
        inflight = float(_trace_metrics["inflight"])
        total = float(_trace_metrics["total"])
        count = float(_trace_metrics["wait_ms_count"])
        wait_sum = float(_trace_metrics["wait_ms_sum"])
    return {
        "inflight": inflight,
        "total": total,
        "wait_ms_sum": wait_sum,
        "wait_ms_count": count,
        "wait_ms_avg": round(wait_sum / count, 2) if count > 0 else 0.0,
    }


def reset_trace_metrics_for_tests() -> None:
    with _metrics_lock:
        for key in _trace_metrics:
            _trace_metrics[key] = 0
    # 测试间设置可能不同且事件循环可能被复用：清空按 loop 缓存的信号量，
    # 保证下一个用例按最新 ``TRACE_WRITE_CONCURRENCY`` 重建（仅在无在途许可时调用）。
    _write_semaphores.clear()


def shutdown_write_executor() -> None:
    """进程退出时优雅关闭全部写线程池。"""
    executors = list(_write_executors.values())
    _write_executors.clear()
    _write_semaphores.clear()
    for executor in executors:
        with contextlib.suppress(Exception):
            executor.shutdown(wait=True)


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    except Exception:
        return 0


def _iter_telemetry_tracks(payload: dict[str, Any]):
    turns = payload.get("turns")
    if not isinstance(turns, dict):
        return
    for turn in turns.values():
        if not isinstance(turn, dict):
            continue
        tracks = turn.get("telemetry_tracks")
        if isinstance(tracks, dict):
            for key, track in tracks.items():
                if isinstance(track, dict):
                    yield str(key), track


def _mask_telemetry_keys(data: dict[str, Any]) -> None:
    """对遥测载荷做按键名的兜底掩码（P1-03 / P1-05 / P2-04 / P2-05）。

    即使在阶段 B cron 等需要按键名兜底的上下文，也需覆盖整份 ``telemetry``
    与每条轨道的 ``model_thinking`` / ``raw_payload`` / ``nodes`` / ``data_queries``。
    仅处理遥测子树，绝不触碰主 Trace 的 ``statement`` / ``columns`` / ``rows``
    等业务字段（这些键名本身不会被 ``is_sensitive_key`` 命中）。
    """
    telemetry_root = data.get("telemetry")
    if isinstance(telemetry_root, dict):
        # R1-A27：runtime_secrets_discarded 等布尔元数据标记键名含 "secret" 字样，
        # 不能被通用敏感键脱敏成 "***"；需保持原始布尔值供 refresh_guard 读取。
        preserved_flags = {
            key: telemetry_root[key]
            for key in ("runtime_secrets_discarded",)
            if key in telemetry_root
        }
        masked_root = mask_nested(telemetry_root)
        for key, value in preserved_flags.items():
            if isinstance(masked_root, dict):
                masked_root[key] = value
        data["telemetry"] = masked_root
    for _, track in _iter_telemetry_tracks(data):
        for key, value in list(track.items()):
            if isinstance(value, (dict, list)):
                track[key] = mask_nested(value)


def _trim_track_once(track: dict[str, Any]) -> bool:
    """裁剪单条轨道的一个大字段；返回是否发生变化（P1-3）。"""
    raw = track.get("raw_payload")
    if raw and not (isinstance(raw, dict) and raw.get("_truncated")):
        track["raw_payload"] = {"_truncated": True}
        return True
    for query in track.get("data_queries") or []:
        if not isinstance(query, dict):
            continue
        raw_result = query.get("raw_result")
        if raw_result and not (
            isinstance(raw_result, dict) and raw_result.get("_truncated")
        ):
            query["raw_result"] = {"_truncated": True}
            return True
    for query in track.get("data_queries") or []:
        if not isinstance(query, dict):
            continue
        rows = query.get("rows")
        if isinstance(rows, list) and rows:
            next_rows = rows[: len(rows) // 2] if len(rows) > 1 else []
            if len(next_rows) < len(rows):
                query["rows"] = next_rows
                query["rows_truncated"] = True
                return True
    for node in track.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        for key in ("raw", "input_data", "output_data"):
            value = node.get(key)
            if value in (None, {}, [], ""):
                continue
            if key != "raw" and value == {"_truncated": True}:
                continue
            node[key] = None if key == "raw" else {"_truncated": True}
            return True
    thinking = track.get("model_thinking")
    if isinstance(thinking, str) and len(thinking) > 1000:
        track["model_thinking"] = thinking[:1000]
        return True
    return False


def _collapse_track(track_key: str, track: dict[str, Any]) -> bool:
    """保底：把轨道压缩成最小可辨识标记，仍保留 track_key/track_label。"""
    label = track.get("track_label") or track_key
    minimal = {
        "track_key": str(track.get("track_key") or track_key),
        "track_label": str(label),
        "status": "ERROR",
        "_truncated": True,
    }
    if track == minimal:
        return False
    track.clear()
    track.update(minimal)
    return True


def trim_telemetry_payload(
    payload: dict[str, Any], budget_bytes: int
) -> dict[str, Any]:
    """P1-3：迭代裁剪遥测轨道大字段，使整份 payload 序列化体积落入预算。

    仅裁剪 ``turns[*].telemetry_tracks`` 内的遥测数据（``raw_payload`` /
    ``raw_result`` / ``rows`` / 节点原始报文 / 超长思考），绝不触碰主 Trace 的
    request/response、tool_calls、final_answer 等重型字段。
    """
    budget = max(1, int(budget_bytes))
    size = _json_size(payload)
    guard = 0
    while size > budget and guard < 10000:
        guard += 1
        changed = False
        for _, track in _iter_telemetry_tracks(payload):
            if _trim_track_once(track):
                changed = True
                break
        if not changed:
            for track_key, track in _iter_telemetry_tracks(payload):
                if _collapse_track(track_key, track):
                    changed = True
                    break
        if not changed:
            break
        new_size = _json_size(payload)
        if new_size >= size:
            # 确认未收缩时尝试彻底折叠至最小，避免任何无益重序列化空转
            collapsed = False
            for track_key, track in _iter_telemetry_tracks(payload):
                if _collapse_track(track_key, track):
                    collapsed = True
            if not collapsed:
                break
            new_size = _json_size(payload)
            if new_size >= size:
                size = new_size
                break
        size = new_size
    if size > budget:
        logger.warning(
            "Trace 遥测数据裁剪后仍超过预算 budget=%s size=%s", budget, size
        )
    return payload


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


class RuntimeSecretsReadError(TraceStorageError):
    """运行期密钥旁路文件存在但不可读/损坏/解密失败（A3-04）。

    与「文件不存在」严格区分：调用方据此保留旁路文件、不得按无密钥处理，
    更不得把未脱敏的遥测落盘或写入 ``runtime_secrets_discarded``。
    """

    def __init__(self, message: str, *, reason: str = "unreadable") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class TraceFileRef:
    """一次落盘结果的相对引用与文件大小。"""

    ref: str
    size_bytes: int
    # P2 修复：写盘完成瞬间的主文件 / journal 身份（st_ino, st_size, st_mtime_ns），
    # 供围栏失效回滚时判断「写后是否又被并发写入」，避免误删他人轮次。
    main_ident: tuple[int, int, int] | None = None
    journal_ident: tuple[int, int, int] | None = None


class TraceFileStore:
    """按项目/月份/任务分片的 Zstd 执行轨迹存储。"""

    @staticmethod
    def write_permit():
        """获取 Trace 写入许可（详见模块级 :func:`write_permit`）。"""
        return write_permit()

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
        project_part = f"p_{int(project_id)}"
        candidates: list[Path] = [self.root / project_part]
        team = _validate_team(domain_code, stage)
        if team:
            candidates.append(self.root / team[0] / team[1] / project_part)
        # AUDIT-061：项目晋升 / 换域后，历史 {domain}/{stage}/p_{id}/ 目录仍是
        # 本项目轨迹；按项目目录名宽松发现全部团队目录，避免旧目录成为永久孤儿。
        try:
            for domain_dir in self.root.iterdir():
                if not domain_dir.is_dir():
                    continue
                for stage_dir in domain_dir.iterdir():
                    if not stage_dir.is_dir():
                        continue
                    candidate = stage_dir / project_part
                    if candidate.is_dir():
                        candidates.append(candidate)
        except OSError:
            logger.debug("扫描历史 Trace 团队目录失败 project_id=%s", project_id, exc_info=True)
        roots: list[Path] = []
        seen: set[Path] = set()
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            roots.append(candidate)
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
        size = await _run_write(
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
        """把单轮重型字段写入执行轨迹（R2 FINAL-25 写入优化）。

        * 主文件不存在（首轮）：直接写主文件，保持历史单文件布局；
        * 主文件已存在：**追加**一个 zstd 帧到同目录 journal 文件
          ``exec_{id}.journal.json.zst``，不再每轮「整文件解压 → 合并 → 重压缩」，
          N 轮写入总成本由 O(N²) 降为 O(N)；
        * 读取时自动合并主文件 + journal（journal 中同一轮次覆盖主文件）；
          执行级 ``merge=True`` 写入时顺手把 journal 压实回主文件并删除 journal，
          存量单文件 ``.json.zst`` 读取路径 100% 不变。
        """
        ref = trace_ref or self.build_ref(
            project_id,
            execution_id,
            domain_code=domain_code,
            stage=stage,
            task_id=task_id,
        )
        path = self._resolve(ref, project_id, domain_code=domain_code, stage=stage)
        patch = {
            "schema": TRACE_SCHEMA_NAME,
            "schema_version": TRACE_SCHEMA_VERSION,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "turns": {str(int(turn_index)): payload},
        }
        size, main_ident, journal_ident = await _run_write(
            self._write_turn_sync,
            path,
            patch,
            int(project_id),
            int(execution_id),
            task_id,
        )
        return TraceFileRef(
            ref=ref,
            size_bytes=size,
            main_ident=main_ident,
            journal_ident=journal_ident,
        )

    @dataclass(frozen=True, slots=True)
    class TurnFileMarks:
        """轮次写盘前的主文件 / journal 水位与身份（``None`` 表示文件不存在）。

        ``*_ident`` 为 ``(st_ino, st_size, st_mtime_ns)``：回滚时据此确认文件
        仍是写前 / 写后的同一份内容，避免并发 worker 的轮次被误删。
        """

        main_size: int | None
        journal_size: int | None
        main_ident: tuple[int, int, int] | None = None
        journal_ident: tuple[int, int, int] | None = None

    @staticmethod
    def _stat_ident(path: Path) -> tuple[int, int, int] | None:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return (int(stat.st_ino), int(stat.st_size), int(stat.st_mtime_ns))

    def _file_marks_sync(
        self,
        ref: str,
        project_id: int,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> TurnFileMarks:
        path = self._resolve(
            ref, project_id, domain_code=domain_code, stage=stage
        )
        journal = self._journal_path(path)
        main_ident = self._stat_ident(path)
        journal_ident = self._stat_ident(journal)
        return TraceFileStore.TurnFileMarks(
            main_size=main_ident[1] if main_ident is not None else None,
            journal_size=journal_ident[1] if journal_ident is not None else None,
            main_ident=main_ident,
            journal_ident=journal_ident,
        )

    async def turn_file_marks(
        self,
        *,
        project_id: int,
        execution_id: int,
        trace_ref: str,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> TurnFileMarks:
        """AUDIT-006：记录轮次写盘前的文件水位，供围栏失效时回滚刚写出的孤儿轮次。"""
        return await _run_write(
            self._file_marks_sync,
            str(trace_ref),
            int(project_id),
            domain_code,
            stage,
        )

    @staticmethod
    def _truncate_sync(path: Path, size: int | None) -> bool:
        """把文件截断回 ``size``；``None`` 表示写盘前不存在，直接删除。"""
        if not path.exists():
            return False
        if size is None:
            path.unlink(missing_ok=True)
            return True
        with path.open("r+b") as fh:
            fh.truncate(int(size))
            fh.flush()
            os.fsync(fh.fileno())
        return True

    def _discard_turn_sync(
        self,
        ref: str,
        project_id: int,
        marks: TurnFileMarks,
        domain_code: str | None = None,
        stage: str | None = None,
        written: TraceFileRef | None = None,
    ) -> None:
        """围栏失效后回滚本轮写盘：journal 截回写前水位；首轮直写主文件时删除主文件。

        主文件水位与写前不一致说明期间已有其他写入（压实 / 新租约重建），
        此时放弃回滚以免误伤；任何异常只记日志，绝不向上抛。

        P2 修复：仅比较字节数不足以识别并发写入——另一 worker 写入同样大小的
        内容时仍会误删。这里改为比较 ``(st_ino, st_size, st_mtime_ns)`` 身份：
        * 首轮（写前主文件不存在）：只有当前主文件仍等于本次「写后身份」才删除；
        * 追加 journal：写后 journal 身份必须未变化，且主文件仍是写前身份。
        身份缺失或已变化时跳过回滚并告警，绝不删除他人的轮次。
        """
        path = self._resolve(ref, project_id, domain_code=domain_code, stage=stage)
        journal = self._journal_path(path)
        current_main = self._stat_ident(path)
        current_journal = self._stat_ident(journal)
        if marks.main_size is None:
            # 首轮：主文件由本次写出，直接删除（journal 若存在一并清理）。
            if current_main is None:
                journal.unlink(missing_ok=True)
                return
            if written is None:
                logger.warning(
                    "跳过孤儿轮次回滚：缺少写后主文件身份（可能有并发写入） ref=%s",
                    ref,
                )
                return
            if current_main != written.main_ident:
                logger.warning(
                    "跳过孤儿轮次回滚：主文件写后身份已变化（检测到并发写入） ref=%s",
                    ref,
                )
                return
            if current_journal != written.journal_ident:
                logger.warning(
                    "跳过孤儿轮次回滚：journal 写后身份已变化（检测到并发写入） ref=%s",
                    ref,
                )
                return
            path.unlink(missing_ok=True)
            journal.unlink(missing_ok=True)
            return
        if marks.main_ident is not None:
            if current_main != marks.main_ident:
                return
        elif current_main is None or current_main[1] != marks.main_size:
            return
        # journal 自写后发生变化，说明另一 worker 已追加轮次，放弃截断。
        if written is not None and current_journal != written.journal_ident:
            logger.warning(
                "跳过孤儿轮次回滚：journal 写后身份已变化（检测到并发写入） ref=%s",
                ref,
            )
            return
        if marks.journal_size is None:
            journal.unlink(missing_ok=True)
            return
        self._truncate_sync(journal, marks.journal_size)

    async def discard_turn_payload(
        self,
        *,
        project_id: int,
        execution_id: int,
        trace_ref: str,
        marks: TurnFileMarks,
        domain_code: str | None = None,
        stage: str | None = None,
        written: TraceFileRef | None = None,
    ) -> None:
        """AUDIT-006：清理围栏失效后刚写出的孤儿轮次（尽力而为，失败仅告警）。"""
        try:
            await _run_write(
                self._discard_turn_sync,
                str(trace_ref),
                int(project_id),
                marks,
                domain_code,
                stage,
                written,
            )
        except Exception:
            logger.warning(
                "回滚孤儿轮次写盘失败 execution=%s ref=%s",
                execution_id,
                trace_ref,
                exc_info=True,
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

    # ---------------------------------------------------------------- journal
    @staticmethod
    def _journal_path(path: Path) -> Path:
        """与主文件同目录的追加式 journal：``exec_{id}.journal.json.zst``。"""
        return path.with_name(f"{path.name[: -len(TRACE_SUFFIX)]}.journal{TRACE_SUFFIX}")

    _JOURNAL_HEADER = 8  # 每帧前置 8 字节大端长度，便于逐帧读取与解压上限控制

    def _append_journal_sync(self, journal: Path, patch: dict[str, Any]) -> int:
        """向 journal 追加一个 zstd 帧（长度前缀 + 压缩 JSON）。"""
        payload = redact_secrets(patch, current_secret_values_var.get())
        raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        compressor = zstd.ZstdCompressor(level=int(settings.trace_zstd_level))
        compressed = compressor.compress(raw)
        journal.parent.mkdir(parents=True, exist_ok=True)
        with journal.open("ab") as fh:
            fh.write(len(compressed).to_bytes(TraceFileStore._JOURNAL_HEADER, "big"))
            fh.write(compressed)
            fh.flush()
            os.fsync(fh.fileno())
        return len(compressed)

    def _write_turn_sync(
        self,
        path: Path,
        patch: dict[str, Any],
        project_id: int,
        execution_id: int,
        task_id: int | None,
    ) -> tuple[int, tuple[int, int, int] | None, tuple[int, int, int] | None]:
        try:
            if not path.exists():
                # 首轮：主文件尚不存在，直接写主文件（保持单文件布局与历史契约）
                size = self._save_sync(path, patch, project_id, execution_id, task_id, False)
            else:
                size = self._append_journal_sync(self._journal_path(path), patch)
            # 写后身份必须与写动作在同一受许可线程内采样：若期间有并发写入，
            # 回滚时与 ``written`` 身份不一致即可安全跳过。
            return size, self._stat_ident(path), self._stat_ident(self._journal_path(path))
        except TraceStorageError:
            raise
        except Exception as exc:  # 统一包装为可回退的存储错误
            raise TraceStorageError(f"Trace 写入失败: {type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _read_journal_sync(journal: Path) -> list[dict[str, Any]]:
        """逐帧读取 journal；尾部不完整帧（进程中途崩溃）忽略并告警。"""
        frames: list[dict[str, Any]] = []
        decompressor = zstd.ZstdDecompressor()
        max_bytes = int(settings.trace_max_decompressed_bytes)
        with journal.open("rb") as fh:
            while True:
                header = fh.read(TraceFileStore._JOURNAL_HEADER)
                if len(header) < TraceFileStore._JOURNAL_HEADER:
                    if header:
                        logger.warning("Trace journal 尾部帧头不完整，已忽略: %s", journal)
                    break
                length = int.from_bytes(header, "big")
                if length <= 0 or length > max_bytes:
                    logger.warning("Trace journal 帧长度非法（%d），已忽略: %s", length, journal)
                    break
                frame = fh.read(length)
                if len(frame) < length:
                    logger.warning("Trace journal 尾部帧不完整，已忽略: %s", journal)
                    break
                try:
                    raw = decompressor.decompress(frame, max_output_size=max_bytes)
                    payload = json.loads(raw.decode("utf-8"))
                except Exception as exc:
                    logger.warning("Trace journal 帧损坏，已忽略: %s (%s)", journal, exc)
                    continue
                if isinstance(payload, dict):
                    frames.append(payload)
        return frames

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
            journal = self._journal_path(path)
            if merge and path.exists():
                existing = self._read_sync(path)
            data = self._merge(existing, payload) if merge else dict(payload)
            # P1-3：合并后若超过解压硬上限，自动裁剪遥测大字段（保底不损坏主 Trace）。
            write_budget = max(
                1, int(int(settings.trace_max_decompressed_bytes) * TRACE_WRITE_BUDGET_RATIO)
            )
            data = trim_telemetry_payload(data, write_budget)
            data.setdefault("schema", TRACE_SCHEMA_NAME)
            data.setdefault("schema_version", TRACE_SCHEMA_VERSION)
            data.setdefault("project_id", project_id)
            data.setdefault("execution_id", execution_id)
            data.setdefault("task_id", task_id)
            _mask_telemetry_keys(data)
            data = redact_secrets(data, current_secret_values_var.get())
            raw = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
            max_bytes = int(settings.trace_max_decompressed_bytes)
            if len(raw) > max_bytes:
                raise TraceStorageError(
                    f"Trace 序列化体积超过读取上限 {max_bytes} 字节（actual={len(raw)}），拒绝写入不可读文件"
                )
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
            # 执行级写入即压实：journal 中的轮次已合并进主文件，删除 journal
            if journal.exists():
                journal.unlink(missing_ok=True)
            return len(compressed)
        except TraceStorageError:
            raise
        except Exception as exc:  # 统一包装为可回退的存储错误
            raise TraceStorageError(f"Trace 写入失败: {type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        """深度合并执行轨迹：``turns`` 按轮次合并，多轨数据按 ``track_key`` 增量共存。

        仅异步回填路径会写入 ``telemetry_tracks`` / 根键 ``telemetry``；同步阶段
        已产出的主回答、tool_calls、generated_sql、raw_db_data 等字段受保护，
        绝不会被晚到的回填补丁覆盖。
        """
        merged = dict(base)
        for key, value in patch.items():
            if key == "turns" and isinstance(value, dict):
                turns = dict(merged.get("turns") or {})
                for turn_key, turn_patch in value.items():
                    current = turns.get(turn_key)
                    if isinstance(current, dict) and isinstance(turn_patch, dict):
                        turns[str(turn_key)] = TraceFileStore._merge_turn(
                            current, turn_patch
                        )
                    else:
                        turns[str(turn_key)] = turn_patch
                merged["turns"] = turns
            elif key == "telemetry" and isinstance(value, dict):
                existing = merged.get("telemetry")
                merged["telemetry"] = (
                    TraceFileStore._deep_merge(existing, value)
                    if isinstance(existing, dict)
                    else value
                )
            else:
                merged[key] = value
        return merged

    @staticmethod
    def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        for key, value in patch.items():
            current = merged.get(key)
            if isinstance(current, dict) and isinstance(value, dict):
                merged[key] = TraceFileStore._deep_merge(current, value)
            else:
                merged[key] = value
        return merged

    @staticmethod
    def _merge_turn(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        merged = dict(base)
        for key, value in patch.items():
            if key == "telemetry_tracks" and isinstance(value, dict):
                # P2-9：按 track_key 整轨原子替换，重拉后不残留旧键。
                current_tracks = merged.get(key)
                tracks = dict(current_tracks) if isinstance(current_tracks, dict) else {}
                for track_key, track_value in value.items():
                    tracks[str(track_key)] = track_value
                merged[key] = tracks
                continue
            if key == "telemetry":
                current = merged.get(key)
                merged[key] = (
                    TraceFileStore._deep_merge(current, value)
                    if isinstance(current, dict) and isinstance(value, dict)
                    else value
                )
                continue
            if key in _PROTECTED_TURN_FIELDS and merged.get(key) not in (
                None,
                "",
                [],
                {},
            ):
                continue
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

    #: 帧头未记录解压大小时的保守估算倍数（zstd-3 压缩 JSON 文本常见 4~10 倍）。
    _UNKNOWN_SIZE_RATIO = 10
    #: 估算体积时每帧最多读取的字节数：zstd 帧头最大 18 字节，略多读以兼容带字典 ID 的帧。
    _FRAME_HEAD_BYTES = 32

    async def estimate_decompressed_size(
        self,
        *,
        project_id: int,
        ref: str,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> int | None:
        """估算执行轨迹解压后的字节数（主文件 + journal），只读 zstd 帧头、不解压。

        供批量导出按体积切批：避免固定条数分批在重型 Trace 下把整批解压结果
        同时留在内存。文件不存在或引用非法返回 ``None``。
        """
        try:
            path = self._resolve(ref, project_id, domain_code=domain_code, stage=stage)
        except TraceStorageError:
            return None
        try:
            return await asyncio.to_thread(self._estimate_sync, path)
        except Exception:
            logger.warning(
                "Trace 体积估算失败，按未知体积处理 ref=%s", ref, exc_info=True
            )
            return None

    @classmethod
    def _estimate_sync(cls, path: Path) -> int | None:
        if not path.exists():
            return None
        with path.open("rb") as fh:
            head = fh.read(cls._FRAME_HEAD_BYTES)
        total = cls._frame_size_or_fallback(head, path.stat().st_size)
        journal = cls._journal_path(path)
        if journal.exists():
            with journal.open("rb") as fh:
                while True:
                    header = fh.read(cls._JOURNAL_HEADER)
                    if len(header) < cls._JOURNAL_HEADER:
                        break
                    length = int.from_bytes(header, "big")
                    if length <= 0:
                        break
                    head = fh.read(min(length, cls._FRAME_HEAD_BYTES))
                    total += cls._frame_size_or_fallback(head, length)
                    fh.seek(max(0, length - len(head)), os.SEEK_CUR)
        return total

    @staticmethod
    def _frame_size_or_fallback(head: bytes, compressed_size: int) -> int:
        try:
            size = int(zstd.frame_content_size(head))
        except Exception:
            # R1-A15：zstandard 并无 ZSTD_CONTENTSIZE_UNKNOWN，且 CONTENTSIZE_UNKNOWN
            # 是无符号大数；坏帧头/无 content size 统一用负数哨兵触发降级估算。
            size = -1
        unknown = int(getattr(zstd, "CONTENTSIZE_UNKNOWN", 0) or 0)
        if (
            size < 0
            or (unknown > 0 and size >= unknown)
            or size > (1 << 62)
        ):
            return max(1, compressed_size) * TraceFileStore._UNKNOWN_SIZE_RATIO
        return size

    @classmethod
    def _read_sync(cls, path: Path) -> dict[str, Any]:
        """读取主文件（分块流式解压 + 字节上限）并合并 journal 中的追加轮次。"""
        data = cls._read_main_sync(path)
        journal = cls._journal_path(path)
        if journal.exists():
            turns = dict(data.get("turns") or {})
            for frame in cls._read_journal_sync(journal):
                for key, value in (frame.get("turns") or {}).items():
                    if isinstance(value, dict):
                        turns[str(key)] = value
            data["turns"] = turns
        return data

    @staticmethod
    def _read_main_sync(path: Path) -> dict[str, Any]:
        """分块流式解压主文件；累计字节超过 ``TRACE_MAX_DECOMPRESSED_BYTES`` 立即中止。"""
        max_bytes = int(settings.trace_max_decompressed_bytes)
        decompressor = zstd.ZstdDecompressor()
        chunks: list[bytes] = []
        total = 0
        with path.open("rb") as fh, decompressor.stream_reader(fh, read_across_frames=True) as reader:
            while True:
                chunk = reader.read(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise TraceStorageError(
                        f"Trace 解压后超过上限 {max_bytes} 字节（疑似解压炸弹或异常大文件），已中止读取"
                    )
                chunks.append(chunk)
        raw = b"".join(chunks)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise TraceStorageError("Trace 文件内容不是 JSON 对象")
        return data

    # ---------------------------------------------------------------- 运行期密钥旁路
    def _secrets_path(
        self,
        ref: str,
        project_id: int,
        *,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> Path:
        path = self._resolve(ref, project_id, domain_code=domain_code, stage=stage)
        return path.with_name(f"{path.name[: -len(TRACE_SUFFIX)]}{SECRETS_SUFFIX}")

    async def write_execution_secrets(
        self,
        *,
        project_id: int,
        ref: str,
        values: set[str] | frozenset[str],
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> None:
        """把阶段 A 动态提取的 Token/Cookie 加密写入冷盘同级旁路文件。

        旁路文件仅由阶段 B 内部读取，绝不进入 ``.json.zst``、PostgreSQL 或
        ``hydrate_execution_detail`` 的返回体。
        """
        if not ref:
            return
        cleaned = sorted({str(item) for item in values if item})
        if not cleaned:
            return
        path = self._secrets_path(
            ref, project_id, domain_code=domain_code, stage=stage
        )
        await asyncio.to_thread(self._write_secrets_sync, path, cleaned)

    @staticmethod
    def _write_secrets_sync(path: Path, values: list[str]) -> None:
        payload = json.dumps(
            {"schema": TRACE_SCHEMA_NAME, "values": values},
            ensure_ascii=False,
        )
        encrypted = encrypt_value(payload)
        if encrypted is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f".tmp.{uuid.uuid4().hex}")
        try:
            with temp_path.open("wb") as fh:
                fh.write(encrypted.encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            with contextlib.suppress(OSError):
                os.chmod(temp_path, 0o600)
            os.replace(temp_path, path)
        finally:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)

    async def read_execution_secrets(
        self,
        *,
        project_id: int,
        ref: str | None,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> set[str]:
        """阶段 B 解密读取运行期动态密钥。

        * 旁路文件**不存在**：返回空集合（兼容历史调用）；
        * 旁路文件**存在但读取失败 / 解密失败（如密钥轮换未同步）/ JSON 损坏 /
          结构非法**：抛 :class:`RuntimeSecretsReadError`，绝不静默退化为空集合。
        """
        if not ref:
            return set()
        try:
            path = self._secrets_path(
                ref, project_id, domain_code=domain_code, stage=stage
            )
            return await asyncio.to_thread(self._read_secrets_sync, path)
        except FileNotFoundError:
            return set()
        except RuntimeSecretsReadError as exc:
            logger.warning(
                "运行期密钥旁路文件不可读 execution_ref=%s reason=%s: %s",
                ref,
                exc.reason,
                exc,
            )
            raise
        except Exception as exc:
            logger.warning(
                "运行期密钥旁路文件读取失败 execution_ref=%s", ref, exc_info=True
            )
            raise RuntimeSecretsReadError(
                f"运行期密钥旁路文件读取失败: {type(exc).__name__}: {exc}",
                reason="unreadable",
            ) from exc

    @staticmethod
    def _read_secrets_sync(path: Path) -> set[str]:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise
        except Exception as exc:
            raise RuntimeSecretsReadError(
                f"运行期密钥旁路文件不可读: {type(exc).__name__}: {exc}",
                reason="read_failed",
            ) from exc
        if not raw.strip():
            raise RuntimeSecretsReadError(
                "运行期密钥旁路文件为空或损坏", reason="empty_file"
            )
        try:
            plain = decrypt_value(raw)
        except DecryptionError as exc:
            raise RuntimeSecretsReadError(
                f"运行期密钥旁路文件解密失败: {exc}", reason="decrypt_failed"
            ) from exc
        except Exception as exc:
            raise RuntimeSecretsReadError(
                f"运行期密钥旁路文件解密失败: {type(exc).__name__}: {exc}",
                reason="decrypt_failed",
            ) from exc
        if not plain:
            raise RuntimeSecretsReadError(
                "运行期密钥旁路文件解密结果为空", reason="decrypt_failed"
            )
        try:
            data = json.loads(plain)
        except Exception as exc:
            raise RuntimeSecretsReadError(
                f"运行期密钥旁路文件 JSON 损坏: {type(exc).__name__}: {exc}",
                reason="invalid_json",
            ) from exc
        values = data.get("values") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not isinstance(values, list):
            raise RuntimeSecretsReadError(
                "运行期密钥旁路文件结构非法（缺少 values 数组）",
                reason="invalid_format",
            )
        return {str(item) for item in values if item}

    async def execution_secrets_exist(
        self,
        *,
        project_id: int,
        ref: str | None,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> bool:
        """R2-A30：判断运行期动态密钥旁路文件是否仍存在（供重拉守卫保护）。

        保守语义：存在性检查本身失败时按「仍存在」处理，避免损坏/不可读的
        旁路文件绕过重拉守卫（A3-04）。
        """
        if not ref:
            return False
        try:
            path = self._secrets_path(
                ref, project_id, domain_code=domain_code, stage=stage
            )
            try:
                await asyncio.to_thread(path.stat)
                return True
            except FileNotFoundError:
                return False
        except Exception:
            logger.warning(
                "运行期密钥旁路文件存在性检查失败 execution_ref=%s", ref, exc_info=True
            )
            return True

    async def delete_execution_secrets(
        self,
        *,
        project_id: int,
        ref: str | None,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> None:
        """阶段 B 收敛（ENRICHED/FAILED）或维护清理时删除旁路文件。"""
        if not ref:
            return
        try:
            path = self._secrets_path(
                ref, project_id, domain_code=domain_code, stage=stage
            )
            await asyncio.to_thread(path.unlink, missing_ok=True)
        except Exception:
            logger.warning(
                "运行期密钥旁路文件删除失败 execution_ref=%s", ref, exc_info=True
            )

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
    def _iter_trace_files(roots: list[Path], *, include_journals: bool = False):
        for project_root in roots:
            if not project_root.exists():
                continue
            for path in project_root.rglob("*"):
                if not path.is_file():
                    continue
                is_journal = path.name.endswith(JOURNAL_SUFFIX)
                if is_journal and not include_journals:
                    continue
                if (
                    path.name.endswith(TRACE_SUFFIX)
                    or path.name.startswith(".tmp.")
                    or path.name.endswith(SECRETS_SUFFIX)
                ):
                    yield path

    @classmethod
    def _count_expired_sync(cls, roots: list[Path], cutoff: datetime) -> int:
        cutoff_ts = cutoff.timestamp()
        total = 0
        # R3 m-08：journal 与主文件是同一份轨迹，统计时排除避免重复计数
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
                name = path.name
                is_journal = name.endswith(JOURNAL_SUFFIX)
                is_trace = name.endswith(TRACE_SUFFIX) and not is_journal
                is_secrets = name.endswith(SECRETS_SUFFIX)
                is_tmp = name.startswith(".tmp.")
                if not (is_journal or is_trace or is_tmp or is_secrets):
                    continue
                try:
                    expired = path.stat().st_mtime < cutoff_ts
                except OSError:
                    continue
                if is_journal:
                    # 主文件已不存在：journal 无法单独读取（必为历史遗留孤儿），直接清理
                    main_name = name[: -len(JOURNAL_SUFFIX)] + TRACE_SUFFIX
                    if not (path.parent / main_name).exists() and path.exists():
                        try:
                            path.unlink(missing_ok=True)
                            removed += 1
                        except OSError:
                            logger.warning("删除孤儿 Trace journal 失败: %s", path, exc_info=True)
                    continue
                if not expired:
                    continue
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except FileNotFoundError:
                    continue
                except OSError:
                    logger.warning(
                        "删除过期 Trace 文件失败: %s", path, exc_info=True
                    )
                    continue
                if is_trace:
                    # R3 m-08：主文件过期删除时同步删除 journal，无论其 mtime 是否更晚
                    with contextlib.suppress(OSError):
                        cls._journal_path(path).unlink(missing_ok=True)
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

    def _resolve_historical_prefix(
        self,
        ref: str,
        project_id: int,
    ) -> Path:
        """C-02：项目换域/晋升后按历史 ``{domain}/{stage}/p_{id}`` 前缀安全解析。

        仅允许严格位于 trace_root 下且项目目录段等于 ``p_{project_id}`` 的相对引用，
        绝不放行绝对路径、``..`` 或跨项目路径。
        """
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
        rel_parts = relative.parts
        is_legacy = len(rel_parts) >= 2 and rel_parts[0] == expected_project
        # C-02：历史团队前缀必须与当前写入路径同口径校验域名与阶段，
        # 仅接受 {合法域编码}/{dev|qa}/p_{project_id}/...，防止任意目录伪装历史分片。
        is_historical_team = (
            len(rel_parts) >= 4
            and bool(_DOMAIN_CODE_RE.fullmatch(rel_parts[0]))
            and rel_parts[1] in _ALLOWED_STAGES
            and rel_parts[2] == expected_project
        )
        if not (is_legacy or is_historical_team):
            raise TraceStorageError("Trace 路径项目/团队前缀不匹配")
        return candidate

    async def delete_execution_trace(
        self,
        *,
        project_id: int,
        ref: str,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> bool:
        """删除单份执行轨迹（幂等）。"""
        try:
            path = self._resolve(
                ref, project_id, domain_code=domain_code, stage=stage
            )
        except TraceStorageError as exc:
            # C-02：当前团队前缀不匹配时回退按历史团队分片前缀解析，
            # 项目目录段必须仍为 p_{project_id}，避免历史 Trace 永久孤儿。
            try:
                path = self._resolve_historical_prefix(ref, project_id)
            except TraceStorageError:
                raise exc from None
        return await asyncio.to_thread(self._unlink_sync, path)

    async def reset_execution_trace(
        self,
        *,
        project_id: int,
        execution_id: int,
        task_id: int | None = None,
        trace_ref: str | None = None,
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> int:
        """重置一次执行的冷盘轨迹（ARCH-005 Fix-1 故障接管清场）。

        显式删除主轨迹 ``exec_{id}.json.zst`` 与追加日志
        ``exec_{id}.journal.json.zst``；``trace_ref`` 缺失时按项目（含团队与历史
        目录）递归定位同名执行文件，避免旧月分片残留。返回删除的文件数。
        """
        return await asyncio.to_thread(
            self._reset_sync,
            int(project_id),
            int(execution_id),
            trace_ref,
            domain_code,
            stage,
            task_id,
        )

    def _reset_sync(
        self,
        project_id: int,
        execution_id: int,
        trace_ref: str | None,
        domain_code: str | None,
        stage: str | None,
        task_id: int | None,
    ) -> int:
        targets: list[Path] = []
        if trace_ref:
            try:
                main_path = self._resolve(
                    trace_ref, project_id, domain_code=domain_code, stage=stage
                )
                targets.append(main_path)
                targets.append(self._journal_path(main_path))
                secrets = self._secrets_path_for_trace(main_path)
                if secrets is not None:
                    targets.append(secrets)
            except TraceStorageError:
                logger.warning(
                    "接管清场时 Trace 引用非法，改为按项目扫描 execution=%s ref=%s",
                    execution_id,
                    trace_ref,
                )
        if not targets:
            names = (
                f"exec_{int(execution_id)}{TRACE_SUFFIX}",
                f"exec_{int(execution_id)}{JOURNAL_SUFFIX}",
                f"exec_{int(execution_id)}{SECRETS_SUFFIX}",
            )
            for root in self._project_roots(
                project_id, domain_code=domain_code, stage=stage
            ):
                if not root.exists():
                    continue
                for name in names:
                    with contextlib.suppress(OSError):
                        targets.extend(root.rglob(name))
        removed = 0
        # R2-A29：逐文件精确统计实际删除数（含仅存在 journal / secrets / 三类共存场景）
        for path in sorted({path for path in targets}, key=str):
            if not path.exists():
                continue
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning("接管清场删除 Trace 文件失败 path=%s: %s", path, exc)
        if removed:
            logger.info(
                "接管清场已重置冷盘 Trace execution=%s task=%s files=%d",
                execution_id,
                task_id,
                removed,
            )
        return removed

    async def reset_execution_traces_batch(
        self,
        *,
        project_id: int,
        execution_ids: list[int],
        domain_code: str | None = None,
        stage: str | None = None,
    ) -> int:
        """按项目目录单次遍历批量清理无 ``trace_blob_ref`` 的冷盘文件（O(M) 替代 O(3*N*M)）。"""
        if not execution_ids:
            return 0
        return await asyncio.to_thread(
            self._reset_batch_sync,
            project_id,
            execution_ids,
            domain_code,
            stage,
        )

    def _reset_batch_sync(
        self,
        project_id: int,
        execution_ids: list[int],
        domain_code: str | None,
        stage: str | None,
    ) -> int:
        wanted: set[str] = set()
        for eid in execution_ids:
            uid = int(eid)
            wanted.add(f"exec_{uid}{TRACE_SUFFIX}")
            wanted.add(f"exec_{uid}{JOURNAL_SUFFIX}")
            wanted.add(f"exec_{uid}{SECRETS_SUFFIX}")
        if not wanted:
            return 0
        removed = 0
        for root in self._project_roots(
            project_id, domain_code=domain_code, stage=stage
        ):
            if not root.exists():
                continue
            for dirpath, _dirnames, filenames in os.walk(root):
                for name in filenames:
                    if name not in wanted:
                        continue
                    path = Path(dirpath) / name
                    try:
                        path.unlink()
                        removed += 1
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        logger.warning("批量清场删除 Trace 文件失败 path=%s: %s", path, exc)
        return removed

    @staticmethod
    def _secrets_path_for_trace(path: Path) -> Path | None:
        """由主轨迹路径推导同级 ``.secrets.enc`` 旁路文件路径。"""
        if not path.name.endswith(TRACE_SUFFIX):
            return None
        return path.with_name(f"{path.name[: -len(TRACE_SUFFIX)]}{SECRETS_SUFFIX}")

    @staticmethod
    def _unlink_sync(path: Path) -> bool:
        # 主文件与追加式 journal 一并删除（幂等）；P3：运行期密钥旁路文件同生共死。
        if path.name.endswith(TRACE_SUFFIX):
            TraceFileStore._journal_path(path).unlink(missing_ok=True)
            secrets = TraceFileStore._secrets_path_for_trace(path)
            if secrets is not None:
                secrets.unlink(missing_ok=True)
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
