"""任务控制面：Redis 状态标志位（RUNNING / ABORTING / ABORTED / FINISHED / FAILED），带进程内降级。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterable
from typing import Any

import redis.asyncio as aioredis

from agent_eval.core.config import settings
from agent_eval.core.logging import get_logger
from agent_eval.core.rate_limiter import QpsLimiter
from agent_eval.core.secret_masker import mask_url_credentials

logger = get_logger(__name__)


def _fixed_window(now: float, window_seconds: int) -> int:
    return int(now // max(1, window_seconds))

# 本地降级字典最大容量，防止长周期运行无界增长造成内存泄漏
_LOCAL_MAX_ENTRIES = 2048

# 只续租自己持有的锁（值等于 token 才 PEXPIRE）
_RENEW_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
end
return 0
"""

# 只释放自己持有的锁（值等于 token 才 DEL），避免误删其他实例的锁
_RELEASE_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

# 条件写：仅当当前值在允许集合内时写入新值。
_TRANSITION_SCRIPT = """
local current = redis.call('get', KEYS[1])
local allowed = ARGV[1]
if allowed ~= '*' then
    local matched = false
    for token in string.gmatch(allowed, '([^,]+)') do
        if (not current and token == 'NULL') or current == token then
            matched = true
            break
        end
    end
    if not matched then
        return 0
    end
end
redis.call('set', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""

# 并发槽位使用 ZSET：member=持有者(worker:execution)，score=过期时间。
# 这样长耗时用例可续期，崩溃遗留成员会在下一次抢占时按 score 剪除，
# 不会因为其他 Worker 续期而永久占用配额。
_ACQUIRE_SLOT_SCRIPT = """
local now = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local member = ARGV[4]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local count = redis.call('ZCARD', KEYS[1])
if count >= limit then
    return 0
end
redis.call('ZADD', KEYS[1], now + ttl, member)
redis.call('PEXPIRE', KEYS[1], ttl)
return 1
"""

_RENEW_SLOT_SCRIPT = """
local now = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local member = ARGV[3]
if not redis.call('ZSCORE', KEYS[1], member) then
    return 0
end
redis.call('ZADD', KEYS[1], now + ttl, member)
redis.call('PEXPIRE', KEYS[1], ttl)
return 1
"""

_RELEASE_SLOT_SCRIPT = """
local member = ARGV[1]
redis.call('ZREM', KEYS[1], member)
if redis.call('ZCARD', KEYS[1]) == 0 then
    redis.call('DEL', KEYS[1])
end
return 0
"""

# 一次性读取并删除（等价 GETDEL；兼容不支持 GETDEL 的 Redis 代理 / 旧版本）
_TAKE_TRANSIENT_SCRIPT = """
local value = redis.call('get', KEYS[1])
redis.call('del', KEYS[1])
return value
"""

# R6-A04：条件删除，仅当控制位仍等于期望值时才删除 control/progress，避免
# get_state 与无条件 clear 之间并发写入的 ABORTING 被误删。
_CLEAR_IF_STATE_SCRIPT = """
local current = redis.call('get', KEYS[1])
if (not current and ARGV[1] == 'NULL') or current == ARGV[1] then
    redis.call('del', KEYS[1], KEYS[2])
    return 1
end
return 0
"""

# ARCH-005 Fix-3：只读预检并发槽位余量（单 Key，O(log N)）。
# 清理已过期成员后返回剩余可用槽位数；不写入任何成员，绝不饿死队列。
_AVAILABLE_SLOTS_SCRIPT = """
local now = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local used = redis.call('ZCARD', KEYS[1])
local avail = limit - used
if avail < 0 then return 0 end
return avail
"""

# 任务级令牌桶（P1-03）：HASH 保存剩余令牌与上次补充时刻，按 rate 匀速补充、burst 封顶。
_QPS_TOKEN_SCRIPT = """
local now = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local burst = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local data = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil or ts == nil then
    tokens = burst
    ts = now
end
local delta = math.max(0, now - ts) / 1000.0
tokens = math.min(burst, tokens + delta * rate)
local allowed = 0
if tokens >= 1 then
    tokens = tokens - 1
    allowed = 1
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
redis.call('PEXPIRE', KEYS[1], ttl)
return allowed
"""


class ControlStoreError(RuntimeError):
    """Redis 瞬时通信异常（用于区分「锁已易主」与「网络抖动」）。"""


# P2-14：登录限流。固定窗口计数（INCR + EXPIRE 原子化），IP 维度限频 + IP+username 失败计数。
_LOGIN_WINDOW_SCRIPT = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return current
"""


class ControlStore:
    """Redis 优先；未配置或启动时连不上自动降级为进程内字典，保证单机可运行。

    一旦成功连接 Redis，分布式运行锁操作在 Redis 瞬断时**fail-closed**，不再
    静默降级为进程内锁，杜绝多实例部署下的脑裂双主。

    R2 FINAL-11：启动期 Redis 不可达时不再永久进程内降级——后台以指数退避
    （2s → 4s → ... 上限 30s）自动重连，恢复后自动切回 Redis 客户端。
    """

    #: 重连初始间隔（秒）
    RECONNECT_INITIAL_SECONDS = 2.0
    #: 重连最大间隔（秒）
    RECONNECT_MAX_SECONDS = 30.0

    def __init__(self) -> None:
        self._redis: aioredis.Redis | None = None
        self._redis_url: str = settings.redis_url
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_attempts = 0
        self._local: OrderedDict[str, str] = OrderedDict()
        self._local_hash: OrderedDict[str, dict[str, str]] = OrderedDict()
        # R6-A04：内存降级控制位的条件清理同步锁（判断与删除原子化）。
        self._local_control_lock = threading.Lock()
        # 进程内运行锁：name -> (token, 过期时刻 monotonic 秒)
        self._local_locks: dict[str, tuple[str, float]] = {}
        # 进程内已吊销 JWT jti -> 过期时刻 monotonic 秒
        self._revoked_jtis: OrderedDict[str, float] = OrderedDict()
        # 进程内并发槽位：slot_key -> {holder: 过期 monotonic 秒}
        self._local_slots: dict[str, dict[str, float]] = {}
        # 进程内任务级 QPS 令牌桶（Redis 不可用时的降级）：task_id -> QpsLimiter
        self._local_qps: dict[int, Any] = {}
        # 进程内 WS 一次性票据（Redis 不可用时的降级）：ticket -> (jwt, 过期时刻)
        self._local_ws_tickets: OrderedDict[str, tuple[str, float]] = OrderedDict()
        # 进程内登录限流计数（Redis 不可用时的降级）
        self._local_login_counters: OrderedDict[str, tuple[int, float]] = OrderedDict()
        self._local_login_failures: OrderedDict[str, int] = OrderedDict()
        # 进程内唤醒信号计数（Redis 不可用时的兜底）
        self._local_wakes: dict[str, int] = {}
        # 进程内通用短时键值（Redis 不可用时的降级）：key -> (value, 过期 monotonic 秒)
        self._local_transient: OrderedDict[str, tuple[str, float]] = OrderedDict()
        # ARCH-008：进程内轻量指标 Hash（Redis 不可用时的降级）：key -> {field: value}
        self._local_metrics: dict[str, dict[str, float]] = {}
        self._connected = False
        self._checked = False

    @property
    def using_redis(self) -> bool:
        return self._connected and self._redis is not None

    @property
    def redis_mode(self) -> str:
        """观测字段：``redis`` 表示当前走 Redis，``fallback`` 表示进程内降级。"""
        return "redis" if self.using_redis else "fallback"

    def _new_client(self) -> aioredis.Redis:
        return aioredis.from_url(
            self._redis_url,
            decode_responses=True,
            socket_connect_timeout=3.0,
            socket_timeout=5.0,
        )

    def _cancel_reconnect(self) -> None:
        task = self._reconnect_task
        self._reconnect_task = None
        if task is not None and not task.done():
            task.cancel()

    def _schedule_reconnect(self) -> None:
        """启动后台重连任务（幂等）；没有运行中的事件循环时静默跳过。"""
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reconnect_task = loop.create_task(self._reconnect_loop())

    def _next_backoff(self, current: float) -> float:
        """下一次重连间隔：指数退避，上限 :attr:`RECONNECT_MAX_SECONDS`。"""
        return min(current * 2, self.RECONNECT_MAX_SECONDS)

    async def _reconnect_loop(self) -> None:
        """指数退避重连，直到成功或被 :meth:`close` 取消。"""
        delay = self.RECONNECT_INITIAL_SECONDS
        while self._redis is None:
            await asyncio.sleep(delay)
            delay = self._next_backoff(delay)
            client = self._new_client()
            try:
                await client.ping()
            except Exception as exc:
                self._reconnect_attempts += 1
                with contextlib.suppress(Exception):
                    await client.aclose()
                logger.info(
                    "Redis 重连失败（第 %d 次，%.0fs 后重试）: %s",
                    self._reconnect_attempts,
                    delay,
                    exc,
                )
                continue
            self._redis = client
            self._connected = True
            logger.info(
                "Redis 控制面重连成功（此前降级 %d 次）: %s",
                self._reconnect_attempts,
                mask_url_credentials(self._redis_url),
            )
            self._reconnect_attempts = 0
            self._reconnect_task = None
            return

    async def ping(self) -> bool:
        """探测 Redis 实时可用性（供健康检查使用，避免使用陈旧标志）。"""
        if self._redis is None:
            return False
        try:
            await self._redis.ping()
            self._connected = True
            return True
        except Exception:
            self._connected = False
            return False

    async def connect(self) -> None:
        if self._redis is not None and self._connected:
            return
        self._checked = True
        self._redis_url = settings.redis_url
        client: aioredis.Redis | None = None
        try:
            client = self._new_client()
            await client.ping()
            self._redis = client
            self._connected = True
            self._reconnect_attempts = 0
            self._cancel_reconnect()
            logger.info("Redis 控制面已连接: %s", mask_url_credentials(self._redis_url))
        except Exception as exc:
            logger.warning("Redis 不可用，降级为进程内控制面并启动后台重连: %s", exc)
            if client is not None:
                with contextlib.suppress(Exception):
                    await client.aclose()
            self._redis = None
            self._connected = False
            self._schedule_reconnect()

    async def close(self) -> None:
        self._cancel_reconnect()
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None
            self._connected = False
            self._checked = False

    def _key(self, task_id: int, suffix: str) -> str:
        return f"{settings.redis_key_prefix}task:{task_id}:{suffix}"

    @staticmethod
    def _bounded_set(store: OrderedDict[str, Any], key: str, value: Any) -> None:
        store[key] = value
        store.move_to_end(key)
        while len(store) > _LOCAL_MAX_ENTRIES:
            store.popitem(last=False)

    async def set_state(self, task_id: int, state: str) -> None:
        key = self._key(task_id, "control")
        if self._redis is not None:
            try:
                await self._redis.set(key, state, ex=7 * 24 * 3600)
                self._connected = True
                self._bounded_set(self._local, key, state)
                return
            except Exception as exc:
                self._connected = False
                logger.warning("写入 Redis 控制位失败: %s", exc)
        self._bounded_set(self._local, key, state)

    async def get_state(self, task_id: int) -> str | None:
        key = self._key(task_id, "control")
        if self._redis is not None:
            try:
                value = await self._redis.get(key)
                self._connected = True
                if value is not None:
                    self._bounded_set(self._local, key, value)
                return value
            except Exception as exc:
                self._connected = False
                logger.warning("读取 Redis 控制位失败: %s", exc)
                # Redis 模式下瞬断时回退本地仅作为应急兜底
                return self._local.get(key)
        return self._local.get(key)

    async def get_states(self, task_ids: Iterable[int]) -> dict[int, str | None]:
        """批量读取任务控制位（ARCH-008 P3-7）。

        Redis 模式使用单次 ``MGET``，进程内降级直接读本地字典；返回
        ``task_id -> state``，缺失键为 ``None``。控制面轮询据此避免按
        task_id 串行往返 Valkey。
        """
        ids = list(dict.fromkeys(int(task_id) for task_id in task_ids))
        if not ids:
            return {}
        keys = [self._key(task_id, "control") for task_id in ids]
        if self._redis is not None:
            try:
                values = await self._redis.mget(keys)
                self._connected = True
                result: dict[int, str | None] = {}
                for task_id, key, value in zip(ids, keys, values, strict=False):
                    if value is not None:
                        self._bounded_set(self._local, key, value)
                    else:
                        # R2-P3-1：Redis 可达但键缺失时与 get_state 对齐返回
                        # None，并清除本地陈旧值（如已过期的 ABORTING），
                        # 避免批量轮询触发误取消。
                        self._local.pop(key, None)
                        value = None
                    result[task_id] = value
                return result
            except Exception as exc:
                self._connected = False
                logger.warning("批量读取 Redis 控制位失败: %s", exc)
        return {
            task_id: self._local.get(key)
            for task_id, key in zip(ids, keys, strict=False)
        }

    async def transition(
        self,
        task_id: int,
        new: str,
        *,
        expected: set[str | None] | None = None,
        ttl_seconds: float = 7 * 24 * 3600,
    ) -> bool:
        """仅当当前控制位在 ``expected`` 内时写入 ``new``。

        ``expected=None`` 表示不限制旧值。空状态用 ``None`` 表示，内部映射为
        Redis 的 ``NULL`` 标记。返回是否真正写入。
        """
        key = self._key(task_id, "control")
        allowed = (
            "*"
            if expected is None
            else ",".join("NULL" if item is None else str(item) for item in expected)
        )
        if self._redis is not None:
            try:
                changed = await self._redis.eval(
                    _TRANSITION_SCRIPT,
                    1,
                    key,
                    allowed,
                    new,
                    max(1, int(ttl_seconds)),
                )
                self._connected = True
                if changed:
                    self._bounded_set(self._local, key, new)
                return bool(changed)
            except Exception as exc:
                self._connected = False
                logger.warning("条件写 Redis 控制位失败（fail-closed）: %s", exc)
                # 已接入 Redis 却发生瞬断时 fail-closed，避免基于陈旧 _local 误判状态跃迁
                return False
        current = self._local.get(key)
        if expected is not None and current not in expected:
            return False
        self._bounded_set(self._local, key, new)
        return True

    async def set_progress(self, task_id: int, payload: dict[str, Any]) -> None:
        key = self._key(task_id, "progress")
        data = {
            k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
            for k, v in payload.items()
        }
        if self._redis is not None:
            try:
                await self._redis.hset(key, mapping=data)
                await self._redis.expire(key, 7 * 24 * 3600)
                self._connected = True
                return
            except Exception as exc:
                self._connected = False
                logger.warning("写入 Redis 进度失败: %s", exc)
        self._bounded_set(self._local_hash, key, data)

    async def get_progress(self, task_id: int) -> dict[str, str]:
        key = self._key(task_id, "progress")
        if self._redis is not None:
            try:
                data = await self._redis.hgetall(key)
                self._connected = True
                if data:
                    return data
                return {}
            except Exception as exc:
                self._connected = False
                logger.warning("读取 Redis 进度失败: %s", exc)
        return self._local_hash.get(key, {})

    async def clear(self, task_id: int) -> None:
        key = self._key(task_id, "control")
        self._local.pop(key, None)
        self._local_hash.pop(self._key(task_id, "progress"), None)
        if self._redis is not None:
            with contextlib.suppress(Exception):
                await self._redis.delete(key, self._key(task_id, "progress"))

    async def clear_if_state(self, task_id: int, expected: str | None = "RUNNING") -> bool:
        """R6-A04：仅当控制位仍等于 ``expected`` 时原子清理控制位与进度。

        Redis 侧使用 Lua ``GET == expected`` 才 ``DEL``，彻底消除 ``get_state`` 与
        无条件 ``clear`` 之间的并发写入窗口（如并发 abort 写入 ``ABORTING``）；
        内存降级在同锁内完成判断与删除。返回是否真正清理。
        """
        key = self._key(task_id, "control")
        progress_key = self._key(task_id, "progress")
        if self._redis is not None:
            expected_token = "NULL" if expected is None else str(expected)
            try:
                cleared = await self._redis.eval(
                    _CLEAR_IF_STATE_SCRIPT, 2, key, progress_key, expected_token
                )
                self._connected = True
                if cleared:
                    with self._local_control_lock:
                        self._local.pop(key, None)
                        self._local_hash.pop(progress_key, None)
                return bool(cleared)
            except Exception as exc:
                self._connected = False
                logger.warning("条件清理 Redis 控制位失败（fail-closed）: %s", exc)
                return False
        with self._local_control_lock:
            current = self._local.get(key)
            if current != expected:
                return False
            self._local.pop(key, None)
            self._local_hash.pop(progress_key, None)
            return True

    # ------------------------------------------------------------------ #
    # 分布式运行锁：多实例部署下同一任务只允许一个实例执行。
    # Redis 未启用时使用进程内锁（带 TTL 语义），单进程行为不变；
    # Redis 已启用但运行期瞬断时 fail-closed，避免跨实例脑裂。
    # ------------------------------------------------------------------ #
    def lock_key(self, task_id: int) -> str:
        """任务运行锁的键名。"""
        return f"{settings.redis_key_prefix}lock:task:{task_id}:run"

    async def is_locked(self, name: str) -> bool:
        """判断运行锁当前是否被任意实例持有（供跨实例终止判定使用）。"""
        if self._redis is not None:
            try:
                exists = await self._redis.exists(name)
                self._connected = True
                return bool(exists)
            except Exception as exc:
                self._connected = False
                logger.warning("查询 Redis 运行锁状态失败: %s", exc)
                # 保守判定为已持锁，避免跨实例错误覆盖在途任务
                return True
        current = time.monotonic()
        held = self._local_locks.get(name)
        return held is not None and held[1] > current

    async def acquire_lock(self, name: str, token: str, ttl_seconds: float) -> bool:
        """获取运行锁；已被其他持有者占用或 Redis 异常时返回 False。"""
        if self._redis is not None:
            try:
                acquired = bool(
                    await self._redis.set(
                        name, token, nx=True, px=max(1, int(ttl_seconds * 1000))
                    )
                )
                self._connected = True
                return acquired
            except Exception as exc:
                self._connected = False
                logger.warning("获取 Redis 运行锁失败（fail-closed）: %s", exc)
                return False
        return self._acquire_local_lock(name, token, ttl_seconds)

    async def renew_lock(self, name: str, token: str, ttl_seconds: float) -> bool:
        """续租运行锁；持有者不匹配（已易主/已过期）时返回 False。"""
        if self._redis is not None:
            try:
                renewed = await self._redis.eval(
                    _RENEW_LOCK_SCRIPT, 1, name, token, max(1, int(ttl_seconds * 1000))
                )
                self._connected = True
                return bool(renewed)
            except Exception as exc:
                self._connected = False
                logger.warning("续租 Redis 运行锁发生瞬时异常: %s", exc)
                raise ControlStoreError(f"Redis renew_lock failed: {exc}") from exc
        return self._renew_local_lock(name, token, ttl_seconds)

    async def release_lock(self, name: str, token: str) -> None:
        """释放运行锁；只删除自己持有的锁，避免误删其他实例的锁。"""
        if self._redis is not None:
            try:
                await self._redis.eval(_RELEASE_LOCK_SCRIPT, 1, name, token)
                self._connected = True
                return
            except Exception as exc:
                self._connected = False
                logger.warning("释放 Redis 运行锁失败（将等待 TTL 过期）: %s", exc)
                return
        self._release_local_lock(name, token)

    @staticmethod
    def _local_ttl(ttl_seconds: float) -> float:
        return max(0.0, ttl_seconds)

    def _acquire_local_lock(self, name: str, token: str, ttl_seconds: float) -> bool:
        current = time.monotonic()
        # 顺带清理已过期的本地锁
        self._local_locks = {
            key: value for key, value in self._local_locks.items() if value[1] > current
        }
        if name in self._local_locks:
            return False
        self._local_locks[name] = (token, current + self._local_ttl(ttl_seconds))
        return True

    def _renew_local_lock(self, name: str, token: str, ttl_seconds: float) -> bool:
        held = self._local_locks.get(name)
        current = time.monotonic()
        if held is None or held[1] <= current or held[0] != token:
            return False
        self._local_locks[name] = (token, current + self._local_ttl(ttl_seconds))
        return True

    def _release_local_lock(self, name: str, token: str) -> None:
        held = self._local_locks.get(name)
        if held is not None and held[0] == token:
            self._local_locks.pop(name, None)

    # ------------------------------------------------------------------ #
    # Worker 注册表 / 唤醒信号 / 并发槽位（Phase 3）
    # ------------------------------------------------------------------ #
    def worker_key(self, worker_id: str) -> str:
        return f"{settings.redis_key_prefix}workers:{worker_id}"

    def _wake_key(self, stage: str) -> str:
        return f"{settings.redis_key_prefix}wake:{(stage or 'ALL').upper()}"

    def _slot_key(self, scope: str, key: int | str) -> str:
        return f"{settings.redis_key_prefix}slot:{scope}:{key}"

    async def register_worker(
        self, worker_id: str, fields: dict[str, Any], ttl_seconds: float
    ) -> None:
        """写入/刷新 Worker 心跳 Hash（TTL 到期自动消失）。"""
        key = self.worker_key(worker_id)
        data = {
            k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
            for k, v in fields.items()
        }
        ttl = max(1, int(ttl_seconds))
        if self._redis is not None:
            try:
                await self._redis.hset(key, mapping=data)
                await self._redis.expire(key, ttl)
                self._connected = True
                return
            except Exception as exc:
                self._connected = False
                logger.warning("写入 Redis Worker 注册表失败: %s", exc)
        existing = dict(self._local_hash.get(key, {}))
        existing.update(data)
        self._bounded_set(self._local_hash, key, existing)

    async def set_worker_status(
        self, worker_id: str, status: str, ttl_seconds: float
    ) -> None:
        await self.register_worker(
            worker_id, {"status": status, "status_changed_at": time.time()}, ttl_seconds
        )

    async def get_worker(self, worker_id: str) -> dict[str, str]:
        key = self.worker_key(worker_id)
        if self._redis is not None:
            try:
                data = await self._redis.hgetall(key)
                self._connected = True
                return data
            except Exception as exc:
                self._connected = False
                logger.warning("读取 Redis Worker 注册表失败: %s", exc)
        return dict(self._local_hash.get(key, {}))

    async def list_workers(self) -> list[dict[str, str]]:
        """列出在线 Worker（注册表 Hash 自带 TTL，过期即视为离线）。"""
        if self._redis is not None:
            try:
                pattern = f"{settings.redis_key_prefix}workers:*"
                workers: list[dict[str, str]] = []
                async for key in self._redis.scan_iter(match=pattern, count=100):
                    data = await self._redis.hgetall(key)
                    if data:
                        data.setdefault("worker_id", key.rsplit(":", 1)[-1])
                        workers.append(data)
                self._connected = True
                return workers
            except Exception as exc:
                self._connected = False
                logger.warning("扫描 Redis Worker 注册表失败: %s", exc)
        prefix = f"{settings.redis_key_prefix}workers:"
        return [
            {**data, "worker_id": key[len(prefix) :]}
            for key, data in self._local_hash.items()
            if key.startswith(prefix)
        ]

    async def unregister_worker(self, worker_id: str) -> None:
        key = self.worker_key(worker_id)
        self._local_hash.pop(key, None)
        if self._redis is not None:
            with contextlib.suppress(Exception):
                await self._redis.delete(key)

    async def wake_stage(self, stage: str, count: int = 1) -> None:
        """发布队列唤醒信号；count 控制唤醒条数，便于多 Worker 并发苏醒。"""
        key = self._wake_key(stage)
        signals = min(max(1, int(count)), 16)
        if self._redis is not None:
            try:
                for _ in range(signals):
                    await self._redis.lpush(key, "1")
                await self._redis.ltrim(key, 0, 999)
                await self._redis.expire(key, 300)
                self._connected = True
                return
            except Exception as exc:
                self._connected = False
                logger.warning("发布 Redis 队列唤醒失败: %s", exc)
        self._local_wakes[key] = self._local_wakes.get(key, 0) + signals

    async def acquire_qps_token(self, task_id: int, qps_limit: float) -> bool:
        """任务级令牌桶：拿到令牌返回 True，否则 False（调用方稍后重试）。

        Redis 模式用 Lua 原子补充 / 扣减；burst=1 保证任务整体 QPS 不超过配置值。
        Redis 不可用时降级为进程内 ``QpsLimiter``（按 task_id 隔离）。
        """
        if qps_limit is None or float(qps_limit) <= 0:
            return True
        rate = max(float(qps_limit), 0.001)
        key = self._key(int(task_id), "qps")
        if self._redis is not None:
            try:
                allowed = await self._redis.eval(
                    _QPS_TOKEN_SCRIPT, 1, key, int(time.time() * 1000), rate, 1, 60_000
                )
                self._connected = True
                return bool(allowed)
            except Exception as exc:
                self._connected = False
                logger.warning("Redis QPS 令牌桶不可用，降级进程内限流: %s", exc)
        limiter = self._local_qps.get(int(task_id))
        if limiter is None or limiter.interval != 1.0 / rate:
            limiter = QpsLimiter(rate)
            self._local_qps[int(task_id)] = limiter
        await limiter.acquire()
        return True

    # ------------------------------------------------------------------ #
    # 登录防爆破（P2-14）：IP 维度限频 + IP+username 维度失败计数
    # ------------------------------------------------------------------ #
    def _login_window_key(self, scope: str, identity: str, window_seconds: int) -> str:
        window = _fixed_window(time.time(), window_seconds)
        safe = re.sub(r"[^A-Za-z0-9_.:@\-\[\]]", "_", identity)[:128]
        return f"{settings.redis_key_prefix}auth:login:{scope}:{safe}:{window}"

    async def _incr_window(self, key: str, ttl_seconds: int) -> int:
        if self._redis is not None:
            try:
                value = await self._redis.eval(_LOGIN_WINDOW_SCRIPT, 1, key, int(ttl_seconds))
                self._connected = True
                return int(value)
            except Exception as exc:
                self._connected = False
                logger.warning("登录限流计数失败（放行本次请求）: %s", exc)
                return 0
        entry = self._local_login_counters.get(key)
        current = time.monotonic()
        if entry is None or entry[1] <= current:
            self._local_login_counters[key] = (1, current + ttl_seconds)
            return 1
        entry = (entry[0] + 1, entry[1])
        self._local_login_counters[key] = entry
        return entry[0]

    async def _read_window(self, key: str) -> int:
        """读取固定窗口计数（不自增）。Redis 不可用时回退进程内计数。"""
        if self._redis is not None:
            try:
                value = int(await self._redis.get(key) or 0)
                self._connected = True
                return value
            except Exception as exc:
                self._connected = False
                logger.warning("读取登录限流计数失败（放行本次请求）: %s", exc)
        entry = self._local_login_counters.get(key)
        if entry is None:
            return 0
        count, expires = entry
        if expires <= time.monotonic():
            self._local_login_counters.pop(key, None)
            return 0
        return int(count)

    async def login_attempt_allowed(self, ip: str | None, username: str | None) -> tuple[bool, str | None]:
        """前置检查：返回 (是否放行, 命中的维度)。

        M-03：这里只读计数、绝不自增。只有密码/认证失败分支调用
        :meth:`record_login_failure` 才累加失败计数，成功登录不占用限频额度。
        """
        if not ip:
            return True, None
        ip_limit = int(settings.login_ip_rate_limit)
        ip_window = max(1, int(settings.login_ip_window_seconds))
        if ip_limit > 0:
            count = await self._read_window(
                self._login_window_key("ip", ip, ip_window)
            )
            if count >= ip_limit:
                return False, "ip"
        user_limit = int(settings.login_ip_user_failures)
        user_window = max(1, int(settings.login_ip_user_window_seconds))
        if user_limit > 0 and username:
            key = self._login_window_key("ipu", f"{ip}|{username}", user_window)
            failures = await self._read_window(key)
            if failures >= user_limit:
                return False, "ip_user"
        return True, None

    # ------------------------------------------------------------------ #
    # 轻量集群指标 Hash（ARCH-008：Provider 槽位获取/等待/超时跨进程聚合）
    # ------------------------------------------------------------------ #
    def metric_key(self, namespace: str) -> str:
        return f"{settings.redis_key_prefix}metrics:{namespace}"

    async def incr_metric(
        self,
        field: str,
        amount: float = 1.0,
        *,
        namespace: str = "provider_slot",
        ttl_seconds: int = 3600,
    ) -> None:
        """把指标累加到 Valkey Hash（带 TTL）；Redis 不可用时降级进程内。"""
        key = self.metric_key(namespace)
        ttl = max(60, int(ttl_seconds))
        if self._redis is not None:
            try:
                await self._redis.hincrbyfloat(key, str(field), float(amount))
                await self._redis.expire(key, ttl)
                self._connected = True
                return
            except Exception as exc:
                self._connected = False
                logger.warning("写入 Redis 指标 Hash 失败，降级进程内: %s", exc)
        bucket = self._local_metrics.setdefault(key, {})
        bucket[str(field)] = float(bucket.get(str(field), 0.0)) + float(amount)

    async def read_metrics(self, namespace: str = "provider_slot") -> dict[str, float]:
        """读取集群指标 Hash；Redis 不可用时返回进程内聚合值。"""
        key = self.metric_key(namespace)
        if self._redis is not None:
            try:
                data = await self._redis.hgetall(key)
                self._connected = True
                result: dict[str, float] = {}
                for field, value in (data or {}).items():
                    try:
                        result[str(field)] = float(value)
                    except (TypeError, ValueError):
                        continue
                return result
            except Exception as exc:
                self._connected = False
                logger.warning("读取 Redis 指标 Hash 失败: %s", exc)
        return dict(self._local_metrics.get(key, {}))

    # ------------------------------------------------------------------ #
    # 通用固定窗口限流（ARCH-001 §6.1：自助注册 / 邀请码兑换）
    # ------------------------------------------------------------------ #
    def _fixed_window_key(self, scope: str, identity: str, window_seconds: int) -> str:
        window = _fixed_window(time.time(), window_seconds)
        safe = re.sub(r"[^A-Za-z0-9_.:@\-\[\]]", "_", identity)[:128]
        return f"{settings.redis_key_prefix}auth:rl:{scope}:{safe}:{window}"

    async def rate_limit_allowed(self, scope: str, identity: str, *, limit: int, window_seconds: int) -> bool:
        """通用固定窗口限流：``limit<=0`` 表示不限制；否则窗口内计数达上限即拒绝。"""
        if limit <= 0 or not identity:
            return True
        window = max(1, int(window_seconds))
        count = await self._read_window(self._fixed_window_key(scope, identity, window))
        return count < int(limit)

    async def rate_limit_hit(self, scope: str, identity: str, *, window_seconds: int) -> int:
        """记录一次命中并返回窗口内当前计数。"""
        if not identity:
            return 0
        window = max(1, int(window_seconds))
        return await self._incr_window(self._fixed_window_key(scope, identity, window), window)

    async def consume_rate_limit(
        self, scope: str, identity: str, *, limit: int, window_seconds: int
    ) -> bool:
        """原子「检查并占用」固定窗口限流额度（ARCH-001 §6.1 / §6.2）。

        先 INCR 再比较 ``count <= limit``，Redis 侧由 Lua 保证原子性，进程内降级由事件循环
        单线程保证；消除 ``rate_limit_allowed`` + ``rate_limit_hit`` 两步之间的 check-then-hit
        并发竞态（并发 N 个请求可同时通过预检导致超发）。``limit<=0`` 或无身份表示不限制。
        """
        if limit <= 0 or not identity:
            return True
        window = max(1, int(window_seconds))
        count = await self._incr_window(self._fixed_window_key(scope, identity, window), window)
        return count <= int(limit)

    async def record_login_failure(self, ip: str | None, username: str | None) -> None:
        """登录失败时累加 IP 维度与 IP+username 维度计数。"""
        if not ip:
            return
        ip_window = max(1, int(settings.login_ip_window_seconds))
        await self._incr_window(
            self._login_window_key("ip", ip, ip_window), ip_window
        )
        if not username:
            return
        user_window = max(1, int(settings.login_ip_user_window_seconds))
        key = self._login_window_key("ipu", f"{ip}|{username}", user_window)
        await self._incr_window(key, user_window)

    async def clear_login_failures(self, ip: str | None, username: str | None) -> None:
        if not ip or not username:
            return
        user_window = max(1, int(settings.login_ip_user_window_seconds))
        key = self._login_window_key("ipu", f"{ip}|{username}", user_window)
        self._local_login_failures.pop(key, None)
        self._local_login_counters.pop(key, None)
        if self._redis is not None:
            with contextlib.suppress(Exception):
                await self._redis.delete(key)

    # ------------------------------------------------------------------ #
    # WebSocket 一次性短期票据（P2-11）：避免 JWT 走 URL Query String 泄露到访问日志
    # ------------------------------------------------------------------ #
    def _ws_ticket_key(self, ticket: str) -> str:
        return f"{settings.redis_key_prefix}auth:ws-ticket:{ticket}"

    async def issue_ws_ticket(self, token: str, ttl_seconds: int = 60) -> str:
        """签发一次性票据：票据本身是随机串，Redis / 本地仅保存到期的 JWT 供握手时兑换。"""
        ticket = uuid.uuid4().hex + uuid.uuid4().hex
        ttl = max(5, int(ttl_seconds))
        if self._redis is not None:
            try:
                await self._redis.set(self._ws_ticket_key(ticket), token, ex=ttl)
                self._connected = True
                return ticket
            except Exception as exc:
                self._connected = False
                logger.warning("写入 Redis WS 票据失败，降级进程内: %s", exc)
        self._bounded_set(self._local_ws_tickets, ticket, (token, time.monotonic() + ttl))
        return ticket

    async def consume_ws_ticket(self, ticket: str | None) -> str | None:
        """消费即删除（一次性）；返回兑换出的 JWT，票据无效 / 过期返回 None。"""
        if not ticket:
            return None
        if self._redis is not None:
            try:
                value = await self._redis.eval(
                    _TAKE_TRANSIENT_SCRIPT, 1, self._ws_ticket_key(ticket)
                )
                self._connected = True
                return value
            except Exception as exc:
                self._connected = False
                logger.warning("消费 Redis WS 票据失败（fail-closed）: %s", exc)
                return None
        entry = self._local_ws_tickets.pop(ticket, None)
        if entry is None or entry[1] <= time.monotonic():
            return None
        return entry[0]

    async def consume_wake(self, stage: str, timeout: float) -> bool:
        """等待唤醒信号；超时返回 False（调用方继续兜底轮询）。"""
        key = self._wake_key(stage)
        if self._redis is not None:
            try:
                result = await self._redis.brpop(key, timeout=max(1, int(timeout)))
                self._connected = True
                return result is not None
            except Exception as exc:
                self._connected = False
                logger.warning("等待 Redis 队列唤醒失败: %s", exc)
                return False
        if self._local_wakes.get(key, 0) > 0:
            self._local_wakes[key] -= 1
            return True
        await asyncio.sleep(min(max(timeout, 0.05), 1.0))
        return False

    # ------------------------------------------------------------------ #
    # 通用短时键值（R2 FINAL-29：MCP 破坏性工具两阶段确认 token）
    # ------------------------------------------------------------------ #
    def transient_key(self, namespace: str, token: str) -> str:
        return f"{settings.redis_key_prefix}{namespace}:{token}"

    async def set_transient(self, namespace: str, token: str, value: str, ttl_seconds: int) -> None:
        """写入短时键值（带 TTL）；Redis 不可用时降级进程内（同样带过期）。"""
        key = self.transient_key(namespace, token)
        ttl = max(1, int(ttl_seconds))
        if self._redis is not None:
            try:
                await self._redis.set(key, value, ex=ttl)
                self._connected = True
                return
            except Exception as exc:
                self._connected = False
                logger.warning("写入 Redis 短时键值失败，降级进程内: %s", exc)
        self._bounded_set(self._local_transient, key, (value, time.monotonic() + ttl))

    async def take_transient(self, namespace: str, token: str) -> str | None:
        """读取并删除（一次性）；不存在或已过期返回 None。"""
        if not token:
            return None
        key = self.transient_key(namespace, token)
        if self._redis is not None:
            try:
                value = await self._redis.eval(_TAKE_TRANSIENT_SCRIPT, 1, key)
                self._connected = True
                return value
            except Exception as exc:
                self._connected = False
                logger.warning("读取 Redis 短时键值失败（fail-closed）: %s", exc)
                return None
        entry = self._local_transient.pop(key, None)
        if entry is None:
            return None
        value, expires = entry
        if expires <= time.monotonic():
            return None
        return value

    async def available_concurrency_slots(
        self, scope: str, key: int | str, limit: int
    ) -> int | None:
        """只读预检并发槽位余量（ARCH-005 Fix-3）。

        * Redis 模式：单 Key Lua 脚本清理过期成员后返回精确余量；
        * 本地降级模式：按 ``_local_slots`` 剪除过期成员后返回精确余量；
        * Redis 瞬断：返回 ``None``（保守回退旧抢占路径，绝不因缓存故障饿死队列）。
        """
        if limit <= 0:
            return 0
        slot_key = self._slot_key(scope, key)
        if self._redis is not None:
            try:
                avail = await self._redis.eval(
                    _AVAILABLE_SLOTS_SCRIPT,
                    1,
                    slot_key,
                    int(time.time() * 1000),
                    int(limit),
                )
                self._connected = True
                return max(0, int(avail))
            except Exception as exc:
                self._connected = False
                logger.warning("预检 Redis 并发槽位余量失败（回退旧路径）: %s", exc)
                return None
        members = self._local_slots.get(slot_key, {})
        current = time.monotonic()
        live = sum(1 for expires in members.values() if expires > current)
        return max(0, int(limit) - live)

    async def acquire_concurrency_slot(
        self,
        scope: str,
        key: int | str,
        limit: int,
        ttl_seconds: float,
        holder: str,
        *,
        raise_on_error: bool = False,
    ) -> bool:
        """借出 project/environment 级并发槽位；超限返回 False。

        ``holder`` 必须全局唯一（worker_id:execution_id），续期/归还原位操作，
        崩溃遗留成员由 ZSET score 在下一次抢占时自动剪除。
        """
        if limit <= 0 or not holder:
            return False
        slot_key = self._slot_key(scope, key)
        ttl_ms = max(1000, int(ttl_seconds * 1000))
        if self._redis is not None:
            try:
                acquired = await self._redis.eval(
                    _ACQUIRE_SLOT_SCRIPT,
                    1,
                    slot_key,
                    int(time.time() * 1000),
                    int(limit),
                    ttl_ms,
                    holder,
                )
                self._connected = True
                return bool(acquired)
            except Exception as exc:
                self._connected = False
                logger.warning("借出 Redis 并发槽位失败（fail-closed）: %s", exc)
                if raise_on_error:
                    raise ControlStoreError(str(exc)) from exc
                return False
        members = self._local_slots.setdefault(slot_key, {})
        current = time.monotonic()
        for member, expires in list(members.items()):
            if expires <= current:
                members.pop(member, None)
        if len(members) >= limit:
            if not members:
                self._local_slots.pop(slot_key, None)
            return False
        members[holder] = current + ttl_seconds
        return True

    async def renew_concurrency_slot(
        self,
        scope: str,
        key: int | str,
        ttl_seconds: float,
        holder: str,
        *,
        raise_on_error: bool = False,
    ) -> bool:
        """续期并发槽位；成员已被剪除/过期时返回 False。"""
        if not holder:
            return False
        slot_key = self._slot_key(scope, key)
        ttl_ms = max(1000, int(ttl_seconds * 1000))
        if self._redis is not None:
            try:
                renewed = await self._redis.eval(
                    _RENEW_SLOT_SCRIPT,
                    1,
                    slot_key,
                    int(time.time() * 1000),
                    ttl_ms,
                    holder,
                )
                self._connected = True
                return bool(renewed)
            except Exception as exc:
                self._connected = False
                logger.warning("续期 Redis 并发槽位失败: %s", exc)
                if raise_on_error:
                    raise ControlStoreError(str(exc)) from exc
                return False
        members = self._local_slots.get(slot_key, {})
        current = time.monotonic()
        if holder not in members or members[holder] <= current:
            return False
        members[holder] = current + ttl_seconds
        return True

    async def release_concurrency_slot(
        self, scope: str, key: int | str, holder: str
    ) -> None:
        if not holder:
            return
        slot_key = self._slot_key(scope, key)
        if self._redis is not None:
            try:
                await self._redis.eval(
                    _RELEASE_SLOT_SCRIPT, 1, slot_key, holder
                )
                self._connected = True
                return
            except Exception as exc:
                self._connected = False
                logger.warning("归还 Redis 并发槽位失败（等待 TTL 释放）: %s", exc)
                return
        members = self._local_slots.get(slot_key, {})
        members.pop(holder, None)
        if not members:
            self._local_slots.pop(slot_key, None)

    # ------------------------------------------------------------------ #
    # Token 吊销表（jti denylist）：用于退出登录立即令当前 Token 失效。
    # ------------------------------------------------------------------ #
    def _jti_key(self, jti: str) -> str:
        return f"{settings.redis_key_prefix}auth:revoked:{jti}"

    async def revoke_jti(self, jti: str, ttl_seconds: float) -> None:
        if not jti:
            return
        ttl = max(1, int(ttl_seconds))
        key = self._jti_key(jti)
        if self._redis is not None:
            try:
                await self._redis.set(key, "1", ex=ttl)
                self._connected = True
            except Exception as exc:
                self._connected = False
                logger.warning("写入 Redis Token 吊销表失败，降级本地记录: %s", exc)
        # 无论 Redis 是否成功，本地也保留一份短期吊销记录避免瞬断窗口回放；
        # 先清理已过期条目，避免未过期的吊销 jti 被上限淘汰。
        now_mono = time.monotonic()
        expired = [key for key, exp in self._revoked_jtis.items() if exp <= now_mono]
        for key in expired:
            self._revoked_jtis.pop(key, None)
        self._bounded_set(self._revoked_jtis, jti, now_mono + ttl)

    async def is_jti_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        now_mono = time.monotonic()
        local_exp = self._revoked_jtis.get(jti)
        if local_exp is not None:
            if local_exp > now_mono:
                return True
            self._revoked_jtis.pop(jti, None)
        if self._redis is not None:
            try:
                exists = await self._redis.exists(self._jti_key(jti))
                self._connected = True
                return bool(exists)
            except Exception as exc:
                self._connected = False
                logger.warning("查询 Redis Token 吊销表失败: %s", exc)
                # P2-09：生产环境无 PostgreSQL 兜底表时必须 fail-closed，
                # 否则 Redis 瞬断窗口内已吊销 JWT 可继续通过校验。
                if settings.is_production:
                    raise ControlStoreError("Token 吊销表暂不可用") from exc
        return False


control_store = ControlStore()
