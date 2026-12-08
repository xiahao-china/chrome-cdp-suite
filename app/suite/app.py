# 三合一能力中枢 FastAPI 主入口（默认监听 127.0.0.1:19100）：
# 挂载 Gemini Web + BOSS 直聘 + 淘宝 + 统一调试 REST 路由与全量 /mcp 工具集；
# 全部浏览器/CDP 交互通过 TunnelClient 复用独立持久化 19000 隧道进程：
# 关闭本中枢服务时仅释放各自命名空间自建标签页，绝不关闭 19000 隧道与用户 Chrome！

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Query, Request

from app.core.config import settings
from app.core.security import BearerAuthASGIMiddleware, LocalOnlyMiddleware, verify_token
from app.suite.client.tunnel_adapters import BossTunnelBrowserManager, GeminiTunnelBrowserManager
from app.suite.client.tunnel_client import TunnelClient, TunnelClientError
from app.suite.mcp import SuiteMcpServices, build_suite_mcp, build_suite_mcp_app
from app.suite.modules.boss.api.router import router as boss_router
from app.suite.modules.boss.driver.driver import BossDriver
from app.suite.modules.boss.risk.throttle import RequestThrottle
from app.suite.modules.boss.service.service import BossService
from app.suite.modules.gemini.api.router import router as gemini_router
from app.suite.modules.gemini.service.session_service import SessionService
from app.suite.modules.gemini.service.task_queue import TaskQueue
from app.suite.modules.gemini.service.task_runner import TaskRunner
from app.suite.modules.gemini.service.task_service import TaskService
from app.suite.modules.gemini.storage.db import init_db
from app.suite.modules.taobao.api.router import router as taobao_router
from app.suite.modules.taobao.dom.dom_service import TaobaoDomService
from app.suite.modules.taobao.media.media_service import TaobaoMediaService
from app.tunnel.schemas.tunnel import ProbeOriginRequest, ResetBreakerRequest


# 构建 19100 三合一能力中枢 FastAPI 应用实例：
# - enable_services=False 时跳过真实隧道/数据库初始化，便于离线路由单测
# - tunnel_client_override / taobao_service_override 允许测试注入 Mock 实现
def create_suite_app(
    *,
    enable_services: bool = True,
    tunnel_client_override: TunnelClient | None = None,
    taobao_service_override: Any | None = None,
) -> FastAPI:
    # 创建统一的 MCP 服务依赖容器与 Streamable HTTP ASGI 子应用（外层套 Bearer 鉴权）
    mcp_services = SuiteMcpServices()
    mcp_server = build_suite_mcp(mcp_services)
    mcp_app = BearerAuthASGIMiddleware(build_suite_mcp_app(mcp_server))

    # FastAPI 生命周期管理：负责按序初始化三大业务模块，并在关闭时逆序释放资源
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

                # 0. 创建并校验 19000 隧道 HTTP 客户端（所有业务底层均经由它驱动浏览器）
                tunnel_client = tunnel_client_override or TunnelClient(
                    base_url=settings.tunnel_base_url,
                    token=settings.api_token,
                    timeout=90.0,
                )
                await tunnel_client.ensure_running()
                app.state.tunnel_client = tunnel_client

                # 1. 初始化 Gemini Web 模块（SQLite + TaskQueue + TaskRunner + 页签管理器）
                gemini_db = await init_db(settings.gemini_db_path)
                app.state.gemini_db = gemini_db
                gemini_browser = GeminiTunnelBrowserManager(
                    tunnel_client,
                    gemini_url=settings.gemini_url,
                )
                await gemini_browser.connect()
                app.state.gemini_browser = gemini_browser

                # 启动异步任务队列并恢复上次异常中断的未完成任务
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

                # 3. 初始化淘宝纯 DOM 自动化服务与买家晒图媒体服务
                taobao_service = taobao_service_override or TaobaoDomService(
                    tunnel_client=tunnel_client,
                    runtime_dir=settings.data_path / "taobao_runtime",
                )
                taobao_media_service = TaobaoMediaService(
                    tunnel_client=tunnel_client,
                    runtime_dir=settings.data_path / "taobao_runtime",
                )
                app.state.taobao_service = taobao_service
                app.state.taobao_media_service = taobao_media_service

                # 4. 将全部业务服务实例注入统一 MCP 服务容器，供 /mcp 工具调用
                mcp_services.tunnel_client = tunnel_client
                mcp_services.gemini_task = gemini_task_service
                mcp_services.gemini_session = gemini_session_service
                mcp_services.boss = boss_service
                mcp_services.taobao = taobao_service
                mcp_services.taobao_media = taobao_media_service
            except Exception:
                # 任意初始化环节失败时，按逆序安全回滚已创建的后台协程、页签与连接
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
            # 启动 MCP Streamable HTTP 会话管理器，进入服务运行态
            async with mcp_server.session_manager.run():
                yield
        finally:
            # 服务优雅退出：清空 MCP 依赖并逆序释放业务资源（不触碰 19000 底座进程）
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
    # 强制校验 Host/Origin 为本机白名单，防止 DNS 重绑定攻击
    app.add_middleware(LocalOnlyMiddleware)

    suite_v1 = APIRouter(prefix="/api/v1")

    # 聚合健康检查（无需鉴权）：汇总 19000 隧道底座与 Gemini/BOSS/淘宝三大能力就绪状态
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
        taobao_svc = getattr(request.app.state, "taobao_service", None)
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

    # 统一调试全景代理（转发至 19000 底座 GET /api/v1/debug，受 Bearer Token 保护）
    @suite_v1.get("/debug", dependencies=[Depends(verify_token)])
    async def suite_debug_overview(
        request: Request,
        error_limit: int = Query(default=30, ge=1, le=200),
    ) -> dict[str, Any]:
        client: TunnelClient | None = getattr(request.app.state, "tunnel_client", None)
        if client is None:
            return {"ok": False, "detail": "tunnel_client 未初始化"}
        return await client.debug_overview(error_limit=error_limit)

    # 查询 19000 底座当前托管的标签页列表（可按 namespace 过滤）
    @suite_v1.get("/debug/tabs", dependencies=[Depends(verify_token)])
    async def suite_debug_tabs(
        request: Request,
        namespace: str | None = Query(default=None),
    ) -> dict[str, Any]:
        client: TunnelClient | None = getattr(request.app.state, "tunnel_client", None)
        if client is None:
            return {"ok": False, "detail": "tunnel_client 未初始化"}
        return await client.list_tabs(namespace=namespace)

    # 手动重置指定命名空间的熔断器/冷却状态（用于排障恢复）
    @suite_v1.post("/debug/reset-breaker", dependencies=[Depends(verify_token)])
    async def suite_debug_reset_breaker(
        req: ResetBreakerRequest, request: Request
    ) -> dict[str, Any]:
        client: TunnelClient | None = getattr(request.app.state, "tunnel_client", None)
        if client is None:
            return {"ok": False, "detail": "tunnel_client 未初始化"}
        return await client.reset_breaker(namespace=req.namespace)

    # 通过 19000 底座对指定源站发起只读连通性探活（检查登录态/风控/网络）
    @suite_v1.post("/debug/probe", dependencies=[Depends(verify_token)])
    async def suite_debug_probe(req: ProbeOriginRequest, request: Request) -> dict[str, Any]:
        client: TunnelClient | None = getattr(request.app.state, "tunnel_client", None)
        if client is None:
            return {"ok": False, "detail": "tunnel_client 未初始化"}
        return await client.probe_origin(url=req.url, namespace=req.namespace)

    # 挂载三大业务 REST 子路由与根目录下的统一 MCP ASGI 应用（/mcp）
    suite_v1.include_router(gemini_router)
    suite_v1.include_router(boss_router)
    suite_v1.include_router(taobao_router)
    app.include_router(suite_v1)
    app.mount("/", mcp_app)
    return app
