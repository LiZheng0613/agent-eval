"""任务控制面：Redis 状态标志位（RUNNING / ABORTING / ABORTED / FINISHED / FAILED），带进程内降级。"""

from __future__ import annotations

import contextlib
import json
import time
from collections import OrderedDict
from typing import Any

import redis.asyncio as aioredis

from billing_qa.core.config import settings
from billing_qa.core.logging import get_logger

logger = get_logger(__name__)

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


class ControlStoreError(RuntimeError):
    """Redis 瞬时通信异常（用于区分「锁已易主」与「网络抖动」）。"""


class ControlStore:
    """Redis 优先；未配置或启动时连不上自动降级为进程内字典，保证单机可运行。

    一旦成功连接 Redis，分布式运行锁操作在 Redis 瞬断时**fail-closed**，不再
    静默降级为进程内锁，杜绝多实例部署下的脑裂双主。
    """

    def __init__(self) -> None:
        self._redis: aioredis.Redis | None = None
        self._local: OrderedDict[str, str] = OrderedDict()
        self._local_hash: OrderedDict[str, dict[str, str]] = OrderedDict()
        # 进程内运行锁：name -> (token, 过期时刻 monotonic 秒)
        self._local_locks: dict[str, tuple[str, float]] = {}
        # 进程内已吊销 JWT jti -> 过期时刻 monotonic 秒
        self._revoked_jtis: OrderedDict[str, float] = OrderedDict()
        self._connected = False
        self._checked = False

    @property
    def using_redis(self) -> bool:
        return self._connected and self._redis is not None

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
        try:
            client = aioredis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=3.0,
                socket_timeout=5.0,
            )
            await client.ping()
            self._redis = client
            self._connected = True
            logger.info("Redis 控制面已连接: %s", settings.redis_url)
        except Exception as exc:
            logger.warning("Redis 不可用，降级为进程内控制面: %s", exc)
            self._redis = None
            self._connected = False

    async def close(self) -> None:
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
        return False


control_store = ControlStore()
