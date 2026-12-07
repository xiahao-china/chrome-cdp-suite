# 单并发互斥与慢节奏反爬节流器：
# - 单并发互斥锁（asyncio.Lock）：同一时间仅允许 1 个 BOSS 只读请求在浏览器中执行
# - 慢节奏随机间隔：连续两次请求之间随机等待 3.5–6.5 秒（可配置）
# - 分段冷却机制：每连续执行 10–12 次请求自动额外休息 15–25 秒，避免触发平台频率风控
# - 绝不伪造鼠标轨迹，仅依靠真实浏览器会话与自然慢节奏降低风控概率

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any, Literal


# 管理单并发串行执行、随机请求间隔与连续请求分段冷却
class RequestThrottle:
    # 初始化间隔范围、详情独立慢间隔、分段冷却阈值与可注入的时钟/休眠/随机函数（便于离线单测）
    def __init__(
        self,
        *,
        delay_min: float = 3.5,
        delay_max: float = 6.5,
        detail_delay_min: float = 8.0,
        detail_delay_max: float = 14.0,
        batch_min_count: int = 10,
        batch_max_count: int = 12,
        cooldown_min_sec: float = 15.0,
        cooldown_max_sec: float = 25.0,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        uniform_fn: Callable[[float, float], float] = random.uniform,
        randint_fn: Callable[[int, int], int] = random.randint,
    ) -> None:
        self.delay_min = max(0.0, delay_min)
        self.delay_max = max(self.delay_min, delay_max)
        self.detail_delay_min = max(0.0, detail_delay_min)
        self.detail_delay_max = max(self.detail_delay_min, detail_delay_max)
        self.batch_min_count = max(1, batch_min_count)
        self.batch_max_count = max(self.batch_min_count, batch_max_count)
        self.cooldown_min_sec = max(0.0, cooldown_min_sec)
        self.cooldown_max_sec = max(self.cooldown_min_sec, cooldown_max_sec)

        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._uniform = uniform_fn
        self._randint = randint_fn
        self._lock = asyncio.Lock()

        self._total_requests = 0
        self._batch_requests = 0
        self._cooldown_count = 0
        self._next_batch_limit = self._randint(self.batch_min_count, self.batch_max_count)
        self._last_request_monotonic: float | None = None
        self._last_request_wall: float | None = None

    # 返回底层单并发互斥锁，供调用方做上下文串行控制
    @property
    def lock(self) -> asyncio.Lock:
        return self._lock

    # 在单并发锁内执行带限速与分段冷却保护的异步操作
    async def run(
        self,
        action: Callable[[], Awaitable[Any]],
        *,
        profile: Literal["default", "detail"] = "default",
    ) -> Any:
        async with self._lock:
            await self._wait_before_request(profile=profile)
            try:
                return await action()
            finally:
                self._mark_completed()

    # 请求前计算所需等待时长：优先检查分段冷却，再按 profile（列表/详情）保证随机慢间隔
    async def _wait_before_request(
        self, *, profile: Literal["default", "detail"] = "default"
    ) -> None:
        if self._total_requests == 0:
            return

        now = self._monotonic()
        elapsed = (
            max(0.0, now - self._last_request_monotonic)
            if self._last_request_monotonic is not None
            else 0.0
        )

        # 达到本轮连续请求上限时触发分段长休息（15–25s）
        if self._batch_requests >= self._next_batch_limit:
            target_cooldown = self._uniform(self.cooldown_min_sec, self.cooldown_max_sec)
            wait_sec = max(0.0, target_cooldown - elapsed)
            if wait_sec > 0:
                await self._sleep(wait_sec)
            self._batch_requests = 0
            self._cooldown_count += 1
            self._next_batch_limit = self._randint(self.batch_min_count, self.batch_max_count)
            return

        if profile == "detail":
            dmin, dmax = self.detail_delay_min, self.detail_delay_max
        else:
            dmin, dmax = self.delay_min, self.delay_max
        target_delay = self._uniform(dmin, dmax)
        wait_sec = max(0.0, target_delay - elapsed)
        if wait_sec > 0:
            await self._sleep(wait_sec)

    # 记录本次请求完成时间与累计/批次计数
    def _mark_completed(self) -> None:
        self._total_requests += 1
        self._batch_requests += 1
        self._last_request_monotonic = self._monotonic()
        self._last_request_wall = time.time()

    # 返回只读限速与冷却统计信息（供健康检查与状态诊断展示）
    def stats(self) -> dict[str, Any]:
        return {
            "total_requests": self._total_requests,
            "batch_requests": self._batch_requests,
            "next_batch_cooldown_at": self._next_batch_limit,
            "cooldown_count": self._cooldown_count,
            "delay_range_sec": [self.delay_min, self.delay_max],
            "cooldown_range_sec": [self.cooldown_min_sec, self.cooldown_max_sec],
            "last_request_at": (
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._last_request_wall))
                if self._last_request_wall is not None
                else None
            ),
        }
