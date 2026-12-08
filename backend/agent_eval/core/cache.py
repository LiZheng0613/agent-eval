"""精准多租户只读缓存（ARCH-005 §4）。

设计红线：

* 直接复用 :mod:`control_store` 的 Valkey/Redis 连接池，不新增外部存储；
* Valkey 不可用 / 超时 / 反序列化异常时 **Fail-Open 透明回源 PG**；
* 业务 Key 必须由调用方嵌入 ``p_{project_id}`` / ``d_{domain_id}`` /
  ``u_{user_id}``，本模块不提供无租户归属键；
* 失效采用 Epoch 版本号 ``INCR``（O(1)），严禁 ``KEYS *`` / 全量 ``SCAN``。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from agent_eval.core.config import settings
from agent_eval.core.control_store import control_store
from agent_eval.core.logging import get_logger
from agent_eval.core.metrics import record_cache_request

logger = get_logger(__name__)

T = TypeVar("T")

_EPOCH_TTL_SECONDS = 30 * 24 * 3600
_SINGLEFLIGHT_LOCK_MS = 5000
#: AUDIT-061：等待方退避总时长与 5s 锁 TTL 对齐（约 2.9s），避免 200ms 就放弃
#: 并发回源；最后一轮仍留出锁持有方回填缓存的时间。
_SINGLEFLIGHT_BACKOFF_SECONDS = (0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.75)
_SINGLEFLIGHT_WAIT_ROUNDS = len(_SINGLEFLIGHT_BACKOFF_SECONDS)
_SINGLEFLIGHT_WAIT_SECONDS = _SINGLEFLIGHT_BACKOFF_SECONDS[-1]


class ReadCache:
    """受控只读缓存单例；无 Redis 或关闭时透明直穿 PG。"""

    def __init__(self) -> None:
        self._hits = 0
        self._misses = 0
        self._errors = 0

    @property
    def enabled(self) -> bool:
        return bool(settings.cache_enabled) and control_store.using_redis

    @property
    def mode(self) -> str:
        if not settings.cache_enabled:
            return "disabled"
        if not control_store.using_redis:
            return "disabled"
        return "redis"

    def _client(self):
        if not settings.cache_enabled:
            return None
        return control_store._redis if control_store.using_redis else None

    def _full_key(self, key: str) -> str:
        prefix = settings.redis_key_prefix
        return key if key.startswith(prefix) else f"{prefix}{key}"

    def _record(self, domain: str, result: str) -> None:
        if result == "hit":
            self._hits += 1
        elif result == "miss":
            self._misses += 1
        else:
            self._errors += 1
        with contextlib.suppress(Exception):
            record_cache_request(domain, result)

    async def get_json(self, key: str, *, domain: str = "unknown") -> Any | None:
        client = self._client()
        if client is None:
            self._record(domain, "disabled")
            return None
        try:
            raw = await client.get(self._full_key(key))
        except Exception:
            self._record(domain, "error")
            logger.warning("读缓存失败（Fail-Open 回源）key=%s", key, exc_info=True)
            return None
        if raw is None:
            self._record(domain, "miss")
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            self._record(domain, "error")
            logger.warning("缓存反序列化失败（回源）key=%s", key)
            return None
        self._record(domain, "hit")
        return value

    async def set_json(self, key: str, value: Any, *, ttl: int) -> None:
        client = self._client()
        if client is None:
            return
        payload = json.dumps(value, ensure_ascii=False, default=str)
        try:
            await client.set(self._full_key(key), payload, ex=max(1, int(ttl)))
        except Exception:
            self._record("write", "error")
            logger.warning("写缓存失败（依赖短 TTL 收敛）key=%s", key, exc_info=True)

    async def get_or_load(
        self,
        key: str,
        loader: Callable[[], Awaitable[T]],
        *,
        ttl: int,
        singleflight: bool = False,
        domain: str = "unknown",
    ) -> T:
        client = self._client()
        if client is None:
            # 无 Redis / 关闭缓存：透明直穿，不引入多进程不一致的进程内持久缓存。
            return await loader()
        cached = await self.get_json(key, domain=domain)
        if cached is not None:
            return cached  # type: ignore[return-value]
        lock_key = f"{self._full_key(key)}:lock"
        acquired = False
        if singleflight:
            try:
                acquired = bool(
                    await client.set(lock_key, "1", nx=True, px=_SINGLEFLIGHT_LOCK_MS)
                )
            except Exception:
                self._record(domain, "error")
                acquired = False
            if not acquired:
                for delay in _SINGLEFLIGHT_BACKOFF_SECONDS:
                    await asyncio.sleep(delay)
                    cached = await self.get_json(key, domain=domain)
                    if cached is not None:
                        return cached  # type: ignore[return-value]
        try:
            value = await loader()
        finally:
            if acquired:
                try:
                    await client.delete(lock_key)
                except Exception:
                    logger.debug("释放 singleflight 锁失败 key=%s", lock_key)
        await self.set_json(key, value, ttl=ttl)
        return value

    async def get_epoch(self, scope: str, target_id: int | str) -> int:
        client = self._client()
        if client is None:
            return 0
        key = self._epoch_key(scope, target_id)
        try:
            raw = await client.get(self._full_key(key))
        except Exception:
            self._record("epoch", "error")
            return 0
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    async def bump_epoch(self, scope: str, target_id: int | str) -> int:
        """O(1) 主动失效：仅一次 ``INCR``，绝不扫描/删除整组 Key。"""
        client = self._client()
        if client is None:
            return 0
        key = self._full_key(self._epoch_key(scope, target_id))
        try:
            value = int(await client.incr(key))
            await client.expire(key, _EPOCH_TTL_SECONDS)
            return value
        except Exception:
            self._record("epoch", "error")
            logger.warning("缓存 Epoch 递增失败（依赖短 TTL 收敛）scope=%s id=%s", scope, target_id)
            return 0

    @staticmethod
    def _epoch_key(scope: str, target_id: int | str) -> str:
        return f"cache:epoch:{scope}:{target_id}"

    @staticmethod
    def epoch_token(*, scope: str, target_id: int | str, value: int) -> str:
        """构造写入 Key 的 Epoch 片段（纯函数，便于单测断言）。"""
        return f"{scope}{target_id}:v{int(value)}"

    def stats_snapshot(self) -> dict[str, Any]:
        total = self._hits + self._misses
        return {
            "enabled": bool(settings.cache_enabled),
            "mode": self.mode,
            "hits": self._hits,
            "misses": self._misses,
            "errors": self._errors,
            "hit_ratio": round(self._hits / total, 4) if total else 0.0,
        }

    def reset_stats(self) -> None:
        self._hits = 0
        self._misses = 0
        self._errors = 0


read_cache = ReadCache()
