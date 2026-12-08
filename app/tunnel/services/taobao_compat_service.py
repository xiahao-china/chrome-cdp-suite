# 淘宝 HTTP 兼容层业务服务（挂载于 /compat/taobao/*）：
# 与现有 taobao-script-search/src/core/cdp-transport.ts 保持 100% 协议兼容，
# 用户仅需配置 TAOBAO_CDP_URL=http://127.0.0.1:19000/compat/taobao 即可零代码迁移。

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from app.tunnel.engine.namespaces import extract_origin
from app.tunnel.engine.tunnel_engine import TunnelEngine, eval_in_world
from app.tunnel.schemas.taobao import TaobaoCookieRequest, TaobaoFetchRequest, TaobaoMtopRequest
from app.tunnel.services.taobao_compat_mapper import (
    MTOP_EVAL_JS,
    PAGE_READY_TIMEOUT_S,
    READY_EVAL_JS,
    TMALL_SEED_URL,
    WORK_PAGE_URL,
    is_sensitive_taobao_request,
    run_compat_cookie,
    run_compat_fetch,
    run_compat_health,
)

__all__ = [
    "TaobaoCompatService",
    "WORK_PAGE_URL",
    "TMALL_SEED_URL",
    "PAGE_READY_TIMEOUT_S",
    "MTOP_EVAL_JS",
    "READY_EVAL_JS",
    "is_sensitive_taobao_request",
]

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
        status, payload, counted = await run_compat_fetch(
            self.engine,
            self.namespace,
            req,
            cold_start_sleep_s=self.cold_start_sleep_s,
        )
        if counted:
            self.fetch_count += 1
        return status, payload

    # 处理 POST /compat/taobao/cookie
    async def handle_cookie(self, req: TaobaoCookieRequest) -> tuple[int, dict[str, Any]]:
        return await run_compat_cookie(
            self.engine,
            self.namespace,
            req,
            cold_start_sleep_s=self.cold_start_sleep_s,
        )

    # 处理 GET /compat/taobao/health
    async def handle_health(self) -> tuple[int, dict[str, Any]]:
        return await run_compat_health(
            self.engine,
            self.namespace,
            mtop_count=self.mtop_count,
            fetch_count=self.fetch_count,
        )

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
