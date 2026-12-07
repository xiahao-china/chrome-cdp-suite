# 按命名空间隔离的标签页池、换血策略与防踢循环熔断模块。
# 核心设计：
# 1. 每个命名空间（gemini / taobao / boss / 任意自定义 ns）拥有独立的 asyncio.Lock、
#    独立的自建标签页池、独立的 NamespaceThrottle 与独立的换血/熔断状态，绝不互相阻塞或污染
# 2. gemini：多标签页会话绑定 + 空闲回收池（LRU），支持按 session_key 复用与重置回首页
# 3. taobao：按 origin/session_key 懒加载 Worker 池，支持 40 次/50 分钟自动换血与双档分段冷却
# 4. boss：常驻单 Worker 页（默认 https://www.zhipin.com/），35 次/45 分钟自然换血，
#    严格区分自然换血与异常被踢回 about:blank/非站点页，短时间连续被踢即触发防循环熔断
# 5. 安全边界：所有关闭操作仅清理本底座自建标签页，并内置末页保护（绝不导致用户 Chrome 退出）

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse, urlsplit

from app.core.log_buffer import RingLogBuffer
from app.engine.throttle import NamespaceThrottle

logger = logging.getLogger(__name__)


# BOSS 等启用防踢熔断的命名空间在短时间内连续被踢回 about:blank 或非预期关闭时抛出的异常
class WorkerKickLoopError(RuntimeError):
    # 初始化熔断诊断字段
    def __init__(
        self,
        message: str,
        *,
        namespace: str,
        kick_count: int,
        last_url: str | None = None,
    ) -> None:
        self.namespace = namespace
        self.kick_count = kick_count
        self.last_url = last_url
        super().__init__(message)

    # 转为可安全返回给 REST/MCP 的结构化诊断字典
    def to_detail(self) -> dict[str, Any]:
        return {
            "error_code": "WORKER_KICK_LOOP",
            "namespace": self.namespace,
            "message": str(self),
            "kick_count": self.kick_count,
            "last_url": self.last_url,
            "operator_actions": [
                "检查 Chrome 中是否打开了 DevTools 开发者工具面板或触发了站点反调试拦截",
                "确认日常 Chrome 可正常访问目标站点且未跳转到安全验证页",
                "排查后调用 POST /api/v1/debug/reset-breaker 或 tunnel_refresh_namespace 复位",
            ],
        }


# 单个命名空间的运行策略配置
@dataclass(slots=True)
class NamespacePolicy:
    name: str
    default_url: str = "about:blank"
    max_tabs: int = 4
    max_idle_pool: int = 0
    max_requests: int = 0
    max_age_s: float = 0.0
    allowed_host_suffixes: tuple[str, ...] = ()
    kick_breaker_enabled: bool = False
    max_unexpected_kicks: int = 2
    kick_window_seconds: float = 180.0
    nav_timeout_ms: int = 30000
    reset_url_on_recycle: str | None = None
    separate_window: bool = False


# 单个自建标签页运行元数据
@dataclass(slots=True)
class TabEntry:
    session_key: str
    page: Any
    origin: str
    created_at: float
    last_used_at: float
    requests: int = 0
    owned: bool = True

    # 生成脱敏页签摘要（去除 query 防止敏感参数泄露）
    def summary(self, now: float) -> dict[str, Any]:
        closed = True
        safe_url: str | None = None
        try:
            closed = bool(self.page.is_closed())
            if not closed:
                raw = str(self.page.url or "")
                safe_url = raw.split("?", 1)[0] if raw else None
        except Exception:
            closed = True
        return {
            "session_key": self.session_key,
            "origin": self.origin,
            "url": safe_url,
            "closed": closed,
            "owned": self.owned,
            "requests": self.requests,
            "age_s": round(max(0.0, now - self.created_at), 1),
            "idle_s": round(max(0.0, now - self.last_used_at), 1),
        }


# 安全提取 URL 的 origin（scheme://netloc）
def extract_origin(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return url


# 判断 URL 主机名是否命中允许的域名后缀集合
def matches_host_suffixes(url: str | None, suffixes: tuple[str, ...]) -> bool:
    if not suffixes:
        return True
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return False
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)


# 安全关闭自建标签页（含末页保护：防止关闭 Windows Chrome 最后一个标签页导致浏览器退出）
async def safe_close_page(page: Any, *, ctx: Any | None = None) -> None:
    if page is None:
        return
    with suppress(Exception):
        if page.is_closed():
            return
        context = ctx or getattr(page, "context", None)
        if context is not None:
            open_pages = [p for p in getattr(context, "pages", []) if not p.is_closed()]
            if len(open_pages) <= 1:
                await context.new_page()
        await page.close()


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

    # 防踢循环熔断状态（BOSS 等站点启用）
    unexpected_kick_timestamps: deque[float] = field(default_factory=deque)
    unexpected_kick_count: int = 0
    kick_breaker_tripped: bool = False
    last_kick_reason: str | None = None
    last_kick_url: str | None = None

    # 裁剪窗口外的历史异常踢出记录
    def _prune_kick_window(self, now: float) -> None:
        cutoff = now - self.policy.kick_window_seconds
        while self.unexpected_kick_timestamps and self.unexpected_kick_timestamps[0] < cutoff:
            self.unexpected_kick_timestamps.popleft()

    # 记录一次异常踢出；若窗口内达到阈值则置位熔断器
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

    # 显式复位防踢熔断器
    def reset_kick_breaker(self) -> None:
        self.unexpected_kick_timestamps.clear()
        self.kick_breaker_tripped = False
        self.last_kick_reason = None
        self.last_kick_url = None

    # 抛出结构化防循环熔断异常
    def _raise_kick_breaker(self) -> None:
        raise WorkerKickLoopError(
            f"命名空间 {self.policy.name} 的 Worker 页在短时间内连续被踢回空白页或非预期关闭，"
            "已触发防循环熔断，停止自动重开标签页。",
            namespace=self.policy.name,
            kick_count=self.unexpected_kick_count,
            last_url=self.last_kick_url,
        )

    # 判断指定页签是否达到自然换血阈值（请求次数或存活时长）
    def _needs_natural_refresh(self, entry: TabEntry, now: float) -> tuple[bool, str]:
        if self.policy.max_requests > 0 and entry.requests >= self.policy.max_requests:
            return True, f"requests={entry.requests}/{self.policy.max_requests}"
        if self.policy.max_age_s > 0:
            age = max(0.0, now - entry.created_at)
            if age >= self.policy.max_age_s:
                return True, f"age={int(age)}s/{int(self.policy.max_age_s)}s"
        return False, ""

    # 判断页签是否仍存活且停留在允许域名内（启用域名白名单时）
    def _classify_entry(self, entry: TabEntry, now: float) -> str:
        try:
            if entry.page.is_closed():
                return "closed_unexpectedly"
            url = str(entry.page.url or "")
        except Exception:
            return "closed_unexpectedly"

        if self.policy.kick_breaker_enabled and not matches_host_suffixes(
            url, self.policy.allowed_host_suffixes
        ):
            return "kicked_blank"

        should_refresh, _ = self._needs_natural_refresh(entry, now)
        if should_refresh:
            return "natural_refresh"
        return "ready"

    # 按 LRU 淘汰最久未用页签，保持总活跃页不超过 max_tabs
    async def _evict_lru_if_needed(self, ctx: Any) -> None:
        while len(self.tabs) >= self.policy.max_tabs and self.tabs:
            _, old_entry = self.tabs.popitem(last=False)
            await safe_close_page(old_entry.page, ctx=ctx)

    # 尝试从空闲回收池取出可用页面（供 gemini 多会话池复用）
    async def _pop_idle_page(self, target_url: str, ctx: Any) -> Any | None:
        while self.idle_pool:
            page = self.idle_pool.popleft()
            try:
                if page.is_closed():
                    continue
                if target_url and str(page.url or "").rstrip("/") != target_url.rstrip("/"):
                    await page.goto(
                        target_url,
                        wait_until="domcontentloaded",
                        timeout=self.policy.nav_timeout_ms,
                    )
                return page
            except Exception:
                await safe_close_page(page, ctx=ctx)
        return None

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
                if self.policy.kick_breaker_enabled:
                    tripped = self._record_unexpected_kick(reason=state, observed_url=observed)
                    if tripped:
                        self._raise_kick_breaker()
            else:
                await safe_close_page(existing.page, ctx=ctx)
                self.refresh_count += 1

        # 优先复用空闲池（如 gemini），否则按 LRU 腾位并新建标签页
        page = await self._pop_idle_page(target_url, ctx)
        if page is None:
            await self._evict_lru_if_needed(ctx)
            if page_factory is not None:
                page = await page_factory(ctx)
            else:
                page = await ctx.new_page()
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

        # 新建页完成后立即复核（对启用防踢熔断的命名空间，防止刚打开就被踢回 about:blank）
        if self.policy.kick_breaker_enabled:
            try:
                cur_url = str(page.url or "")
                still_ok = not page.is_closed() and matches_host_suffixes(
                    cur_url, self.policy.allowed_host_suffixes
                )
            except Exception:
                cur_url = ""
                still_ok = False
            if not still_ok:
                observed = cur_url.split("?", 1)[0] if cur_url else None
                tripped = self._record_unexpected_kick(
                    reason="kicked_after_open",
                    observed_url=observed,
                )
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

    # 释放指定 session_key：若配置了空闲回收池且 close=False 则重置回首页复用，否则直接关闭
    async def release_tab_unlocked(
        self,
        ctx: Any,
        *,
        session_key: str,
        close: bool = False,
    ) -> bool:
        entry = self.tabs.pop(session_key, None)
        if entry is None:
            return False

        if (
            not close
            and self.policy.max_idle_pool > 0
            and len(self.idle_pool) < self.policy.max_idle_pool
        ):
            try:
                if not entry.page.is_closed():
                    reset_url = self.policy.reset_url_on_recycle or self.policy.default_url
                    if reset_url and str(entry.page.url or "").rstrip("/") != reset_url.rstrip("/"):
                        await entry.page.goto(
                            reset_url,
                            wait_until="domcontentloaded",
                            timeout=self.policy.nav_timeout_ms,
                        )
                    self.idle_pool.append(entry.page)
                    return True
            except Exception:
                pass

        await safe_close_page(entry.page, ctx=ctx)
        return True

    # 关闭本命名空间所有自建标签页与空闲池（不影响其他命名空间与用户日常 Chrome 标签页）
    async def close_all_unlocked(self, ctx: Any | None = None) -> int:
        closed_count = 0
        for entry in list(self.tabs.values()):
            await safe_close_page(entry.page, ctx=ctx)
            closed_count += 1
        self.tabs.clear()

        while self.idle_pool:
            page = self.idle_pool.popleft()
            await safe_close_page(page, ctx=ctx)
            closed_count += 1
        return closed_count

    # 清空内存引用（用于 CDP 底层断线重置，不触碰已失效连接）
    def clear_state_only(self) -> None:
        self.tabs.clear()
        self.idle_pool.clear()

    # 导出本命名空间的调试诊断快照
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
