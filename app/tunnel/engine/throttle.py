# 命名空间级分段冷却限速器：
# - 每个命名空间独享自己的限速状态，绝不跨命名空间互相拖慢（如 taobao 冷却时 gemini 仍可秒级执行）
# - 支持常规请求与敏感/写请求双档随机间隔（如淘宝 3–5.5s / 5–9s，BOSS 3.5–6.5s）
# - 支持连续请求分段冷却（如淘宝每 12–15 次冷却 15–30s，BOSS 每 10–12 次冷却 15–25s）
# - 支持实时查询当前冷却倒计时（cooldown_remaining_s）与统计信息，供统一调试接口展示

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any


# 单个命名空间专属的请求节流与分段冷却控制器
class NamespaceThrottle:
    # 初始化常规/敏感间隔范围、分段冷却阈值与可注入时钟/休眠函数（便于离线单测）
    def __init__(
        self,
        *,
        enabled: bool = True,
        delay_min: float = 0.0,
        delay_max: float = 0.0,
        sensitive_delay_min: float | None = None,
        sensitive_delay_max: float | None = None,
        cooldown_min_reqs: int = 0,
        cooldown_max_reqs: int = 0,
        cooldown_min_s: float = 0.0,
        cooldown_max_s: float = 0.0,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        uniform_fn: Callable[[float, float], float] = random.uniform,
        randint_fn: Callable[[int, int], int] = random.randint,
    ) -> None:
        self.enabled = enabled
        self.delay_min = max(0.0, delay_min)
        self.delay_max = max(self.delay_min, delay_max)
        self.sensitive_delay_min = (
            self.delay_min if sensitive_delay_min is None else max(0.0, sensitive_delay_min)
        )
        self.sensitive_delay_max = (
            max(self.sensitive_delay_min, self.delay_max)
            if sensitive_delay_max is None
            else max(self.sensitive_delay_min, sensitive_delay_max)
        )
        self.cooldown_min_reqs = max(0, cooldown_min_reqs)
        self.cooldown_max_reqs = max(self.cooldown_min_reqs, cooldown_max_reqs)
        self.cooldown_min_s = max(0.0, cooldown_min_s)
        self.cooldown_max_s = max(self.cooldown_min_s, cooldown_max_s)

        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._uniform = uniform_fn
        self._randint = randint_fn

        self._total_requests = 0
        self._window_reqs = 0
        self._window_limit = self._next_window_limit()
        self._cooldown_count = 0
        self._last_request_monotonic: float | None = None
        self._last_request_wall: float | None = None
        self._cooldown_until_monotonic: float | None = None

    # 计算下一轮触发分段冷却的连续请求数阈值
    def _next_window_limit(self) -> int:
        if not self.enabled or self.cooldown_min_reqs <= 0:
            return 0
        return self._randint(self.cooldown_min_reqs, self.cooldown_max_reqs)

    # 执行请求前等待（需在调用方持有对应命名空间锁时调用；weight 表示本次等效页面跳数）
    async def wait_before_request(self, *, is_sensitive: bool = False, weight: int = 1) -> float:
        step_weight = max(1, int(weight))
        if not self.enabled:
            self._total_requests += 1
            self._last_request_monotonic = self._monotonic()
            self._last_request_wall = time.time()
            return 0.0

        now = self._monotonic()
        elapsed = (
            max(0.0, now - self._last_request_monotonic)
            if self._last_request_monotonic is not None
            else None
        )

        # 若自然空闲时长已超过完整冷却上限，自动清零连续窗口计数，避免无谓人工等待
        if elapsed is not None and self.cooldown_max_s > 0 and elapsed >= self.cooldown_max_s:
            self._window_reqs = 0

        waited = 0.0
        # 达到本轮连续请求上限时触发分段长休息
        if self._window_limit > 0 and self._window_reqs >= self._window_limit:
            target_rest = self._uniform(self.cooldown_min_s, self.cooldown_max_s)
            wait_sec = max(0.0, target_rest - (elapsed or 0.0))
            if wait_sec > 0:
                self._cooldown_until_monotonic = now + wait_sec
                try:
                    await self._sleep(wait_sec)
                    waited = wait_sec
                finally:
                    self._cooldown_until_monotonic = None
            self._cooldown_count += 1
            self._window_limit = self._next_window_limit()
            self._window_reqs = step_weight
            self._total_requests += 1
            self._last_request_monotonic = self._monotonic()
            self._last_request_wall = time.time()
            return waited

        # 常规或敏感写操作按对应区间做随机慢节奏间隔
        if self._total_requests > 0 and elapsed is not None:
            low = self.sensitive_delay_min if is_sensitive else self.delay_min
            high = self.sensitive_delay_max if is_sensitive else self.delay_max
            gap = self._uniform(low, high)
            wait_sec = max(0.0, gap - elapsed)
            if wait_sec > 0:
                self._cooldown_until_monotonic = now + wait_sec
                try:
                    await self._sleep(wait_sec)
                    waited = wait_sec
                finally:
                    self._cooldown_until_monotonic = None

        self._total_requests += 1
        self._window_reqs += step_weight
        self._last_request_monotonic = self._monotonic()
        self._last_request_wall = time.time()
        return waited

    # 在整组页面交互完成后刷新最近完成时间，确保下一次请求严格等待净冷却间隔
    def mark_request_completed(self) -> None:
        self._last_request_monotonic = self._monotonic()
        self._last_request_wall = time.time()

    # 返回当前剩余等待/冷却倒计时秒数（无等待时为 0.0）
    def cooldown_remaining_s(self) -> float:
        if self._cooldown_until_monotonic is None:
            return 0.0
        return round(max(0.0, self._cooldown_until_monotonic - self._monotonic()), 2)

    # 返回结构化限速与冷却诊断信息
    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "total_requests": self._total_requests,
            "window_reqs": self._window_reqs,
            "window_limit": self._window_limit,
            "cooldown_count": self._cooldown_count,
            "cooldown_remaining_s": self.cooldown_remaining_s(),
            "delay_range_sec": [self.delay_min, self.delay_max],
            "sensitive_delay_range_sec": [self.sensitive_delay_min, self.sensitive_delay_max],
            "cooldown_range_sec": [self.cooldown_min_s, self.cooldown_max_s],
            "last_request_at": (
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._last_request_wall))
                if self._last_request_wall is not None
                else None
            ),
        }
