# 持久化 Chrome CDP 隧道核心引擎 Facade：聚合连接管理、原语执行、交互动作与诊断快照。

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.core.config import Settings, settings
from app.core.log_buffer import RingLogBuffer
from app.engine import actions as _actions
from app.engine import connection as _conn
from app.engine import primitives as _prims
from app.engine.cdp import resolve_cdp_endpoint, summarize_cdp_target
from app.engine.locators import resolve_action_locator, resolve_safe_download_path
from app.engine.namespaces import NamespacePolicy, NamespacePool, TabEntry
from app.engine.primitives import FORBIDDEN_FETCH_HEADERS, PAGE_FETCH_JS, eval_in_world
from app.engine.throttle import NamespaceThrottle

logger = logging.getLogger(__name__)


# 延迟加载 patchright 的 async_playwright 工厂（便于离线单测 monkeypatch 与加速启动）
def _load_async_playwright() -> Callable[[], Any]:
    from patchright.async_api import async_playwright

    return async_playwright


# 核心持久化 CDP 隧道底座引擎
class TunnelEngine:
    # 初始化 CDP 解析回调、全局配置、环形日志缓冲与三大默认命名空间
    def __init__(
        self,
        *,
        cfg: Settings | None = None,
        endpoint_resolver: Callable[[], str] | None = None,
        log_buffer: RingLogBuffer | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg or settings
        self._endpoint_resolver = endpoint_resolver or (
            lambda: resolve_cdp_endpoint(
                self.cfg.cdp_mode,
                self.cfg.cdp_endpoint,
                self.cfg.chrome_user_data_dir,
            )
        )
        self.log_buffer = log_buffer or RingLogBuffer(capacity=self.cfg.debug_log_capacity)
        self._monotonic = monotonic_fn

        self.started_at = time.time()
        self.cdp_mode: str = self.cfg.cdp_mode
        self.cdp_target: str | None = None

        self._pw: Any = None
        self._browser: Any = None
        self._connected = False
        self._ever_connected = False
        self._reconnect_count = 0
        self._connect_lock = asyncio.Lock()
        self._automation_pages: list[Any] = []

        self._pools: dict[str, NamespacePool] = _conn.build_builtin_namespaces(
            self.cfg, self.log_buffer, self._monotonic
        )

    # 获取或动态创建指定命名空间的隔离池
    def get_namespace(self, namespace: str) -> NamespacePool:
        name = namespace.strip().lower()
        if not name:
            raise ValueError("namespace 不能为空")
        pool = self._pools.get(name)
        if pool is None:
            pool = NamespacePool(
                policy=NamespacePolicy(
                    name=name,
                    default_url="about:blank",
                    max_tabs=4,
                    nav_timeout_ms=self.cfg.nav_timeout_ms,
                ),
                throttle=NamespaceThrottle(enabled=False, monotonic_fn=self._monotonic),
                log_buffer=self.log_buffer,
                monotonic_fn=self._monotonic,
            )
            self._pools[name] = pool
        return pool

    # 实时检查底层 Patchright CDP 连接是否存活
    @property
    def connected(self) -> bool:
        return self._is_browser_connected()

    def _is_browser_connected(self) -> bool:
        return _conn.is_browser_connected(self._connected, self._browser)

    async def _detach_without_closing_browser(self, *, close_owned_tabs: bool) -> None:
        await _conn.detach_without_closing_browser(self, close_owned_tabs=close_owned_tabs)

    async def connect(self, *, is_reconnect: bool = False) -> None:
        await _conn.connect_cdp(
            self, is_reconnect=is_reconnect, playwright_loader=_load_async_playwright
        )

    # 确保 CDP 连接可用；中途断开时自动重连
    async def ensure_connected(self) -> Any:
        if self._is_browser_connected():
            return self._browser
        if not self._ever_connected:
            raise RuntimeError("TunnelEngine 尚未连接 Chrome CDP，请先调用 connect()")
        msg = "检测到 Chrome CDP 连接已断开，尝试自动重连..."
        logger.warning(msg)
        self.log_buffer.record(msg, level="WARNING", source="cdp")
        await self.connect(is_reconnect=True)
        if not self._is_browser_connected():
            raise RuntimeError("Chrome CDP 自动重连失败")
        return self._browser

    def _make_page_factory(self, pool: NamespacePool):
        return _conn.make_page_factory(self, pool)

    # 获取当前默认 BrowserContext
    async def get_default_context(self) -> Any:
        browser = await self.ensure_connected()
        contexts = getattr(browser, "contexts", None) or []
        if not contexts:
            raise RuntimeError("已连接 Chrome CDP，但未发现任何可用 BrowserContext")
        return contexts[0]

    async def ensure_tab(self, **kwargs: Any) -> dict[str, Any]:
        return await _prims.ensure_tab(self, **kwargs)

    async def release_tab(self, **kwargs: Any) -> dict[str, Any]:
        return await _prims.release_tab(self, **kwargs)

    async def refresh_tab(self, **kwargs: Any) -> dict[str, Any]:
        return await _prims.refresh_tab(self, **kwargs)

    async def eval_on_page(self, **kwargs: Any) -> dict[str, Any]:
        return await _prims.eval_on_page(self, **kwargs)

    async def fetch_on_page(self, **kwargs: Any) -> dict[str, Any]:
        return await _prims.fetch_on_page(self, **kwargs)

    async def get_cookies(self, **kwargs: Any) -> dict[str, Any]:
        return await _prims.get_cookies(self, **kwargs)

    async def interact_on_page(self, **kwargs: Any) -> dict[str, Any]:
        return await _actions.interact_on_page(self, **kwargs)

    async def probe_origin(self, *, url: str, namespace: str = "debug") -> dict[str, Any]:
        return await _prims.probe_origin(self, url=url, namespace=namespace)

    @staticmethod
    def _resolve_action_locator(
        page: Any, action: dict[str, Any], *, default_first: bool = True
    ) -> Any:
        return resolve_action_locator(page, action, default_first=default_first)

    @staticmethod
    def _resolve_safe_download_path(save_as: str, allowed_root: Path) -> Path:
        return resolve_safe_download_path(save_as, allowed_root)

    # 仅关闭指定命名空间的自建标签页
    async def close_namespace_tabs(self, namespace: str) -> int:
        pool = self.get_namespace(namespace)
        async with pool.lock:
            ctx = await self.get_default_context() if self.connected else None
            return await pool.close_all_unlocked(ctx=ctx)

    # 幂等关闭指定或全部命名空间下由本隧道开启的自建标签页（绝不触碰用户原有 Chrome 标签页）
    async def close_owned_tabs(self, namespaces: list[str] | None = None) -> dict[str, int]:
        ctx: Any | None = None
        if self._is_browser_connected():
            with suppress(Exception):
                contexts = getattr(self._browser, "contexts", None) or []
                ctx = contexts[0] if contexts else None

        if namespaces is None:
            target_items = list(self._pools.items())
        else:
            seen: set[str] = set()
            target_items = []
            for raw in namespaces:
                key = str(raw).strip().lower()
                if not key or key in seen or key not in self._pools:
                    continue
                seen.add(key)
                target_items.append((key, self._pools[key]))

        closed: dict[str, int] = {}
        for name, pool in target_items:
            if ctx is None:
                pool.clear_state_only()
                closed[name] = 0
                continue
            try:
                async with asyncio.timeout(3.0):
                    async with pool.lock:
                        closed[name] = await pool.close_all_unlocked(ctx=ctx)
            except Exception:
                closed[name] = await pool.close_all_unlocked(ctx=ctx)
        return closed

    # 显式复位指定命名空间的防踢熔断器
    async def reset_namespace_breaker(self, namespace: str) -> dict[str, Any]:
        pool = self.get_namespace(namespace)
        async with pool.lock:
            pool.reset_kick_breaker()
            return {
                "ok": True,
                "namespace": pool.policy.name,
                "circuit_breaker": pool.debug_snapshot()["circuit_breaker"],
            }

    # 列出所有命名空间（或指定命名空间）下的自建标签页清单
    def list_tabs(self, *, namespace: str | None = None) -> list[dict[str, Any]]:
        now = self._monotonic()
        items: list[dict[str, Any]] = []
        target_pools = (
            [self._pools[namespace.lower()]]
            if namespace and namespace.lower() in self._pools
            else ([] if namespace else list(self._pools.values()))
        )
        for pool in target_pools:
            for entry in pool.tabs.values():
                row = entry.summary(now)
                row["namespace"] = pool.policy.name
                items.append(row)
        return items

    # 输出健康探活摘要
    def health_summary(self) -> dict[str, Any]:
        namespaces_brief = {
            name: {
                "active_tabs": len(pool.tabs),
                "idle_pool": len(pool.idle_pool),
                "busy": pool.lock.locked(),
                "kick_breaker_tripped": pool.kick_breaker_tripped,
                "cooldown_remaining_s": pool.throttle.cooldown_remaining_s(),
            }
            for name, pool in self._pools.items()
        }
        return {
            "status": "ok" if self.connected else "degraded",
            "service": "chrome-cdp-tunnel",
            "engine": "patchright",
            "cdp_connected": self.connected,
            "cdp_mode": self.cdp_mode,
            "cdp_target_summary": summarize_cdp_target(self.cdp_target),
            "reconnect_count": self._reconnect_count,
            "uptime_s": int(max(0.0, time.time() - self.started_at)),
            "namespaces": namespaces_brief,
        }

    # 输出完整统一调试诊断快照
    def debug_overview(self, *, error_limit: int = 30) -> dict[str, Any]:
        return {
            "service": "chrome-cdp-tunnel",
            "engine": "patchright",
            "cdp_connected": self.connected,
            "cdp_mode": self.cdp_mode,
            "cdp_target_summary": summarize_cdp_target(self.cdp_target),
            "reconnect_count": self._reconnect_count,
            "uptime_s": int(max(0.0, time.time() - self.started_at)),
            "namespaces": {name: pool.debug_snapshot() for name, pool in self._pools.items()},
            "recent_errors": self.log_buffer.recent(limit=error_limit),
        }

    # 优雅退出底座：仅关闭本底座自建的所有命名空间标签页并停止 Patchright，绝不关闭用户 Chrome
    async def close(self) -> None:
        self._ever_connected = False
        await self._detach_without_closing_browser(close_owned_tabs=True)


__all__ = ["FORBIDDEN_FETCH_HEADERS", "PAGE_FETCH_JS", "TabEntry", "TunnelEngine", "eval_in_world"]
