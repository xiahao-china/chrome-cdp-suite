# 三合一能力中枢 FastAPI 主入口（默认 127.0.0.1:19100）：
# 挂载 Gemini Web + BOSS 直聘 + 淘宝 + 统一调试 REST 路由与全量 /mcp 工具集；
# 全部浏览器/CDP 交互通过 TunnelClient 复用独立持久化 19000 隧道进程：
# 关闭本中枢服务时仅释放各自命名空间自建标签页，绝不关闭 19000 隧道与用户 Chrome！

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Query, Request

from app.client.tunnel_adapters import BossTunnelBrowserManager, GeminiTunnelBrowserManager
from app.client.tunnel_client import TunnelClient, TunnelClientError
from app.core.config import settings
from app.core.security import BearerAuthASGIMiddleware, LocalOnlyMiddleware, verify_token
from app.modules.boss.driver import BossDriver
from app.modules.boss.router import router as boss_router
from app.modules.boss.service import BossService
from app.modules.boss.throttle import RequestThrottle
from app.modules.gemini.db import init_db
from app.modules.gemini.router import router as gemini_router
from app.modules.gemini.session_service import SessionService
from app.modules.gemini.task_queue import TaskQueue
from app.modules.gemini.task_runner import TaskRunner
from app.modules.gemini.task_service import TaskService
from app.modules.taobao.cli_service import TaobaoCliService
from app.modules.taobao.media_service import TaobaoMediaService
from app.modules.taobao.router import router as taobao_router
from app.schemas.tunnel import ProbeOriginRequest, ResetBreakerRequest
from app.suite_mcp import SuiteMcpServices, build_suite_mcp, build_suite_mcp_app


def create_suite_app(
    *,
    enable_services: bool = True,
    tunnel_client_override: TunnelClient | None = None,
    taobao_cli_service_override: TaobaoCliService | None = None,
) -> FastAPI:
    mcp_services = SuiteMcpServices()
    mcp_server = build_suite_mcp(mcp_services)
    mcp_app = BearerAuthASGIMiddleware(build_suite_mcp_app(mcp_server))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        tunnel_client: TunnelClient | None = None
        gemini_db = None
        gemini_browser: GeminiTunnelBrowserManager | None = None
        gemini_runner: TaskRunner | None = None
        boss_browser: BossTunnelBrowserManager | None = None

        if enable_services:
            try:
                settings.data_path.mkdir(parents=True, exist_ok=True)
                settings.download_path.mkdir(parents=True, exist_ok=True)

                tunnel_client = tunnel_client_override or TunnelClient(
                    base_url=settings.tunnel_base_url,
                    token=settings.api_token,
                    timeout=90.0,
                )
                await tunnel_client.ensure_running()
                app.state.tunnel_client = tunnel_client

                # 1. 初始化 Gemini Web 模块（SQLite + TaskQueue + TaskRunner + 页代理）
                gemini_db = await init_db(settings.gemini_db_path)
                app.state.gemini_db = gemini_db
                gemini_browser = GeminiTunnelBrowserManager(
                    tunnel_client,
                    gemini_url=settings.gemini_url,
                )
                await gemini_browser.connect()
                app.state.gemini_browser = gemini_browser

                gemini_queue = TaskQueue()
                app.state.gemini_queue = gemini_queue
                gemini_runner = TaskRunner(gemini_db, gemini_queue, gemini_browser, settings)
                await gemini_runner.recover()
                await gemini_runner.start()
                app.state.gemini_runner = gemini_runner

                gemini_task_service = TaskService(gemini_db, gemini_queue, runner=gemini_runner)
                gemini_session_service = SessionService(gemini_db, gemini_browser)
                app.state.gemini_task_service = gemini_task_service
                app.state.gemini_session_service = gemini_session_service

                # 2. 初始化 BOSS 直聘只读模块（BossTunnelBrowserManager + 慢节奏节流器）
                boss_browser = BossTunnelBrowserManager(
                    tunnel_client,
                    boss_home_url=settings.boss_home_url,
                    request_timeout_ms=settings.boss_request_timeout_ms,
                )
                await boss_browser.connect()
                app.state.boss_browser = boss_browser

                boss_throttle = RequestThrottle(
                    delay_min=settings.boss_pace_min,
                    delay_max=settings.boss_pace_max,
                    detail_delay_min=settings.boss_detail_pace_min,
                    detail_delay_max=settings.boss_detail_pace_max,
                    batch_min_count=max(1, settings.boss_cooldown_min_reqs),
                    batch_max_count=max(1, settings.boss_cooldown_max_reqs),
                    cooldown_min_sec=settings.boss_cooldown_min_s,
                    cooldown_max_sec=settings.boss_cooldown_max_s,
                )
                boss_driver = BossDriver(
                    boss_browser,
                    boss_throttle,
                    data_dir=settings.data_path,
                    request_timeout_ms=settings.boss_request_timeout_ms,
                )
                boss_service = BossService(
                    boss_browser,
                    boss_throttle,
                    boss_driver,
                    data_dir=settings.data_path,
                )
                app.state.boss_service = boss_service

                # 3. 初始化淘宝 CLI 与买家晒图服务（自动关联 19000/compat/taobao）
                taobao_service = taobao_cli_service_override or TaobaoCliService(
                    tunnel_url=settings.tunnel_base_url,
                    tunnel_client=tunnel_client,
                    runtime_dir=settings.data_path / "taobao_runtime",
                )
                taobao_media_service = TaobaoMediaService(
                    tunnel_client=tunnel_client,
                    runtime_dir=settings.data_path / "taobao_runtime",
                )
                app.state.taobao_cli_service = taobao_service
                app.state.taobao_media_service = taobao_media_service

                # 4. 注入统一 MCP 服务容器
                mcp_services.tunnel_client = tunnel_client
                mcp_services.gemini_task = gemini_task_service
                mcp_services.gemini_session = gemini_session_service
                mcp_services.boss = boss_service
                mcp_services.taobao = taobao_service
                mcp_services.taobao_media = taobao_media_service
            except Exception:
                if gemini_runner is not None:
                    with suppress(Exception):
                        await gemini_runner.stop()
                if gemini_browser is not None:
                    with suppress(Exception):
                        await gemini_browser.close()
                if boss_browser is not None:
                    with suppress(Exception):
                        await boss_browser.close()
                if gemini_db is not None:
                    with suppress(Exception):
                        await gemini_db.close()
                if tunnel_client is not None and tunnel_client_override is None:
                    with suppress(Exception):
                        await tunnel_client.aclose()
                raise

        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            mcp_services.tunnel_client = None
            mcp_services.gemini_task = None
            mcp_services.gemini_session = None
            mcp_services.boss = None
            mcp_services.taobao = None
            if gemini_runner is not None:
                with suppress(Exception):
                    await gemini_runner.stop()
            if gemini_browser is not None:
                with suppress(Exception):
                    await gemini_browser.close()
            if boss_browser is not None:
                with suppress(Exception):
                    await boss_browser.close()
            if gemini_db is not None:
                with suppress(Exception):
                    await gemini_db.close()
            if tunnel_client is not None and tunnel_client_override is None:
                with suppress(Exception):
                    await tunnel_client.aclose()

    app = FastAPI(
        title="Chrome CDP Suite (3-in-1)",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.state.mcp = mcp_server
    app.state.mcp_services = mcp_services
    app.add_middleware(LocalOnlyMiddleware)

    suite_v1 = APIRouter(prefix="/api/v1")

    # 聚合健康检查（无需鉴权）：展示 19000 持久化底座与三大能力实时状态
    @suite_v1.get("/health")
    async def suite_health(request: Request) -> dict[str, Any]:
        client: TunnelClient | None = getattr(request.app.state, "tunnel_client", None)
        tunnel_health: dict[str, Any] = {"cdp_connected": None}
        if client is not None:
            try:
                tunnel_health = await client.health()
            except TunnelClientError as exc:
                tunnel_health = {"cdp_connected": False, "error": str(exc)}
        boss_svc = getattr(request.app.state, "boss_service", None)
        taobao_svc = getattr(request.app.state, "taobao_cli_service", None)
        gemini_browser = getattr(request.app.state, "gemini_browser", None)
        return {
            "status": "ok",
            "service": "chrome-cdp-suite",
            "tunnel_url": settings.tunnel_base_url,
            "cdp_connected": tunnel_health.get("cdp_connected"),
            "tunnel": tunnel_health,
            "capabilities": {
                "gemini": {
                    "ready": getattr(gemini_browser, "connected", False),
                    "pool": (
                        gemini_browser.pool_stats()
                        if gemini_browser is not None
                        else None
                    ),
                },
                "boss": (
                    (await boss_svc.get_status()).model_dump()
                    if boss_svc is not None
                    else {"ready": False}
                ),
                "taobao": (
                    await taobao_svc.health()
                    if taobao_svc is not None
                    else {"ok": False}
                ),
            },
        }

    # 统一调试代理路由（转发至 19000 底座，受 verify_token 保护）
    @suite_v1.get("/debug", dependencies=[Depends(verify_token)])
    async def suite_debug_overview(
        request: Request,
        error_limit: int = Query(default=30, ge=1, le=200),
    ) -> dict[str, Any]:
        client: TunnelClient | None = getattr(request.app.state, "tunnel_client", None)
        if client is None:
            return {"ok": False, "detail": "tunnel_client 未初始化"}
        return await client.debug_overview(error_limit=error_limit)

    @suite_v1.get("/debug/tabs", dependencies=[Depends(verify_token)])
    async def suite_debug_tabs(
        request: Request,
        namespace: str | None = Query(default=None),
    ) -> dict[str, Any]:
        client: TunnelClient | None = getattr(request.app.state, "tunnel_client", None)
        if client is None:
            return {"ok": False, "detail": "tunnel_client 未初始化"}
        return await client.list_tabs(namespace=namespace)

    @suite_v1.post("/debug/reset-breaker", dependencies=[Depends(verify_token)])
    async def suite_debug_reset_breaker(
        req: ResetBreakerRequest, request: Request
    ) -> dict[str, Any]:
        client: TunnelClient | None = getattr(request.app.state, "tunnel_client", None)
        if client is None:
            return {"ok": False, "detail": "tunnel_client 未初始化"}
        return await client.reset_breaker(namespace=req.namespace)

    @suite_v1.post("/debug/probe", dependencies=[Depends(verify_token)])
    async def suite_debug_probe(req: ProbeOriginRequest, request: Request) -> dict[str, Any]:
        client: TunnelClient | None = getattr(request.app.state, "tunnel_client", None)
        if client is None:
            return {"ok": False, "detail": "tunnel_client 未初始化"}
        return await client.probe_origin(url=req.url, namespace=req.namespace)

    suite_v1.include_router(gemini_router)
    suite_v1.include_router(boss_router)
    suite_v1.include_router(taobao_router)
    app.include_router(suite_v1)
    app.mount("/", mcp_app)
    return app
