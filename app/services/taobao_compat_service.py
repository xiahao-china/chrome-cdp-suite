# 淘宝 HTTP 兼容层业务服务（挂载于 /compat/taobao/*）：
# 与现有 taobao-script-search/src/core/cdp-transport.ts 保持 100% 协议兼容，
# 用户仅需配置 TAOBAO_CDP_URL=http://127.0.0.1:19000/compat/taobao 即可零代码迁移。
# 核心特性：
# 1. 所有操作运行在隔离的 `taobao` 命名空间内（独立互斥锁、3–5.5s/5–9s 双档节奏、
#    12–15 次冷却 15–30s、40 次/50 分钟自动换血），绝不阻塞 gemini 或 boss
# 2. /mtop：等待 window.lib.mtop.request + _m_h5_tk + Baxia 就绪；GET 崩溃重建重试 1 次，
#    POST 绝不重试防重复加购
# 3. /fetch：page（临时页真导航，alreadyDecoded=true）与 xhr（Worker 同域 fetch 返回
#    原始字节 base64 + alreadyDecoded=false，alicdn.com 自动 omit credentials）双模式
# 4. /shutdown：只清理 taobao 命名空间自己的标签页，返回「共享隧道底座保持常驻」，绝不杀进程！

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any
from urllib.parse import urlsplit

from app.engine.namespaces import extract_origin, safe_close_page
from app.engine.tunnel_engine import (
    FORBIDDEN_FETCH_HEADERS,
    PAGE_FETCH_JS,
    TunnelEngine,
    eval_in_world,
)
from app.schemas.taobao import TaobaoCookieRequest, TaobaoFetchRequest, TaobaoMtopRequest

WORK_PAGE_URL = "https://www.taobao.com/"
TMALL_SEED_URL = "https://detail.tmall.com/item.htm?id=764380714057"
PAGE_READY_TIMEOUT_S = 15.0

# 在淘宝/天猫常驻页上下文调用 window.lib.mtop.request 的完整脚本
MTOP_EVAL_JS = r"""
async (payload) => {
  const {
    api,
    v = '1.0',
    data = {},
    method = 'GET',
    needLogin = false,
    timeoutMs = 15000,
    extraParams = {}
  } = payload;

  if (!window.lib || !window.lib.mtop || typeof window.lib.mtop.request !== 'function') {
    return {
      ok: false,
      error_type: 'NO_MTOP_SDK',
      ret: [],
      data: null,
      error_message: 'window.lib.mtop.request is not available on current page'
    };
  }

  const isPost = String(method).toUpperCase() === 'POST';

  const reqParams = {
    api,
    v,
    data: typeof data === 'string' ? JSON.parse(data) : data,
    type: isPost ? 'POST' : 'GET',
    dataType: isPost ? 'originaljson' : 'jsonp',
    ecode: needLogin ? 1 : 0,
    sessionOption: 'AutoLoginOnly',
    H5Request: true,
    timeout: timeoutMs,
    ...extraParams
  };

  if (needLogin) {
    reqParams.needLogin = true;
    reqParams.LoginRequest = true;
  }

  let timer;
  const timeoutPromise = new Promise((resolve) => {
    timer = setTimeout(() => {
      resolve({
        ok: false,
        error_type: 'TIMEOUT',
        ret: [],
        data: null,
        error_message: `mtop.request timed out after ${timeoutMs}ms`
      });
    }, timeoutMs + 1000);
  });

  const mtopPromise = Promise.resolve()
    .then(() => window.lib.mtop.request(reqParams))
    .then((res) => {
      const ret = Array.isArray(res?.ret) ? res.ret : [];
      const isSuccess = ret.some((r) => String(r).split('::')[0] === 'SUCCESS');
      return {
        ok: isSuccess,
        error_type: isSuccess ? null : 'MTOP_RET_ERROR',
        ret,
        data: res?.data ?? null,
        error_message: isSuccess ? null : ret.join(' | ')
      };
    })
    .catch((err) => {
      const ret = Array.isArray(err?.ret) ? err.ret : [];
      const msg = ret.length > 0
        ? ret.join(' | ')
        : (err?.message || String(err));
      return {
        ok: false,
        error_type: ret.length > 0 ? 'MTOP_RET_ERROR' : 'JS_EXCEPTION',
        ret,
        data: err?.data ?? null,
        error_message: msg
      };
    });

  try {
    return await Promise.race([mtopPromise, timeoutPromise]);
  } finally {
    clearTimeout(timer);
  }
}
"""

# 检查淘宝/天猫页面 MTOP SDK、_m_h5_tk 与 Baxia 就绪状态的探针脚本
READY_EVAL_JS = r"""
() => ({
  hasMtop: Boolean(window.lib && window.lib.mtop && typeof window.lib.mtop.request === 'function'),
  hasToken: document.cookie.includes('_m_h5_tk='),
  hasBaxia: Boolean(window.__baxia__ || window.baxiaCommon || window.AWSC),
  loggedIn: document.cookie.includes('unb=') || document.cookie.includes('tracknick='),
  cookie: document.cookie,
  url: location.href,
  webdriver: navigator.webdriver
})
"""


# 判断是否为敏感/写操作（POST、加购/改购物车、已买订单页）
def is_sensitive_taobao_request(method: str = "GET", *, api: str = "", url: str = "") -> bool:
    if str(method).upper() == "POST":
        return True
    api_l = str(api).lower()
    if any(k in api_l for k in ("addbag", "update.bag", "queryboughtlist")):
        return True
    url_l = str(url).lower()
    if any(k in url_l for k in ("buyertrade.taobao.com", "list_bought_items")):
        return True
    return False


# 淘宝 HTTP 兼容服务（封装在 taobao 命名空间之上）
class TaobaoCompatService:
    # 注入共享持久化隧道引擎与可配置冷启动缓冲时长（便于离线单测加速）
    def __init__(
        self,
        engine: TunnelEngine,
        *,
        cold_start_sleep_s: float = 2.0,
        ready_poll_interval_s: float = 1.0,
        ready_timeout_s: float = PAGE_READY_TIMEOUT_S,
    ) -> None:
        self.engine = engine
        self.namespace = "taobao"
        self.cold_start_sleep_s = max(0.0, cold_start_sleep_s)
        self.ready_poll_interval_s = max(0.01, ready_poll_interval_s)
        self.ready_timeout_s = max(0.2, ready_timeout_s)
        self.mtop_count = 0
        self.fetch_count = 0

    # 等待页面 MTOP + _m_h5_tk + Baxia 三要素就绪
    async def _ensure_ready(self, page: Any, timeout_s: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        last: dict[str, Any] = {}
        while True:
            try:
                last = await eval_in_world(page, READY_EVAL_JS, isolated_context=False)
                if (
                    isinstance(last, dict)
                    and last.get("hasMtop")
                    and last.get("hasToken")
                    and last.get("hasBaxia")
                ):
                    return last
            except Exception as exc:
                last = {"error": str(exc)[:120]}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return last
            await asyncio.sleep(min(self.ready_poll_interval_s, remaining))

    # 处理 POST /compat/taobao/mtop
    async def handle_mtop(self, req: TaobaoMtopRequest) -> tuple[int, dict[str, Any]]:
        api = req.api.strip()
        if not api:
            return 400, {
                "ok": False,
                "error_type": "BAD_REQUEST",
                "ret": [],
                "data": None,
                "error_message": "api is required",
            }
        raw_domain = req.domain.strip().lower()
        domain = raw_domain or ("tmall" if "tmall.com" in req.referer else "taobao")
        seed = TMALL_SEED_URL if domain == "tmall" else WORK_PAGE_URL
        origin = extract_origin(seed)
        pool = self.engine.get_namespace(self.namespace)

        async with pool.lock:
            started = time.time()
            try:
                ctx = await self.engine.get_default_context()
            except Exception as exc:
                return 200, {
                    "ok": False,
                    "error_type": "NETWORK_ERROR",
                    "ret": [],
                    "data": None,
                    "error_message": f"CDP reconnect failed: {exc}",
                }

            entry, created = await pool.ensure_tab_unlocked(
                ctx,
                session_key=origin,
                url=seed,
                count_request=True,
                ignore_goto_error=True,
            )
            if created and self.cold_start_sleep_s > 0:
                await asyncio.sleep(self.cold_start_sleep_s)

            ready_timeout = self.ready_timeout_s if created else min(8.0, self.ready_timeout_s)
            info = await self._ensure_ready(entry.page, ready_timeout)
            if not info.get("hasMtop"):
                return 200, {
                    "ok": False,
                    "error_type": "NO_MTOP_SDK",
                    "ret": [],
                    "data": None,
                    "error_message": (
                        f"mtop sdk not ready on {origin}: "
                        f"{json.dumps(info, ensure_ascii=False)[:200]}"
                    ),
                }

            is_sensitive = is_sensitive_taobao_request(req.method, api=api)
            await pool.throttle.wait_before_request(is_sensitive=is_sensitive)
            eval_payload = {
                "api": api,
                "v": req.v,
                "data": req.data,
                "method": req.method,
                "needLogin": req.needLogin,
                "timeoutMs": req.timeoutMs,
                "extraParams": req.extraParams,
            }
            try:
                result = await asyncio.wait_for(
                    eval_in_world(entry.page, MTOP_EVAL_JS, eval_payload, isolated_context=False),
                    timeout=req.timeoutMs / 1000.0 + 5.0,
                )
            except Exception as exc:
                # GET 允许重建页面重试 1 次；POST 绝不重试防重复写操作（如重复加购）
                if req.method.upper() != "POST":
                    try:
                        ctx = await self.engine.get_default_context()
                        rebuilt, _ = await pool.ensure_tab_unlocked(
                            ctx,
                            session_key=origin,
                            url=seed,
                            force_refresh=True,
                            count_request=False,
                            ignore_goto_error=True,
                        )
                        await pool.throttle.wait_before_request(is_sensitive=False)
                        result = await asyncio.wait_for(
                            eval_in_world(
                                rebuilt.page,
                                MTOP_EVAL_JS,
                                eval_payload,
                                isolated_context=False,
                            ),
                            timeout=req.timeoutMs / 1000.0 + 5.0,
                        )
                    except Exception as exc2:
                        return 200, {
                            "ok": False,
                            "error_type": "NETWORK_ERROR",
                            "ret": [],
                            "data": None,
                            "error_message": f"rebuild retry failed: {exc2}",
                        }
                else:
                    return 200, {
                        "ok": False,
                        "error_type": "NETWORK_ERROR",
                        "ret": [],
                        "data": None,
                        "error_message": f"page evaluate failed: {exc}",
                    }

            self.mtop_count += 1
            payload_out = (
                result
                if isinstance(result, dict)
                else {
                    "ok": False,
                    "error_type": "JS_EXCEPTION",
                    "ret": [],
                    "data": None,
                    "error_message": str(result)[:300],
                }
            )
            payload_out["elapsed_ms"] = int((time.time() - started) * 1000)
            payload_out["domain"] = domain
            return 200, payload_out

    # 处理 POST /compat/taobao/fetch（page 临时页与 xhr 同域 base64 双模式）
    async def handle_fetch(self, req: TaobaoFetchRequest) -> tuple[int, dict[str, Any]]:
        url = req.url.strip()
        if not url.startswith("http"):
            return 400, {"ok": False, "error_message": "url is required"}

        pool = self.engine.get_namespace(self.namespace)
        async with pool.lock:
            started = time.time()
            try:
                ctx = await self.engine.get_default_context()
            except Exception as exc:
                return 200, {"ok": False, "error_message": f"CDP reconnect failed: {exc}"}

            await pool.throttle.wait_before_request(
                is_sensitive=is_sensitive_taobao_request(req.method, url=url)
            )
            try:
                if req.mode == "page":
                    # 临时页模式：不污染常驻 MTOP Worker 上下文
                    page = await ctx.new_page()
                    try:
                        try:
                            resp = await page.goto(
                                url,
                                wait_until="domcontentloaded",
                                timeout=req.timeoutMs,
                            )
                        except Exception as exc:
                            return 200, {"ok": False, "error_message": f"goto failed: {exc}"}
                        html = await page.content()
                        status = resp.status if resp else 0
                        self.fetch_count += 1
                        return 200, {
                            "ok": True,
                            "status": status,
                            "finalUrl": str(page.url or url),
                            "bodyText": html,
                            "alreadyDecoded": True,
                            "headers": {},
                            "elapsed_ms": int((time.time() - started) * 1000),
                        }
                    finally:
                        await safe_close_page(page, ctx=ctx)

                parts = urlsplit(url)
                is_cdn = parts.netloc.endswith("alicdn.com")
                if is_cdn:
                    seed = WORK_PAGE_URL
                elif "tmall.com" in parts.netloc:
                    seed = (
                        TMALL_SEED_URL
                        if parts.netloc in ("detail.tmall.com", "www.tmall.com")
                        else f"{parts.scheme}://{parts.netloc}/"
                    )
                elif "taobao.com" in parts.netloc:
                    seed = (
                        WORK_PAGE_URL
                        if parts.netloc == "www.taobao.com"
                        else f"{parts.scheme}://{parts.netloc}/"
                    )
                else:
                    seed = url

                origin = extract_origin(seed)
                entry, created = await pool.ensure_tab_unlocked(
                    ctx,
                    session_key=origin,
                    url=seed,
                    count_request=True,
                    ignore_goto_error=True,
                )
                if created and self.cold_start_sleep_s > 0:
                    await asyncio.sleep(self.cold_start_sleep_s)

                safe_headers = {
                    k: v
                    for k, v in (req.headers or {}).items()
                    if str(k).lower() not in FORBIDDEN_FETCH_HEADERS
                }
                result = await asyncio.wait_for(
                    entry.page.evaluate(
                        PAGE_FETCH_JS,
                        {
                            "url": url,
                            "method": req.method,
                            "headers": safe_headers,
                            "body": req.body,
                            "omitCreds": is_cdn,
                        },
                    ),
                    timeout=req.timeoutMs / 1000.0 + 5.0,
                )
                self.fetch_count += 1
                if not isinstance(result, dict) or result.get("error"):
                    err = result.get("error") if isinstance(result, dict) else str(result)[:300]
                    return 200, {"ok": False, "error_message": str(err or "fetch failed")}
                return 200, {
                    "ok": True,
                    "status": int(result.get("status", 0)),
                    "finalUrl": str(result.get("finalUrl") or url),
                    "bodyB64": result.get("bodyB64"),
                    "headers": result.get("headers") or {},
                    "alreadyDecoded": False,
                    "elapsed_ms": int((time.time() - started) * 1000),
                }
            except Exception as exc:
                return 200, {"ok": False, "error_message": f"fetch failed: {exc}"}

    # 处理 POST /compat/taobao/cookie
    async def handle_cookie(self, req: TaobaoCookieRequest) -> tuple[int, dict[str, Any]]:
        domain = req.domain.strip().lower() or "taobao"
        seed = TMALL_SEED_URL if domain == "tmall" else WORK_PAGE_URL
        origin = extract_origin(seed)
        pool = self.engine.get_namespace(self.namespace)

        async with pool.lock:
            try:
                ctx = await self.engine.get_default_context()
            except Exception as exc:
                return 200, {"ok": False, "error_message": f"CDP reconnect failed: {exc}"}
            entry, created = await pool.ensure_tab_unlocked(
                ctx,
                session_key=origin,
                url=seed,
                count_request=False,
                ignore_goto_error=True,
            )
            if created and self.cold_start_sleep_s > 0:
                await asyncio.sleep(min(1.5, self.cold_start_sleep_s))
            try:
                cookie = await entry.page.evaluate("() => document.cookie")
                return 200, {"ok": True, "domain": domain, "cookie": cookie}
            except Exception as exc:
                return 200, {"ok": False, "error_message": str(exc)}

    # 处理 GET /compat/taobao/health
    async def handle_health(self) -> tuple[int, dict[str, Any]]:
        ws_connected = self.engine.connected
        pool = self.engine.get_namespace(self.namespace)
        pages: dict[str, dict[str, Any]] = {}
        now = self.engine._monotonic()

        for name, seed in (("taobao", WORK_PAGE_URL), ("tmall", TMALL_SEED_URL)):
            origin = extract_origin(seed)
            tab = pool.tabs.get(origin) if ws_connected else None
            entry: dict[str, Any] = {
                "ready": False,
                "hasMtop": False,
                "loggedIn": False,
                "url": None,
                "requests": tab.requests if tab else 0,
                "age_s": int(max(0.0, now - tab.created_at)) if tab else None,
            }
            if tab is not None and not tab.page.is_closed():
                try:
                    info = await asyncio.wait_for(
                        eval_in_world(tab.page, READY_EVAL_JS, isolated_context=False),
                        timeout=5.0,
                    )
                    if isinstance(info, dict):
                        entry.update(
                            {
                                "ready": bool(info.get("hasMtop") and info.get("hasToken")),
                                "hasMtop": bool(info.get("hasMtop")),
                                "loggedIn": bool(info.get("loggedIn")),
                                "url": info.get("url"),
                            }
                        )
                except Exception:
                    pass
            pages[name] = entry

        throttle_stats = pool.throttle.stats()
        return 200, {
            "ok": True,
            "pid": os.getpid(),
            "cdp_mode": self.engine.cdp_mode,
            "ws_connected": ws_connected,
            "shared_tunnel": True,
            "pages": pages,
            "busy": pool.lock.locked(),
            "mtopCount": self.mtop_count,
            "fetchCount": self.fetch_count,
            "uptime_s": int(max(0.0, time.time() - self.engine.started_at)),
            "pacing": {
                "window_reqs": throttle_stats["window_reqs"],
                "window_limit": throttle_stats["window_limit"],
                "cooldowns": throttle_stats["cooldown_count"],
                "cooldown_remaining_s": throttle_stats["cooldown_remaining_s"],
            },
            "worker_refreshes": pool.refresh_count,
        }

    # 处理 POST /compat/taobao/shutdown：只清理 taobao 命名空间标签页，绝不关闭共享隧道底座
    async def handle_shutdown(self) -> tuple[int, dict[str, Any]]:
        closed_tabs = await self.engine.close_namespace_tabs(self.namespace)
        return 200, {
            "ok": True,
            "tunnel_alive": True,
            "namespace": self.namespace,
            "closed_tabs": closed_tabs,
            "message": "已清理 taobao 命名空间自建标签页；共享 CDP 隧道底座保持常驻运行",
        }
