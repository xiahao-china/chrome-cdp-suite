# 网络类隧道原语：同域 fetch_on_page、Cookie 读取与 origin 连通性探测。

from __future__ import annotations

import asyncio
import hashlib
import time
from contextlib import suppress
from typing import Any
from urllib.parse import urlsplit

from app.core.assets import load_js
from app.tunnel.engine.namespaces import safe_close_page

# 同域 fetch 代理内置脚本（外置于 app/assets/js/engine/page_fetch.js）
PAGE_FETCH_JS = load_js("engine/page_fetch.js")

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


# 对 Cookie 值做脱敏摘要（仅返回长度与前 8 位 SHA-256 哈希，不暴露明文凭据）
def redact_cookie(cookie: dict[str, Any], *, include_value: bool) -> dict[str, Any]:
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


# 在指定命名空间执行同域 xhr fetch 或临时 page 导航
async def fetch_on_page(
    engine: Any,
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
    pool = engine.get_namespace(namespace)
    started = time.time()
    async with pool.lock:
        ctx = await engine.get_default_context()
        if not skip_pace:
            await pool.throttle.wait_before_request(is_sensitive=is_sensitive)

        if mode == "page":
            page = await ctx.new_page()
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                html = await page.content()
                return {
                    "ok": True,
                    "namespace": pool.policy.name,
                    "mode": "page",
                    "status": resp.status if resp else 0,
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
            err_msg = eval_res.get("error") if isinstance(eval_res, dict) else str(eval_res)[:300]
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


# 读取指定域名 Cookie（默认脱敏摘要，按需返回原值）
async def get_cookies(
    engine: Any,
    *,
    namespace: str = "default",
    urls: list[str] | None = None,
    names: list[str] | None = None,
    include_values: bool = False,
) -> dict[str, Any]:
    pool = engine.get_namespace(namespace)
    async with pool.lock:
        ctx = await engine.get_default_context()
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
            items.append(redact_cookie(cookie, include_value=include_values))

        return {
            "ok": True,
            "namespace": pool.policy.name,
            "count": len(items),
            "include_values": include_values,
            "cookies": items,
        }


# 探测指定 origin 的连通性与登录态摘要（使用临时只读页签并在探测后安全关闭）
async def probe_origin(engine: Any, *, url: str, namespace: str = "debug") -> dict[str, Any]:
    started = time.time()
    pool = engine.get_namespace(namespace)
    async with pool.lock:
        ctx = await engine.get_default_context()
        page = await ctx.new_page()
        try:
            resp = await page.goto(
                url, wait_until="domcontentloaded", timeout=engine.cfg.nav_timeout_ms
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
