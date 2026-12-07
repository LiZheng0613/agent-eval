"""Worker 容器容量自动推导（ARCH-008 §4.6）。

设计原则：

* ``WORKER_MAX_CONCURRENCY`` 永远是绝对硬上限，任何模式都不可突破；
* ``auto`` 模式读取 cgroup v2/v1 内存上限与 ``nofile``，摄像头规格推导；
* 读不到有效 cgroup 限制时使用 ``WORKER_FALLBACK_CONCURRENCY`` 安全回退，
  绝不按硬上限裸跑；
* ``fixed`` 模式用于应急回滚：直接使用硬上限。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agent_eval.core.config import settings
from agent_eval.core.logging import get_logger

logger = get_logger(__name__)

#: cgroup 内存上限到达该值时视为“无限制”（cgroup v1 常见 2^63、v2 为 max）。
_UNLIMITED_BYTES = 1 << 60
#: nofile 读取失败/无限时的保守大值，让内存容量成为主约束而不是 FD 下限。
_DEFAULT_NOFILE = 1 << 20


@dataclass(frozen=True, slots=True)
class WorkerCapacityResult:
    effective_capacity: int
    max_concurrency: int
    capacity_source: str
    memory_limit_mb: int
    fd_limit: int
    per_case_memory_mb: int
    mode: str
    db_pool_size: int
    db_max_overflow: int
    recommended_pool: int

    def as_log_fields(self) -> dict[str, int | str]:
        return {
            "effective_capacity": self.effective_capacity,
            "capacity_source": self.capacity_source,
            "memory_limit_mb": self.memory_limit_mb,
            "fd_limit": self.fd_limit,
            "per_case_memory_mb": self.per_case_memory_mb,
            "max_concurrency": self.max_concurrency,
            "db_pool_size": self.db_pool_size,
            "db_max_overflow": self.db_max_overflow,
            "recommended_pool": self.recommended_pool,
        }


def _read_int(path: str) -> int | None:
    try:
        raw = Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    if not raw or raw.lower() == "max":
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    if value <= 0 or value >= _UNLIMITED_BYTES:
        return None
    return value


def detect_cgroup_memory_limit_mb(
    v2_path: str = "/sys/fs/cgroup/memory.max",
    v1_path: str = "/sys/fs/cgroup/memory/memory.limit_in_bytes",
) -> tuple[int | None, str | None]:
    """读取 cgroup 内存上限（MB），返回 ``(limit_mb, source)``。

    ``source`` 为 ``cgroup_v2`` / ``cgroup_v1`` / ``None``。值为 ``"max"``、
    超大哨兵或文件不存在时视为无有效限制。
    """
    v2 = _read_int(v2_path)
    if v2 is not None:
        return max(1, v2 // (1024 * 1024)), "cgroup_v2"
    v1 = _read_int(v1_path)
    if v1 is not None:
        return max(1, v1 // (1024 * 1024)), "cgroup_v1"
    return None, None


def detect_fd_limit() -> int:
    """读取进程 ``RLIMIT_NOFILE``；Windows / 异常时返回保守大值。"""
    try:
        import resource  # type: ignore[import-not-found]  # 仅 POSIX 可用
    except Exception:
        return _DEFAULT_NOFILE
    try:
        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (OSError, ValueError):
        return _DEFAULT_NOFILE
    if soft is None:
        return _DEFAULT_NOFILE
    if soft < 0 or soft >= (1 << 62):
        return _DEFAULT_NOFILE
    return max(1, int(soft))


def resolve_worker_capacity() -> WorkerCapacityResult:
    """按配置与容器规格推导本 Worker 的实际生效并发。"""
    mode = settings.normalized_worker_capacity_mode
    hard_max = max(1, int(settings.worker_max_concurrency))
    per_case_mb = max(1, int(settings.worker_per_case_memory_mb))
    fd_limit = detect_fd_limit()
    memory_limit_mb = 0
    source = "fallback"
    base = max(1, int(settings.worker_fallback_concurrency))

    if mode == "fixed":
        base = hard_max
        source = "fixed"
    else:
        limit_mb, detected_source = detect_cgroup_memory_limit_mb()
        if limit_mb is None:
            base = max(1, int(settings.worker_fallback_concurrency))
            source = "fallback"
        else:
            memory_limit_mb = int(limit_mb)
            source = str(detected_source or "cgroup_v2")
            usable_mb = max(
                0, memory_limit_mb - int(settings.worker_memory_headroom_mb)
            )
            memory_capacity = usable_mb // per_case_mb
            sockets = max(1, int(settings.worker_sockets_per_case))
            fd_capacity = max(1, (fd_limit - 128) // sockets)
            raw_capacity = min(memory_capacity, fd_capacity)
            base = max(int(settings.worker_min_concurrency), raw_capacity)

    # 绝对硬上限封顶：即使运维把 WORKER_MAX_CONCURRENCY 调得比 MIN 更小，
    # 也不允许被自动推导反向抬高。
    effective = max(1, min(hard_max, base))
    db_pool_size = int(settings.postgres_pool_size)
    db_max_overflow = int(settings.resolved_postgres_max_overflow)
    recommended_pool = min(32, max(8, effective // 10))
    return WorkerCapacityResult(
        effective_capacity=effective,
        max_concurrency=hard_max,
        capacity_source=source,
        memory_limit_mb=memory_limit_mb,
        fd_limit=fd_limit,
        per_case_memory_mb=per_case_mb,
        mode=mode,
        db_pool_size=db_pool_size,
        db_max_overflow=db_max_overflow,
        recommended_pool=recommended_pool,
    )


def capacity_pool_warning(result: WorkerCapacityResult) -> str | None:
    """DB 连接池相对 Worker 容量过小时的启动告警文本。"""
    if result.db_pool_size + result.db_max_overflow >= result.recommended_pool:
        return None
    return (
        "Worker 容量与 DB 连接池不匹配："
        f"effective_capacity={result.effective_capacity} "
        f"recommended_pool={result.recommended_pool} "
        f"actual_pool={result.db_pool_size}+{result.db_max_overflow}；"
        "建议调大 POSTGRES_POOL_SIZE / POSTGRES_MAX_OVERFLOW"
    )


__all__ = [
    "WorkerCapacityResult",
    "capacity_pool_warning",
    "detect_cgroup_memory_limit_mb",
    "detect_fd_limit",
    "resolve_worker_capacity",
]
