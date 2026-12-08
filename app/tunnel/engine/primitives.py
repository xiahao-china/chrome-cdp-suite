# 通用隧道原语：页签管理与 JS 评估（网络原语委托 primitives_net 并兼容重导出）。

from __future__ import annotations

import asyncio
import time
from typing import Any

from app.tunnel.engine.primitives_net import (
    FORBIDDEN_FETCH_HEADERS,
    PAGE_FETCH_JS,
    fetch_on_page,
    get_cookies,
    probe_origin,
    redact_cookie,
)


# 在指定执行上下文评估 JS（Patchright 默认 isolated_context=True；访问页面全局对象时传 False）
async def eval_in_world(
    page: Any,
    expression: str,
    arg: Any = None,
    *,
    isolated_context: bool = True,
) -> Any:
    if isolated_context:
        return (
            await page.evaluate(expression, arg)
            if arg is not None
            else await page.evaluate(expression)
        )
    try:
        return await page.evaluate(expression, arg, isolated_context=False)
    except TypeError:
        return (
            await page.evaluate(expression, arg)
            if arg is not None
            else await page.evaluate(expression)
        )


# 按命名空间 + session_key 确保自建标签页存在
async def ensure_tab(
    engine: Any,
    *,
    namespace: str,
    session_key: str = "default",
    url: str | None = None,
    wait_until: str = "domcontentloaded",
    wait_selector: str | None = None,
    timeout_ms: int | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    pool = engine.get_namespace(namespace)
    async with pool.lock:
        ctx = await engine.get_default_context()
        entry, created = await pool.ensure_tab_unlocked(
            ctx,
            session_key=session_key,
            url=url,
            wait_until=wait_until,
            wait_selector=wait_selector,
            timeout_ms=timeout_ms,
            force_refresh=force_refresh,
            count_request=False,
            page_factory=engine._make_page_factory(pool),
        )
        info = entry.summary(engine._monotonic())
        info["created"] = created
        info["namespace"] = pool.policy.name
        return info


# 释放指定命名空间的自建标签页
async def release_tab(
    engine: Any,
    *,
    namespace: str,
    session_key: str = "default",
    close: bool = False,
) -> dict[str, Any]:
    pool = engine.get_namespace(namespace)
    async with pool.lock:
        ctx = await engine.get_default_context() if engine.connected else None
        released = await pool.release_tab_unlocked(ctx, session_key=session_key, close=close)
        return {
            "ok": True,
            "namespace": pool.policy.name,
            "session_key": session_key,
            "released": released,
            "closed": close,
        }


# 强制刷新指定命名空间标签页（或清空全部页签）
async def refresh_tab(
    engine: Any,
    *,
    namespace: str,
    session_key: str | None = None,
    url: str | None = None,
    reset_breaker: bool = False,
) -> dict[str, Any]:
    pool = engine.get_namespace(namespace)
    async with pool.lock:
        if reset_breaker:
            pool.reset_kick_breaker()
        ctx = await engine.get_default_context()
        if session_key is None:
            closed_tabs = await pool.close_all_unlocked(ctx=ctx)
            return {
                "ok": True,
                "namespace": pool.policy.name,
                "closed_tabs": closed_tabs,
                "breaker_reset": reset_breaker,
            }
        entry, created = await pool.ensure_tab_unlocked(
            ctx,
            session_key=session_key,
            url=url,
            force_refresh=True,
            count_request=False,
            page_factory=engine._make_page_factory(pool),
        )
        info = entry.summary(engine._monotonic())
        info["ok"] = True
        info["created"] = created
        info["namespace"] = pool.policy.name
        info["breaker_reset"] = reset_breaker
        return info


# 在指定命名空间+页签执行 JS 表达式/异步函数
async def eval_on_page(
    engine: Any,
    *,
    namespace: str,
    expression: str,
    arg: Any = None,
    session_key: str = "default",
    url: str | None = None,
    timeout_ms: int = 20000,
    is_sensitive: bool = False,
    skip_pace: bool = False,
    isolated_context: bool = True,
) -> dict[str, Any]:
    pool = engine.get_namespace(namespace)
    started = time.time()
    async with pool.lock:
        ctx = await engine.get_default_context()
        entry, created = await pool.ensure_tab_unlocked(
            ctx,
            session_key=session_key,
            url=url,
            count_request=True,
            page_factory=engine._make_page_factory(pool),
        )
        if not skip_pace:
            await pool.throttle.wait_before_request(is_sensitive=is_sensitive)
        coro = eval_in_world(
            entry.page, expression, arg, isolated_context=isolated_context
        )
        result = await asyncio.wait_for(coro, timeout=max(1.0, timeout_ms / 1000.0 + 3.0))
        return {
            "ok": True,
            "namespace": pool.policy.name,
            "session_key": session_key,
            "created": created,
            "url": str(getattr(entry.page, "url", "") or ""),
            "result": result,
            "elapsed_ms": int((time.time() - started) * 1000),
        }


__all__ = [
    "FORBIDDEN_FETCH_HEADERS",
    "PAGE_FETCH_JS",
    "ensure_tab",
    "eval_in_world",
    "eval_on_page",
    "fetch_on_page",
    "get_cookies",
    "probe_origin",
    "redact_cookie",
    "refresh_tab",
    "release_tab",
]
