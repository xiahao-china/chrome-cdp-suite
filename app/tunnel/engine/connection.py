# CDP 连接、断线重连、当前窗口标签页工厂与内置命名空间策略装配模块。

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from app.core.config import Settings
from app.core.log_buffer import RingLogBuffer
from app.tunnel.engine.download import reset_cdp_download_behavior
from app.tunnel.engine.namespaces import NamespacePolicy, NamespacePool
from app.tunnel.engine.throttle import NamespaceThrottle


# 注册 gemini / taobao / boss 三个内置命名空间策略
def build_builtin_namespaces(
    cfg: Settings,
    log_buffer: RingLogBuffer,
    monotonic_fn: Callable[[], float],
) -> dict[str, NamespacePool]:
    pools: dict[str, NamespacePool] = {}
    pools["gemini"] = NamespacePool(
        policy=NamespacePolicy(
            name="gemini",
            default_url=cfg.gemini_url,
            max_tabs=cfg.gemini_max_active_tabs,
            max_idle_pool=cfg.gemini_max_idle_pool,
            max_requests=0,
            max_age_s=0.0,
            allowed_host_suffixes=("gemini.google.com",),
            kick_breaker_enabled=False,
            nav_timeout_ms=cfg.nav_timeout_ms,
            reset_url_on_recycle=cfg.gemini_url,
            separate_window=cfg.dedicated_window_enabled,
        ),
        throttle=NamespaceThrottle(enabled=False, monotonic_fn=monotonic_fn),
        log_buffer=log_buffer,
        monotonic_fn=monotonic_fn,
    )

    pools["taobao"] = NamespacePool(
        policy=NamespacePolicy(
            name="taobao",
            default_url="https://www.taobao.com/",
            max_tabs=cfg.taobao_max_tabs,
            max_idle_pool=0,
            max_requests=cfg.taobao_worker_max_requests,
            max_age_s=cfg.taobao_worker_max_age_s,
            allowed_host_suffixes=(),
            kick_breaker_enabled=False,
            nav_timeout_ms=cfg.nav_timeout_ms,
            separate_window=cfg.dedicated_window_enabled,
        ),
        throttle=NamespaceThrottle(
            enabled=True,
            delay_min=cfg.taobao_pace_min,
            delay_max=cfg.taobao_pace_min + cfg.taobao_pace_jitter,
            sensitive_delay_min=cfg.taobao_pace_min_sensitive,
            sensitive_delay_max=(
                cfg.taobao_pace_min_sensitive + cfg.taobao_pace_jitter_sensitive
            ),
            cooldown_min_reqs=cfg.taobao_cooldown_min_reqs,
            cooldown_max_reqs=cfg.taobao_cooldown_max_reqs,
            cooldown_min_s=cfg.taobao_cooldown_min_s,
            cooldown_max_s=cfg.taobao_cooldown_max_s,
            monotonic_fn=monotonic_fn,
        ),
        log_buffer=log_buffer,
        monotonic_fn=monotonic_fn,
    )

    pools["boss"] = NamespacePool(
        policy=NamespacePolicy(
            name="boss",
            default_url=cfg.boss_home_url,
            max_tabs=1,
            max_idle_pool=0,
            max_requests=cfg.boss_worker_max_requests,
            max_age_s=cfg.boss_worker_max_age_minutes * 60.0,
            allowed_host_suffixes=("zhipin.com",),
            kick_breaker_enabled=True,
            max_unexpected_kicks=cfg.boss_max_unexpected_kicks,
            kick_window_seconds=cfg.boss_kick_window_seconds,
            nav_timeout_ms=cfg.nav_timeout_ms,
            separate_window=cfg.dedicated_window_enabled,
        ),
        throttle=NamespaceThrottle(
            enabled=True,
            delay_min=cfg.boss_pace_min,
            delay_max=cfg.boss_pace_max,
            sensitive_delay_min=cfg.boss_pace_min,
            sensitive_delay_max=cfg.boss_pace_max,
            cooldown_min_reqs=cfg.boss_cooldown_min_reqs,
            cooldown_max_reqs=cfg.boss_cooldown_max_reqs,
            cooldown_min_s=cfg.boss_cooldown_min_s,
            cooldown_max_s=cfg.boss_cooldown_max_s,
            monotonic_fn=monotonic_fn,
        ),
        log_buffer=log_buffer,
        monotonic_fn=monotonic_fn,
    )
    return pools


# 综合本地标志位与底层 Browser 对象探测 CDP 是否连通
def is_browser_connected(connected_flag: bool, browser: Any) -> bool:
    if not connected_flag or browser is None:
        return False
    is_conn = getattr(browser, "is_connected", None)
    if callable(is_conn):
        try:
            return bool(is_conn())
        except Exception:
            return False
    return not getattr(browser, "closed", False)


# 清理失效连接状态与 Patchright driver；绝不调用 browser.close() 以免关闭用户 Chrome
async def detach_without_closing_browser(engine: Any, *, close_owned_tabs: bool) -> None:
    if close_owned_tabs:
        if getattr(engine, "_cdp_download_behavior_touched", False):
            with suppress(Exception):
                await reset_cdp_download_behavior(engine._browser)
        with suppress(Exception):
            await engine.close_owned_tabs()
    else:
        for pool in engine._pools.values():
            pool.clear_state_only()

    engine._automation_pages.clear()
    engine._browser = None
    engine._connected = False
    engine._cdp_download_behavior_touched = False
    pw, engine._pw = engine._pw, None
    if pw is not None:
        with suppress(Exception):
            await pw.stop()


# 通过 Patchright connect_over_cdp 建立持久连接（支持首次连接与断线重连）
async def connect_cdp(
    engine: Any,
    *,
    is_reconnect: bool = False,
    playwright_loader: Callable[[], Callable[[], Any]],
) -> None:
    async with engine._connect_lock:
        if engine._is_browser_connected():
            return
        if engine._browser is not None or engine._pw is not None:
            await detach_without_closing_browser(engine, close_owned_tabs=False)

        async_pw_factory = playwright_loader()
        target = engine._endpoint_resolver()
        timeout_ms = (
            engine.cfg.cdp_reconnect_timeout_ms
            if is_reconnect
            else engine.cfg.cdp_connect_timeout_ms
        )
        pw = await async_pw_factory().start()
        used_no_defaults = False
        try:
            # 显式开启 no_defaults=True：禁止 Patchright 附着日常 Chrome 时发送
            # Browser.setDownloadBehavior(allowAndName) 接管默认 DownloadManagerDelegate，
            # 避免 OpenDownload / ShowDownloadInShell 无法转发导致打开下载或查看文件夹无响应。
            try:
                browser = await pw.chromium.connect_over_cdp(
                    target, timeout=timeout_ms, no_defaults=True
                )
                used_no_defaults = True
            except TypeError:
                browser = await pw.chromium.connect_over_cdp(target, timeout=timeout_ms)
            contexts = getattr(browser, "contexts", None) or []
            if not contexts:
                raise RuntimeError("已连接 Chrome CDP，但未发现任何可用 BrowserContext")
        except Exception as exc:
            engine.log_buffer.record(
                f"CDP 连接失败 ({engine.cfg.cdp_mode}): {exc}",
                level="ERROR",
                source="cdp",
            )
            with suppress(Exception):
                await pw.stop()
            raise

        engine.cdp_mode = engine.cfg.cdp_mode
        engine.cdp_target = target
        engine._pw = pw
        engine._browser = browser
        engine._connected = True
        engine._cdp_download_behavior_touched = not used_no_defaults
        if engine._ever_connected and is_reconnect:
            engine._reconnect_count += 1
        engine._ever_connected = True
        # 仅当旧版驱动不支持 no_defaults 被动触发了 allowAndName 时，才兜底重置为 default
        if not used_no_defaults:
            with suppress(Exception):
                await reset_cdp_download_behavior(browser)


# 在当前已打开的 Chrome 窗口中后台静默创建新标签页（不抢焦点、不新建独立窗口）
def make_page_factory(engine: Any, pool: NamespacePool):
    # 通过 CDP background=True 在当前窗口后台新建标签页，并开启页面级虚拟焦点防节流
    async def _factory(ctx: Any) -> Any:
        engine._automation_pages = [
            p for p in engine._automation_pages if not getattr(p, "is_closed", lambda: True)()
        ]
        page: Any = None
        if (
            not engine.cfg.ui_bring_to_front
            and engine._browser is not None
            and hasattr(engine._browser, "new_browser_cdp_session")
        ):
            cdp = None
            try:
                before_ids = {id(p) for p in getattr(ctx, "pages", [])}
                cdp = await engine._browser.new_browser_cdp_session()
                res = await cdp.send(
                    "Target.createTarget",
                    {"url": "about:blank", "background": True},
                )
                if isinstance(res, dict) and res.get("targetId"):
                    deadline = time.monotonic() + 2.5
                    while time.monotonic() < deadline:
                        for cand in getattr(ctx, "pages", []):
                            if id(cand) not in before_ids:
                                page = cand
                                break
                        if page is not None:
                            break
                        await asyncio.sleep(0.05)
            except Exception:
                page = None
            finally:
                if cdp is not None:
                    with suppress(Exception):
                        await cdp.detach()

        if page is None:
            page = await ctx.new_page()

        # 开启页面级虚拟焦点（不抢占真实窗口/标签页），防止 Chrome 对后台标签页做渲染节流
        if not engine.cfg.ui_bring_to_front and hasattr(ctx, "new_cdp_session"):
            page_cdp = None
            try:
                page_cdp = await ctx.new_cdp_session(page)
                await page_cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
            except Exception:
                pass
            finally:
                if page_cdp is not None:
                    with suppress(Exception):
                        await page_cdp.detach()

        engine._automation_pages.append(page)
        if engine.cfg.ui_bring_to_front and hasattr(page, "bring_to_front"):
            with suppress(Exception):
                await page.bring_to_front()
        return page

    return _factory
