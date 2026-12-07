# 按命名空间隔离的标签页池、换血策略与防踢循环熔断模块（委托 namespace_lease 处理租约细节）。

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from app.core.log_buffer import RingLogBuffer
from app.engine.namespace_lease import (
    NamespacePolicy,
    TabEntry,
    WorkerKickLoopError,
    classify_entry,
    evict_lru_if_needed,
    extract_origin,
    matches_host_suffixes,
    needs_natural_refresh,
    pop_idle_page,
    recycle_or_close_entry,
    safe_close_page,
)
from app.engine.throttle import NamespaceThrottle

logger = logging.getLogger(__name__)


# 单个命名空间的隔离状态容器：独占互斥锁、标签页池、空闲池、换血计数与防踢熔断器
@dataclass
class NamespacePool:
    policy: NamespacePolicy
    throttle: NamespaceThrottle
    log_buffer: RingLogBuffer | None = None
    monotonic_fn: Callable[[], float] = time.monotonic

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tabs: OrderedDict[str, TabEntry] = field(default_factory=OrderedDict)
    idle_pool: deque[Any] = field(default_factory=deque)
    refresh_count: int = 0

    unexpected_kick_timestamps: deque[float] = field(default_factory=deque)
    unexpected_kick_count: int = 0
    kick_breaker_tripped: bool = False
    last_kick_reason: str | None = None
    last_kick_url: str | None = None

    def _prune_kick_window(self, now: float) -> None:
        cutoff = now - self.policy.kick_window_seconds
        while self.unexpected_kick_timestamps and self.unexpected_kick_timestamps[0] < cutoff:
            self.unexpected_kick_timestamps.popleft()

    def _record_unexpected_kick(self, *, reason: str, observed_url: str | None) -> bool:
        now = self.monotonic_fn()
        self._prune_kick_window(now)
        self.unexpected_kick_timestamps.append(now)
        self.unexpected_kick_count += 1
        self.last_kick_reason = reason
        self.last_kick_url = observed_url
        msg = (
            f"[{self.policy.name}] 检测到 Worker 页异常失效"
            f"（原因={reason}, URL={observed_url or '<closed>'}, "
            f"窗口内={len(self.unexpected_kick_timestamps)}/{self.policy.max_unexpected_kicks}）"
        )
        logger.warning(msg)
        if self.log_buffer is not None:
            self.log_buffer.record(msg, level="WARNING", namespace=self.policy.name, source="pool")
        if len(self.unexpected_kick_timestamps) >= self.policy.max_unexpected_kicks:
            self.kick_breaker_tripped = True
            return True
        return False

    def reset_kick_breaker(self) -> None:
        self.unexpected_kick_timestamps.clear()
        self.kick_breaker_tripped = False
        self.last_kick_reason = None
        self.last_kick_url = None

    def _raise_kick_breaker(self) -> None:
        raise WorkerKickLoopError(
            f"命名空间 {self.policy.name} 的 Worker 页在短时间内连续被踢回空白页或非预期关闭，"
            "已触发防循环熔断，停止自动重开标签页。",
            namespace=self.policy.name,
            kick_count=self.unexpected_kick_count,
            last_url=self.last_kick_url,
        )

    def _needs_natural_refresh(self, entry: TabEntry, now: float) -> tuple[bool, str]:
        return needs_natural_refresh(self.policy, entry, now)

    def _classify_entry(self, entry: TabEntry, now: float) -> str:
        return classify_entry(self.policy, entry, now)

    # 确保指定 session_key 拥有可用自建标签页；需在持有 self.lock 时调用
    async def ensure_tab_unlocked(
        self,
        ctx: Any,
        *,
        session_key: str = "default",
        url: str | None = None,
        wait_until: str = "domcontentloaded",
        wait_selector: str | None = None,
        timeout_ms: int | None = None,
        force_refresh: bool = False,
        count_request: bool = True,
        ignore_goto_error: bool = False,
        page_factory: Callable[[Any], Any] | None = None,
    ) -> tuple[TabEntry, bool]:
        if self.policy.kick_breaker_enabled and self.kick_breaker_tripped:
            self._raise_kick_breaker()

        target_url = url or self.policy.default_url
        nav_timeout = timeout_ms or self.policy.nav_timeout_ms
        now = self.monotonic_fn()
        existing = self.tabs.get(session_key)

        if existing is not None:
            state = self._classify_entry(existing, now)
            if not force_refresh and state == "ready":
                self.tabs.move_to_end(session_key)
                existing.last_used_at = now
                if count_request:
                    existing.requests += 1
                return existing, False

            self.tabs.pop(session_key, None)
            if state in ("kicked_blank", "closed_unexpectedly"):
                observed: str | None = None
                if state == "kicked_blank":
                    with suppress(Exception):
                        observed = str(existing.page.url or "").split("?", 1)[0]
                await safe_close_page(existing.page, ctx=ctx)
                if self.policy.kick_breaker_enabled and self._record_unexpected_kick(
                    reason=state, observed_url=observed
                ):
                    self._raise_kick_breaker()
            else:
                await safe_close_page(existing.page, ctx=ctx)
                self.refresh_count += 1

        page = await pop_idle_page(self.idle_pool, target_url, self.policy.nav_timeout_ms, ctx)
        if page is None:
            await evict_lru_if_needed(self.tabs, self.policy.max_tabs, ctx)
            page = await page_factory(ctx) if page_factory is not None else await ctx.new_page()
            if target_url and target_url != "about:blank":
                try:
                    await page.goto(target_url, wait_until=wait_until, timeout=nav_timeout)
                except Exception:
                    if not ignore_goto_error:
                        await safe_close_page(page, ctx=ctx)
                        raise

        if wait_selector and hasattr(page, "wait_for_selector"):
            with suppress(Exception):
                await page.wait_for_selector(wait_selector, timeout=min(nav_timeout, 15000))

        if self.policy.kick_breaker_enabled:
            await self._verify_new_page_domain(page, ctx)

        now_created = self.monotonic_fn()
        entry = TabEntry(
            session_key=session_key,
            page=page,
            origin=extract_origin(target_url),
            created_at=now_created,
            last_used_at=now_created,
            requests=1 if count_request else 0,
            owned=True,
        )
        self.tabs[session_key] = entry
        self.tabs.move_to_end(session_key)
        return entry, True

    async def _verify_new_page_domain(self, page: Any, ctx: Any) -> None:
        try:
            cur_url = str(page.url or "")
            still_ok = not page.is_closed() and matches_host_suffixes(
                cur_url, self.policy.allowed_host_suffixes
            )
        except Exception:
            cur_url, still_ok = "", False
        if still_ok:
            return
        observed = cur_url.split("?", 1)[0] if cur_url else None
        tripped = self._record_unexpected_kick(reason="kicked_after_open", observed_url=observed)
        await safe_close_page(page, ctx=ctx)
        if tripped:
            self._raise_kick_breaker()
        raise WorkerKickLoopError(
            f"新打开的 {self.policy.name} Worker 页未能停留在允许站点"
            f"（当前: {observed or '已关闭'}），本次已中止以免循环触发风控。",
            namespace=self.policy.name,
            kick_count=self.unexpected_kick_count,
            last_url=observed,
        )

    async def release_tab_unlocked(
        self, ctx: Any, *, session_key: str, close: bool = False
    ) -> bool:
        entry = self.tabs.pop(session_key, None)
        if entry is None:
            return False
        await recycle_or_close_entry(self.policy, self.idle_pool, entry, ctx, close=close)
        return True

    async def close_all_unlocked(self, ctx: Any | None = None) -> int:
        closed_count = 0
        for entry in list(self.tabs.values()):
            await safe_close_page(entry.page, ctx=ctx)
            closed_count += 1
        self.tabs.clear()
        while self.idle_pool:
            await safe_close_page(self.idle_pool.popleft(), ctx=ctx)
            closed_count += 1
        return closed_count

    def clear_state_only(self) -> None:
        self.tabs.clear()
        self.idle_pool.clear()

    def debug_snapshot(self) -> dict[str, Any]:
        now = self.monotonic_fn()
        self._prune_kick_window(now)
        return {
            "namespace": self.policy.name,
            "busy": self.lock.locked(),
            "active_tabs": len(self.tabs),
            "idle_pool": len(self.idle_pool),
            "max_tabs": self.policy.max_tabs,
            "max_idle_pool": self.policy.max_idle_pool,
            "refresh_count": self.refresh_count,
            "max_requests": self.policy.max_requests,
            "max_age_s": self.policy.max_age_s,
            "tabs": [entry.summary(now) for entry in self.tabs.values()],
            "throttle": self.throttle.stats(),
            "circuit_breaker": {
                "enabled": self.policy.kick_breaker_enabled,
                "tripped": self.kick_breaker_tripped,
                "unexpected_kick_count": self.unexpected_kick_count,
                "recent_kick_count": len(self.unexpected_kick_timestamps),
                "max_unexpected_kicks": self.policy.max_unexpected_kicks,
                "last_kick_reason": self.last_kick_reason,
                "last_kick_url": self.last_kick_url,
            },
        }


__all__ = [
    "NamespacePolicy",
    "NamespacePool",
    "TabEntry",
    "WorkerKickLoopError",
    "extract_origin",
    "matches_host_suffixes",
    "safe_close_page",
]
