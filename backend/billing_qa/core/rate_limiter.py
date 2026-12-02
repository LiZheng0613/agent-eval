"""QPS 令牌限流（任务级）。"""

from __future__ import annotations

import asyncio
import contextlib
import time


class QpsLimiter:
    """均匀发放令牌，保证任务整体 QPS 不超过配置值；支持运行态动态调速并即时唤醒等待方。"""

    def __init__(self, qps: float):
        self.interval = 1.0 / max(qps, 0.001)
        self._next_at = 0.0
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()

    def set_qps(self, qps: float) -> None:
        """运行态调整速率；调高 QPS 时回拉下一次放行时刻并唤醒等待中的 worker。"""
        self.interval = 1.0 / max(qps, 0.001)
        now = time.monotonic()
        if self._next_at > now + self.interval:
            self._next_at = now + self.interval
        self._wake.set()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                if now >= self._next_at:
                    self._next_at = now + self.interval
                    return
                wait = self._next_at - now
                self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=wait)
