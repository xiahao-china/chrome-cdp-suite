# 淘宝 HTTP 兼容层辅助常量、敏感请求判定与 fetch/cookie/health 流程实现

from __future__ import annotations

import asyncio
import os
import time
from typing import Any
from urllib.parse import urlsplit

from app.core.assets import load_js
from app.tunnel.engine.namespaces import extract_origin, safe_close_page
from app.tunnel.engine.tunnel_engine import (
    FORBIDDEN_FETCH_HEADERS,
    PAGE_FETCH_JS,
    TunnelEngine,
    eval_in_world,
)
from app.tunnel.schemas.taobao import TaobaoCookieRequest, TaobaoFetchRequest

WORK_PAGE_URL = "https://www.taobao.com/"
TMALL_SEED_URL = "https://detail.tmall.com/item.htm?id=764380714057"
PAGE_READY_TIMEOUT_S = 15.0

MTOP_EVAL_JS = load_js("taobao/mtop_eval.js")
READY_EVAL_JS = load_js("taobao/ready_eval.js")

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

# 根据目标 URL 推导同域 fetch 的种子页地址与是否属于阿里系 CDN
def resolve_fetch_seed(url: str) -> tuple[str, bool]:
    parts = urlsplit(url)
    is_cdn = parts.netloc.endswith("alicdn.com")
    if is_cdn:
        return WORK_PAGE_URL, True
    if "tmall.com" in parts.netloc:
        seed = (
            TMALL_SEED_URL
            if parts.netloc in ("detail.tmall.com", "www.tmall.com")
            else f"{parts.scheme}://{parts.netloc}/"
        )
        return seed, False
    if "taobao.com" in parts.netloc:
        seed = (
            WORK_PAGE_URL
            if parts.netloc == "www.taobao.com"
            else f"{parts.scheme}://{parts.netloc}/"
        )
        return seed, False
    return url, False

# 执行 /compat/taobao/fetch 的 page 临时页与 xhr 同域 base64 双模式流程
async def run_compat_fetch(
    engine: TunnelEngine,
    namespace: str,
    req: TaobaoFetchRequest,
    *,
    cold_start_sleep_s: float,
) -> tuple[int, dict[str, Any], bool]:
    url = req.url.strip()
    if not url.startswith("http"):
        return 400, {"ok": False, "error_message": "url is required"}, False

    pool = engine.get_namespace(namespace)
    async with pool.lock:
        started = time.time()
        try:
            ctx = await engine.get_default_context()
        except Exception as exc:
            return 200, {"ok": False, "error_message": f"CDP reconnect failed: {exc}"}, False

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
                        return 200, {"ok": False, "error_message": f"goto failed: {exc}"}, False
                    html = await page.content()
                    status = resp.status if resp else 0
                    return (
                        200,
                        {
                            "ok": True,
                            "status": status,
                            "finalUrl": str(page.url or url),
                            "bodyText": html,
                            "alreadyDecoded": True,
                            "headers": {},
                            "elapsed_ms": int((time.time() - started) * 1000),
                        },
                        True,
                    )
                finally:
                    await safe_close_page(page, ctx=ctx)

            seed, is_cdn = resolve_fetch_seed(url)
            origin = extract_origin(seed)
            entry, created = await pool.ensure_tab_unlocked(
                ctx,
                session_key=origin,
                url=seed,
                count_request=True,
                ignore_goto_error=True,
            )
            if created and cold_start_sleep_s > 0:
                await asyncio.sleep(cold_start_sleep_s)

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
            if not isinstance(result, dict) or result.get("error"):
                err = result.get("error") if isinstance(result, dict) else str(result)[:300]
                return 200, {"ok": False, "error_message": str(err or "fetch failed")}, True
            return (
                200,
                {
                    "ok": True,
                    "status": int(result.get("status", 0)),
                    "finalUrl": str(result.get("finalUrl") or url),
                    "bodyB64": result.get("bodyB64"),
                    "headers": result.get("headers") or {},
                    "alreadyDecoded": False,
                    "elapsed_ms": int((time.time() - started) * 1000),
                },
                True,
            )
        except Exception as exc:
            return 200, {"ok": False, "error_message": f"fetch failed: {exc}"}, False

# 执行 /compat/taobao/cookie 读取常驻页 document.cookie
async def run_compat_cookie(
    engine: TunnelEngine,
    namespace: str,
    req: TaobaoCookieRequest,
    *,
    cold_start_sleep_s: float,
) -> tuple[int, dict[str, Any]]:
    domain = req.domain.strip().lower() or "taobao"
    seed = TMALL_SEED_URL if domain == "tmall" else WORK_PAGE_URL
    origin = extract_origin(seed)
    pool = engine.get_namespace(namespace)

    async with pool.lock:
        try:
            ctx = await engine.get_default_context()
        except Exception as exc:
            return 200, {"ok": False, "error_message": f"CDP reconnect failed: {exc}"}
        entry, created = await pool.ensure_tab_unlocked(
            ctx,
            session_key=origin,
            url=seed,
            count_request=False,
            ignore_goto_error=True,
        )
        if created and cold_start_sleep_s > 0:
            await asyncio.sleep(min(1.5, cold_start_sleep_s))
        try:
            cookie = await entry.page.evaluate("() => document.cookie")
            return 200, {"ok": True, "domain": domain, "cookie": cookie}
        except Exception as exc:
            return 200, {"ok": False, "error_message": str(exc)}

# 执行 /compat/taobao/health 探测 taobao/tmall 常驻页就绪状态与节流统计
async def run_compat_health(
    engine: TunnelEngine,
    namespace: str,
    *,
    mtop_count: int,
    fetch_count: int,
) -> tuple[int, dict[str, Any]]:
    ws_connected = engine.connected
    pool = engine.get_namespace(namespace)
    pages: dict[str, dict[str, Any]] = {}
    now = engine._monotonic()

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
        "cdp_mode": engine.cdp_mode,
        "ws_connected": ws_connected,
        "shared_tunnel": True,
        "pages": pages,
        "busy": pool.lock.locked(),
        "mtopCount": mtop_count,
        "fetchCount": fetch_count,
        "uptime_s": int(max(0.0, time.time() - engine.started_at)),
        "pacing": {
            "window_reqs": throttle_stats["window_reqs"],
            "window_limit": throttle_stats["window_limit"],
            "cooldowns": throttle_stats["cooldown_count"],
            "cooldown_remaining_s": throttle_stats["cooldown_remaining_s"],
        },
        "worker_refreshes": pool.refresh_count,
    }
