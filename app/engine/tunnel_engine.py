# 持久化 Chrome CDP 隧道核心引擎（唯一持锁 Chrome active_port/endpoint 的常驻底座）：
# 核心特性：
# 1. 统一使用 patchright>=1.45（延迟导入便于离线单测 monkeypatch），规避标准 Playwright 的
#    Runtime.enable 注入，同时兼容 BOSS 直聘（不跳 about:blank）、淘宝与 Gemini Web
# 2. 唯一与 Chrome 建立并维持 CDP 长连接；检测断线自动重连；优雅退出时只清理自建标签页，
#    绝不调用 browser.close() 关闭用户日常 Chrome
# 3. 预置 gemini / taobao / boss 三大命名空间策略，并允许按需动态创建任意自定义命名空间；
#    所有命名空间共享同一底层 CDP 连接，但拥有完全独立的互斥锁、标签页池与限速/换血/熔断状态

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from app.core.config import Settings, settings
from app.core.log_buffer import RingLogBuffer
from app.engine.cdp import resolve_cdp_endpoint, summarize_cdp_target
from app.engine.download import (
    ScopedCdpDownloadSession,
    reset_cdp_download_behavior,
    save_download_resiliently,
)
from app.engine.namespaces import (
    NamespacePolicy,
    NamespacePool,
    TabEntry,
    safe_close_page,
)
from app.engine.throttle import NamespaceThrottle

logger = logging.getLogger(__name__)

# 同域 fetch 代理内置脚本：返回 status、headers、finalUrl 与完整原始字节 base64（兼容 WOFF1/GBK）
PAGE_FETCH_JS = r"""
async ({url, method, headers, body, omitCreds}) => {
  const opt = {
    method: method || 'GET',
    headers: headers || {},
    credentials: omitCreds ? 'omit' : 'include',
  };
  if (body != null && String(opt.method).toUpperCase() !== 'GET') {
    opt.body = body;
  }
  try {
    const resp = await fetch(url, opt);
    const hdrs = {};
    resp.headers.forEach((v, k) => { hdrs[k] = v; });
    const buf = await resp.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let bin = '';
    for (let i = 0; i < bytes.length; i += 8192) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
    }
    const bodyB64 = btoa(bin);
    return {
      ok: true,
      status: resp.status,
      headers: hdrs,
      bodyB64,
      finalUrl: resp.url || url,
    };
  } catch (e) {
    return { ok: false, status: 0, error: String(e) };
  }
}
"""

# 浏览器禁止 JS 覆盖的受限 HTTP 请求头集合
FORBIDDEN_FETCH_HEADERS = frozenset(
    {
        "cookie",
        "host",
        "user-agent",
        "referer",
        "origin",
        "content-length",
        "connection",
        "x-tb-fetch-mode",
    }
)


# 延迟加载 patchright 的 async_playwright 工厂（便于离线单测 monkeypatch 与加速启动）
def _load_async_playwright() -> Callable[[], Any]:
    from patchright.async_api import async_playwright

    return async_playwright


# 对 Cookie 值做脱敏摘要（仅返回长度与前 8 位 SHA-256 哈希，不暴露明文凭据）
def _redact_cookie(cookie: dict[str, Any], *, include_value: bool) -> dict[str, Any]:
    val = str(cookie.get("value") or "")
    digest = hashlib.sha256(val.encode("utf-8")).hexdigest()[:8] if val else ""
    item: dict[str, Any] = {
        "name": str(cookie.get("name") or ""),
        "domain": str(cookie.get("domain") or ""),
        "path": str(cookie.get("path") or "/"),
        "httpOnly": bool(cookie.get("httpOnly", False)),
        "secure": bool(cookie.get("secure", False)),
        "present": bool(val),
        "value_len": len(val),
        "sha256_prefix": digest,
    }
    if include_value:
        item["value"] = val
    return item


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

        # 按命名空间隔离的池映射
        self._pools: dict[str, NamespacePool] = {}
        self._init_builtin_namespaces()

    # 注册 gemini / taobao / boss 三个内置命名空间策略
    def _init_builtin_namespaces(self) -> None:
        self._pools["gemini"] = NamespacePool(
            policy=NamespacePolicy(
                name="gemini",
                default_url=self.cfg.gemini_url,
                max_tabs=self.cfg.gemini_max_active_tabs,
                max_idle_pool=self.cfg.gemini_max_idle_pool,
                max_requests=0,
                max_age_s=0.0,
                allowed_host_suffixes=("gemini.google.com",),
                kick_breaker_enabled=False,
                nav_timeout_ms=self.cfg.nav_timeout_ms,
                reset_url_on_recycle=self.cfg.gemini_url,
                separate_window=self.cfg.dedicated_window_enabled,
            ),
            throttle=NamespaceThrottle(enabled=False, monotonic_fn=self._monotonic),
            log_buffer=self.log_buffer,
            monotonic_fn=self._monotonic,
        )

        self._pools["taobao"] = NamespacePool(
            policy=NamespacePolicy(
                name="taobao",
                default_url="https://www.taobao.com/",
                max_tabs=self.cfg.taobao_max_tabs,
                max_idle_pool=0,
                max_requests=self.cfg.taobao_worker_max_requests,
                max_age_s=self.cfg.taobao_worker_max_age_s,
                allowed_host_suffixes=(),
                kick_breaker_enabled=False,
                nav_timeout_ms=self.cfg.nav_timeout_ms,
                separate_window=self.cfg.dedicated_window_enabled,
            ),
            throttle=NamespaceThrottle(
                enabled=True,
                delay_min=self.cfg.taobao_pace_min,
                delay_max=self.cfg.taobao_pace_min + self.cfg.taobao_pace_jitter,
                sensitive_delay_min=self.cfg.taobao_pace_min_sensitive,
                sensitive_delay_max=(
                    self.cfg.taobao_pace_min_sensitive + self.cfg.taobao_pace_jitter_sensitive
                ),
                cooldown_min_reqs=self.cfg.taobao_cooldown_min_reqs,
                cooldown_max_reqs=self.cfg.taobao_cooldown_max_reqs,
                cooldown_min_s=self.cfg.taobao_cooldown_min_s,
                cooldown_max_s=self.cfg.taobao_cooldown_max_s,
                monotonic_fn=self._monotonic,
            ),
            log_buffer=self.log_buffer,
            monotonic_fn=self._monotonic,
        )

        self._pools["boss"] = NamespacePool(
            policy=NamespacePolicy(
                name="boss",
                default_url=self.cfg.boss_home_url,
                max_tabs=1,
                max_idle_pool=0,
                max_requests=self.cfg.boss_worker_max_requests,
                max_age_s=self.cfg.boss_worker_max_age_minutes * 60.0,
                allowed_host_suffixes=("zhipin.com",),
                kick_breaker_enabled=True,
                max_unexpected_kicks=self.cfg.boss_max_unexpected_kicks,
                kick_window_seconds=self.cfg.boss_kick_window_seconds,
                nav_timeout_ms=self.cfg.nav_timeout_ms,
                separate_window=self.cfg.dedicated_window_enabled,
            ),
            throttle=NamespaceThrottle(
                enabled=True,
                delay_min=self.cfg.boss_pace_min,
                delay_max=self.cfg.boss_pace_max,
                sensitive_delay_min=self.cfg.boss_pace_min,
                sensitive_delay_max=self.cfg.boss_pace_max,
                cooldown_min_reqs=self.cfg.boss_cooldown_min_reqs,
                cooldown_max_reqs=self.cfg.boss_cooldown_max_reqs,
                cooldown_min_s=self.cfg.boss_cooldown_min_s,
                cooldown_max_s=self.cfg.boss_cooldown_max_s,
                monotonic_fn=self._monotonic,
            ),
            log_buffer=self.log_buffer,
            monotonic_fn=self._monotonic,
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

    # 综合本地标志位与底层 Browser 对象探测 CDP 是否连通
    def _is_browser_connected(self) -> bool:
        if not self._connected or self._browser is None:
            return False
        is_conn = getattr(self._browser, "is_connected", None)
        if callable(is_conn):
            try:
                return bool(is_conn())
            except Exception:
                return False
        return not getattr(self._browser, "closed", False)

    # 清理失效连接状态与 Patchright driver；绝不调用 browser.close() 以免关闭用户 Chrome
    async def _detach_without_closing_browser(self, *, close_owned_tabs: bool) -> None:
        if close_owned_tabs:
            with suppress(Exception):
                await reset_cdp_download_behavior(self._browser)
            with suppress(Exception):
                await self.close_owned_tabs()
        else:
            for pool in self._pools.values():
                pool.clear_state_only()

        self._automation_pages.clear()
        self._browser = None
        self._connected = False
        pw, self._pw = self._pw, None
        if pw is not None:
            with suppress(Exception):
                await pw.stop()

    # 通过 Patchright connect_over_cdp 建立持久连接（支持首次连接与断线重连）
    async def connect(self, *, is_reconnect: bool = False) -> None:
        async with self._connect_lock:
            if self._is_browser_connected():
                return
            if self._browser is not None or self._pw is not None:
                await self._detach_without_closing_browser(close_owned_tabs=False)

            async_pw_factory = _load_async_playwright()
            target = self._endpoint_resolver()
            timeout_ms = (
                self.cfg.cdp_reconnect_timeout_ms
                if is_reconnect
                else self.cfg.cdp_connect_timeout_ms
            )
            pw = await async_pw_factory().start()
            try:
                browser = await pw.chromium.connect_over_cdp(target, timeout=timeout_ms)
                contexts = getattr(browser, "contexts", None) or []
                if not contexts:
                    raise RuntimeError("已连接 Chrome CDP，但未发现任何可用 BrowserContext")
            except Exception as exc:
                self.log_buffer.record(
                    f"CDP 连接失败 ({self.cfg.cdp_mode}): {exc}",
                    level="ERROR",
                    source="cdp",
                )
                with suppress(Exception):
                    await pw.stop()
                raise

            self.cdp_mode = self.cfg.cdp_mode
            self.cdp_target = target
            self._pw = pw
            self._browser = browser
            self._connected = True
            if self._ever_connected and is_reconnect:
                self._reconnect_count += 1
            self._ever_connected = True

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

    # 为启用独立窗口监督的命名空间构造或复用同一自动化 Chrome 窗口内的标签页
    def _make_page_factory(self, pool: NamespacePool):
        if not pool.policy.separate_window or not self.cfg.dedicated_window_enabled:
            return None

        async def _factory(ctx: Any) -> Any:
            self._automation_pages = [
                p for p in self._automation_pages if not getattr(p, "is_closed", lambda: True)()
            ]
            page: Any = None
            if self._automation_pages:
                anchor = self._automation_pages[-1]
                if hasattr(anchor, "bring_to_front"):
                    with suppress(Exception):
                        await anchor.bring_to_front()
                page = await ctx.new_page()
            elif self._browser is not None and hasattr(self._browser, "new_browser_cdp_session"):
                cdp = None
                try:
                    before_ids = {id(p) for p in getattr(ctx, "pages", [])}
                    cdp = await self._browser.new_browser_cdp_session()
                    target_res = await cdp.send(
                        "Target.createTarget", {"url": "about:blank", "newWindow": True}
                    )
                    if isinstance(target_res, dict) and target_res.get("targetId"):
                        deadline = time.monotonic() + 2.5
                        while time.monotonic() < deadline:
                            for cand in getattr(ctx, "pages", []):
                                if id(cand) not in before_ids:
                                    page = cand
                                    break
                            if page is not None:
                                break
                            await asyncio.sleep(0.05)
                except Exception as exc:
                    logger.debug(
                        "通过 Target.createTarget 新建独立监督窗口失败，回退 new_page: %s", exc
                    )
                finally:
                    if cdp is not None:
                        with suppress(Exception):
                            await cdp.detach()

            if page is None:
                page = await ctx.new_page()

            self._automation_pages.append(page)
            if self.cfg.ui_bring_to_front and hasattr(page, "bring_to_front"):
                with suppress(Exception):
                    await page.bring_to_front()
            return page

        return _factory

    # 获取当前默认 BrowserContext
    async def get_default_context(self) -> Any:
        browser = await self.ensure_connected()
        contexts = getattr(browser, "contexts", None) or []
        if not contexts:
            raise RuntimeError("已连接 Chrome CDP，但未发现任何可用 BrowserContext")
        return contexts[0]

    # ── 通用原语 1：按命名空间 + session_key 确保自建标签页存在 ──
    async def ensure_tab(
        self,
        *,
        namespace: str,
        session_key: str = "default",
        url: str | None = None,
        wait_until: str = "domcontentloaded",
        wait_selector: str | None = None,
        timeout_ms: int | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        pool = self.get_namespace(namespace)
        async with pool.lock:
            ctx = await self.get_default_context()
            entry, created = await pool.ensure_tab_unlocked(
                ctx,
                session_key=session_key,
                url=url,
                wait_until=wait_until,
                wait_selector=wait_selector,
                timeout_ms=timeout_ms,
                force_refresh=force_refresh,
                count_request=False,
                page_factory=self._make_page_factory(pool),
            )
            info = entry.summary(self._monotonic())
            info["created"] = created
            info["namespace"] = pool.policy.name
            return info

    # ── 通用原语 2：释放指定命名空间的自建标签页 ──
    async def release_tab(
        self,
        *,
        namespace: str,
        session_key: str = "default",
        close: bool = False,
    ) -> dict[str, Any]:
        pool = self.get_namespace(namespace)
        async with pool.lock:
            ctx = await self.get_default_context() if self.connected else None
            released = await pool.release_tab_unlocked(
                ctx,
                session_key=session_key,
                close=close,
            )
            return {
                "ok": True,
                "namespace": pool.policy.name,
                "session_key": session_key,
                "released": released,
                "closed": close,
            }

    # ── 通用原语 3：强制刷新指定命名空间标签页（或清空全部页签） ──
    async def refresh_tab(
        self,
        *,
        namespace: str,
        session_key: str | None = None,
        url: str | None = None,
        reset_breaker: bool = False,
    ) -> dict[str, Any]:
        pool = self.get_namespace(namespace)
        async with pool.lock:
            if reset_breaker:
                pool.reset_kick_breaker()
            ctx = await self.get_default_context()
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
                page_factory=self._make_page_factory(pool),
            )
            info = entry.summary(self._monotonic())
            info["ok"] = True
            info["created"] = created
            info["namespace"] = pool.policy.name
            info["breaker_reset"] = reset_breaker
            return info

    # ── 通用原语 4：在指定命名空间+页签执行 JS 表达式/异步函数 ──
    async def eval_on_page(
        self,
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
        pool = self.get_namespace(namespace)
        started = time.time()
        async with pool.lock:
            ctx = await self.get_default_context()
            entry, created = await pool.ensure_tab_unlocked(
                ctx,
                session_key=session_key,
                url=url,
                count_request=True,
                page_factory=self._make_page_factory(pool),
            )
            if not skip_pace:
                await pool.throttle.wait_before_request(is_sensitive=is_sensitive)
            coro = eval_in_world(
                entry.page,
                expression,
                arg,
                isolated_context=isolated_context,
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

    # ── 通用原语 5：在指定命名空间执行同域 xhr fetch 或临时 page 导航 ──
    async def fetch_on_page(
        self,
        *,
        namespace: str,
        url: str,
        mode: str = "xhr",
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: str | None = None,
        session_key: str | None = None,
        seed_url: str | None = None,
        timeout_ms: int = 20000,
        omit_credentials: bool = False,
        is_sensitive: bool = False,
        skip_pace: bool = False,
    ) -> dict[str, Any]:
        pool = self.get_namespace(namespace)
        started = time.time()
        async with pool.lock:
            ctx = await self.get_default_context()
            if not skip_pace:
                await pool.throttle.wait_before_request(is_sensitive=is_sensitive)

            if mode == "page":
                # 临时页导航模式：不污染常驻 Worker 上下文
                page = await ctx.new_page()
                try:
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                    html = await page.content()
                    status = resp.status if resp else 0
                    return {
                        "ok": True,
                        "namespace": pool.policy.name,
                        "mode": "page",
                        "status": status,
                        "final_url": str(page.url or url),
                        "body_text": html,
                        "body_b64": None,
                        "headers": {},
                        "already_decoded": True,
                        "elapsed_ms": int((time.time() - started) * 1000),
                    }
                finally:
                    await safe_close_page(page, ctx=ctx)

            parts = urlsplit(url)
            origin = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else url
            target_key = session_key or origin
            target_seed = seed_url or (f"{origin}/" if origin.startswith("http") else url)
            entry, _ = await pool.ensure_tab_unlocked(
                ctx,
                session_key=target_key,
                url=target_seed,
                count_request=True,
                ignore_goto_error=(pool.policy.name == "taobao"),
            )
            safe_headers = {
                k: v
                for k, v in (headers or {}).items()
                if str(k).lower() not in FORBIDDEN_FETCH_HEADERS
            }
            eval_res = await asyncio.wait_for(
                entry.page.evaluate(
                    PAGE_FETCH_JS,
                    {
                        "url": url,
                        "method": method,
                        "headers": safe_headers,
                        "body": body,
                        "omitCreds": omit_credentials,
                    },
                ),
                timeout=max(1.0, timeout_ms / 1000.0 + 5.0),
            )
            if not isinstance(eval_res, dict) or not eval_res.get("ok"):
                err_msg = (
                    eval_res.get("error") if isinstance(eval_res, dict) else str(eval_res)[:300]
                )
                return {
                    "ok": False,
                    "namespace": pool.policy.name,
                    "mode": "xhr",
                    "status": 0,
                    "final_url": url,
                    "body_text": None,
                    "body_b64": None,
                    "headers": {},
                    "already_decoded": False,
                    "error_message": str(err_msg or "fetch failed"),
                    "elapsed_ms": int((time.time() - started) * 1000),
                }
            return {
                "ok": True,
                "namespace": pool.policy.name,
                "mode": "xhr",
                "status": int(eval_res.get("status", 0)),
                "final_url": str(eval_res.get("finalUrl") or url),
                "body_text": None,
                "body_b64": eval_res.get("bodyB64"),
                "headers": eval_res.get("headers") or {},
                "already_decoded": False,
                "elapsed_ms": int((time.time() - started) * 1000),
            }

    # ── 通用原语 6：读取指定域名 Cookie（默认脱敏摘要，按需返回原值） ──
    async def get_cookies(
        self,
        *,
        namespace: str = "default",
        urls: list[str] | None = None,
        names: list[str] | None = None,
        include_values: bool = False,
    ) -> dict[str, Any]:
        pool = self.get_namespace(namespace)
        async with pool.lock:
            ctx = await self.get_default_context()
            try:
                raw_cookies = await ctx.cookies(urls) if urls else await ctx.cookies()
            except TypeError:
                raw_cookies = await ctx.cookies()

            name_filter = set(names) if names else None
            items: list[dict[str, Any]] = []
            for cookie in raw_cookies or []:
                if not isinstance(cookie, dict):
                    continue
                cname = str(cookie.get("name") or "")
                if name_filter is not None and cname not in name_filter:
                    continue
                items.append(_redact_cookie(cookie, include_value=include_values))

            return {
                "ok": True,
                "namespace": pool.policy.name,
                "count": len(items),
                "include_values": include_values,
                "cookies": items,
            }

    # ── 通用原语 7：高层页面交互（供 Gemini / BOSS / 淘宝执行真实 UI 操作与响应捕获） ──
    async def interact_on_page(
        self,
        *,
        namespace: str,
        session_key: str = "default",
        url: str | None = None,
        actions: list[dict[str, Any]],
        allowed_download_root: Path,
        timeout_ms: int = 30000,
        capture_url_patterns: list[str] | None = None,
        bring_to_front: bool = False,
        is_sensitive: bool = False,
        skip_pace: bool = False,
    ) -> dict[str, Any]:
        pool = self.get_namespace(namespace)
        started = time.time()
        async with pool.lock:
            ctx = await self.get_default_context()
            entry, created = await pool.ensure_tab_unlocked(
                ctx,
                session_key=session_key,
                url=url,
                timeout_ms=timeout_ms,
                count_request=True,
                page_factory=self._make_page_factory(pool),
            )
            if not skip_pace:
                await pool.throttle.wait_before_request(is_sensitive=is_sensitive)

            page = entry.page
            want_front = bring_to_front or (
                pool.policy.separate_window and self.cfg.ui_bring_to_front
            )
            if want_front and hasattr(page, "bring_to_front"):
                with suppress(Exception):
                    await page.bring_to_front()

            results: list[dict[str, Any]] = []
            captured_responses: list[dict[str, Any]] = []
            pending_capture_tasks: list[asyncio.Task[Any]] = []
            patterns = [p for p in (capture_url_patterns or []) if p]

            def _on_response(resp: Any) -> None:
                if len(captured_responses) >= 20:
                    return
                resp_url = str(getattr(resp, "url", "") or "")
                if not any(pat in resp_url for pat in patterns):
                    return

                async def _collect() -> None:
                    with suppress(Exception):
                        status = int(getattr(resp, "status", 0) or 0)
                        item: dict[str, Any] = {"url": resp_url, "status": status}
                        body_text = await resp.text()
                        if body_text and len(body_text) <= 524_288:
                            try:
                                item["json"] = json.loads(body_text)
                            except Exception:
                                item["text"] = body_text[:4000]
                        elif body_text:
                            item["text"] = body_text[:4000]
                        if len(captured_responses) < 20:
                            captured_responses.append(item)

                pending_capture_tasks.append(asyncio.create_task(_collect()))

            listener_attached = False
            if patterns and hasattr(page, "on") and hasattr(page, "remove_listener"):
                page.on("response", _on_response)
                listener_attached = True

            try:
                for idx, action in enumerate(actions):
                    kind = str(action.get("type") or "").strip().lower()
                    selector = action.get("selector")
                    locator_chain = action.get("locator_chain")
                    act_timeout = int(action.get("timeout_ms") or timeout_ms)

                    if kind == "goto":
                        target_url = str(action.get("url") or "")
                        if not target_url:
                            raise ValueError(f"第 {idx} 步 goto 缺少 url")
                        wait_until = str(action.get("wait_until") or "domcontentloaded")
                        await page.goto(target_url, wait_until=wait_until, timeout=act_timeout)
                        results.append({"step": idx, "type": kind, "url": str(page.url or "")})
                    elif kind == "bring_to_front":
                        if hasattr(page, "bring_to_front"):
                            await page.bring_to_front()
                        results.append({"step": idx, "type": kind})
                    elif kind == "sleep":
                        ms = max(0, min(30000, int(action.get("ms") or 300)))
                        await asyncio.sleep(ms / 1000.0)
                        results.append({"step": idx, "type": kind, "ms": ms})
                    elif kind == "wait_for_selector":
                        state = action.get("state")
                        if locator_chain or action.get("has_text") is not None or (
                            action.get("nth") is not None
                        ):
                            loc = self._resolve_action_locator(page, action, default_first=True)
                            wait_kwargs: dict[str, Any] = {"timeout": act_timeout}
                            if state:
                                wait_kwargs["state"] = state
                            await loc.wait_for(**wait_kwargs)
                            results.append({"step": idx, "type": kind, "selector": selector})
                        else:
                            if not selector:
                                raise ValueError(f"第 {idx} 步 wait_for_selector 缺少 selector")
                            wait_kwargs = {"timeout": act_timeout}
                            if state:
                                wait_kwargs["state"] = state
                            await page.wait_for_selector(selector, **wait_kwargs)
                            results.append({"step": idx, "type": kind, "selector": selector})
                    elif kind == "wait_for_function":
                        expr = str(action.get("expression") or "")
                        if not expr:
                            raise ValueError(f"第 {idx} 步 wait_for_function 缺少 expression")
                        arg = action.get("arg")
                        handle = await page.wait_for_function(expr, arg=arg, timeout=act_timeout)
                        val: Any = True
                        if hasattr(handle, "json_value"):
                            with suppress(Exception):
                                val = await handle.json_value()
                        results.append({"step": idx, "type": kind, "value": val})
                    elif kind == "count":
                        loc = self._resolve_action_locator(page, action, default_first=False)
                        cnt = await loc.count()
                        results.append({"step": idx, "type": kind, "count": int(cnt)})
                    elif kind == "hover":
                        loc = self._resolve_action_locator(page, action, default_first=True)
                        await loc.hover(timeout=act_timeout)
                        results.append({"step": idx, "type": kind, "selector": selector})
                    elif kind in ("scroll", "mouse_wheel"):
                        if selector or locator_chain:
                            loc = self._resolve_action_locator(page, action, default_first=True)
                            if hasattr(loc, "scroll_into_view_if_needed"):
                                await loc.scroll_into_view_if_needed(timeout=act_timeout)
                        dx = int(action.get("dx") or 0)
                        dy = int(action.get("dy") if action.get("dy") is not None else 600)
                        if (dx or dy) and hasattr(page, "mouse"):
                            await page.mouse.wheel(dx, dy)
                        results.append({"step": idx, "type": kind, "dx": dx, "dy": dy})
                    elif kind == "click":
                        loc = self._resolve_action_locator(page, action, default_first=True)
                        click_kwargs: dict[str, Any] = {"timeout": act_timeout}
                        if action.get("force"):
                            click_kwargs["force"] = True
                        await loc.click(**click_kwargs)
                        results.append({"step": idx, "type": kind, "selector": selector})
                    elif kind == "fill":
                        text = str(action.get("text") or "")
                        loc = self._resolve_action_locator(page, action, default_first=True)
                        delay_ms = action.get("delay_ms")
                        if delay_ms and hasattr(loc, "press_sequentially"):
                            await loc.fill("", timeout=act_timeout)
                            await loc.press_sequentially(
                                text, delay=int(delay_ms), timeout=act_timeout
                            )
                        else:
                            await loc.fill(text, timeout=act_timeout)
                        results.append({"step": idx, "type": kind, "selector": selector})
                    elif kind == "press":
                        key = str(action.get("key") or "Enter")
                        if selector or locator_chain:
                            loc = self._resolve_action_locator(page, action, default_first=True)
                            await loc.press(key, timeout=act_timeout)
                        else:
                            await page.keyboard.press(key)
                        results.append(
                            {"step": idx, "type": kind, "selector": selector, "key": key}
                        )
                    elif kind == "upload_files":
                        raw_files = action.get("files") or []
                        if not raw_files:
                            raise ValueError(f"第 {idx} 步 upload_files 缺少 files 列表")
                        resolved_files: list[str] = []
                        for fpath in raw_files:
                            p = Path(str(fpath)).resolve()
                            if not p.is_file():
                                raise FileNotFoundError(f"上传文件不存在: {p}")
                            resolved_files.append(str(p))
                        loc = self._resolve_action_locator(page, action, default_first=True)
                        await loc.set_input_files(resolved_files)
                        results.append(
                            {
                                "step": idx,
                                "type": kind,
                                "selector": selector,
                                "uploaded_count": len(resolved_files),
                            }
                        )
                    elif kind == "download_click":
                        save_rel = str(action.get("save_as") or "").strip()
                        if not save_rel:
                            save_rel = f"dl_{int(time.time() * 1000)}_{uuid4().hex[:6]}.bin"
                        target_path = self._resolve_safe_download_path(
                            save_rel,
                            allowed_download_root,
                        )
                        target_loc = self._resolve_action_locator(page, action, default_first=True)
                        async with ScopedCdpDownloadSession(page) as dl_session:
                            dl_session.begin_file()
                            async with page.expect_download(timeout=act_timeout) as dl_info:
                                await target_loc.click(timeout=act_timeout)
                            dl = await dl_info.value
                            size = await save_download_resiliently(
                                dl,
                                target_path,
                                session=dl_session,
                                timeout=max(5.0, act_timeout / 1000.0),
                            )
                        results.append(
                            {
                                "step": idx,
                                "type": kind,
                                "selector": selector,
                                "saved_path": str(target_path),
                                "suggested_filename": str(
                                    getattr(dl, "suggested_filename", "") or ""
                                ),
                                "size_bytes": size,
                            }
                        )
                    elif kind == "evaluate":
                        expr = str(action.get("expression") or "")
                        if not expr:
                            raise ValueError(f"第 {idx} 步 evaluate 缺少 expression")
                        arg = action.get("arg")
                        val = await (
                            page.evaluate(expr, arg) if arg is not None else page.evaluate(expr)
                        )
                        results.append({"step": idx, "type": kind, "result": val})
                    else:
                        raise ValueError(f"不支持的交互动作类型: {kind!r}")
            finally:
                if pending_capture_tasks:
                    await asyncio.gather(*pending_capture_tasks, return_exceptions=True)
                if listener_attached:
                    with suppress(Exception):
                        page.remove_listener("response", _on_response)

            resp_payload: dict[str, Any] = {
                "ok": True,
                "namespace": pool.policy.name,
                "session_key": session_key,
                "created": created,
                "url": str(page.url or "").split("?", 1)[0],
                "results": results,
                "elapsed_ms": int((time.time() - started) * 1000),
            }
            if patterns:
                resp_payload["captured_responses"] = captured_responses
            return resp_payload

    # 按 locator_chain 或单层 selector/has_text/nth 构造 Patchright/Playwright Locator
    @staticmethod
    def _resolve_action_locator(
        page: Any,
        action: dict[str, Any],
        *,
        default_first: bool = True,
    ) -> Any:
        raw_chain = action.get("locator_chain")
        if raw_chain:
            steps = list(raw_chain)
        elif action.get("selector"):
            steps = [
                {
                    "selector": action.get("selector"),
                    "has_text": action.get("has_text"),
                    "nth": action.get("nth"),
                }
            ]
        else:
            raise ValueError("交互动作缺少 selector 或 locator_chain")

        loc: Any = page
        for i, step in enumerate(steps):
            sel = str(step.get("selector") or "").strip()
            if not sel:
                raise ValueError("locator_chain 中的 selector 不能为空")
            has_text = step.get("has_text")
            if has_text is not None:
                loc = loc.locator(sel, has_text=has_text)
            else:
                loc = loc.locator(sel)
            nth = step.get("nth")
            if nth is not None:
                loc = loc.last if int(nth) == -1 else loc.nth(int(nth))
            elif default_first and not raw_chain and i == len(steps) - 1:
                loc = loc.first
        return loc

    # 校验下载落盘目标路径，严格限制在允许目录内以杜绝路径穿越
    @staticmethod
    def _resolve_safe_download_path(save_as: str, allowed_root: Path) -> Path:
        root = allowed_root.resolve()
        root.mkdir(parents=True, exist_ok=True)
        raw_path = Path(save_as)
        candidate = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"下载目标路径越界，必须位于允许目录内: {root}") from exc
        return candidate

    # 仅关闭指定命名空间的自建标签页（供淘宝 /compat/taobao/shutdown 与业务热卸载调用，绝不关底座）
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

    # 探测指定 origin 的连通性与登录态摘要（使用临时只读页签并在探测后安全关闭）
    async def probe_origin(self, *, url: str, namespace: str = "debug") -> dict[str, Any]:
        started = time.time()
        pool = self.get_namespace(namespace)
        async with pool.lock:
            ctx = await self.get_default_context()
            page = await ctx.new_page()
            try:
                resp = await page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=self.cfg.nav_timeout_ms,
                )
                title = ""
                with suppress(Exception):
                    title = str(await page.title())
                cur_url = str(page.url or "").split("?", 1)[0]
                return {
                    "ok": True,
                    "namespace": pool.policy.name,
                    "requested_url": url.split("?", 1)[0],
                    "final_url": cur_url,
                    "status": resp.status if resp else 0,
                    "title": title[:120],
                    "elapsed_ms": int((time.time() - started) * 1000),
                }
            finally:
                await safe_close_page(page, ctx=ctx)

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

    # 输出健康探活摘要（给各业务客户端启动自检与 --status 使用）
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

    # 输出完整统一调试诊断快照（供 GET /api/v1/debug 与 MCP tunnel_debug_overview 使用）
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


# 导出公共类型与执行上下文辅助函数供上层服务使用
__all__ = ["FORBIDDEN_FETCH_HEADERS", "PAGE_FETCH_JS", "TabEntry", "TunnelEngine", "eval_in_world"]
