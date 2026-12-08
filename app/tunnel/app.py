# 19000 持久化 CDP 隧道底座 FastAPI 主入口：
# 挂载通用隧道原语（/api/v1）、淘宝零代码兼容层（/compat/taobao）与底座调试 MCP（/mcp）。
# lifespan 初始化与逆序释放约定：
# 1. 创建 RingLogBuffer 并挂载到 app logger，实时收集 WARNING/ERROR 供调试面板读取
# 2. 创建唯一持久化 TunnelEngine（Patchright connect_over_cdp），绝不因单个业务客户端退出而关闭
# 3. 装配 TunnelService 与 TaobaoCompatService，注入 app.state 与 McpServices
# 4. 启动 mcp_server.session_manager.run()（Streamable HTTP 必需）
# 5. 优雅退出时仅关闭各命名空间自建标签页并停止 Patchright driver，绝不调用 browser.close()

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from app.core.config import settings
from app.core.log_buffer import RingBufferLogHandler, RingLogBuffer
from app.core.security import BearerAuthASGIMiddleware, LocalOnlyMiddleware
from app.core.win_shutdown import register_shutdown_hook
from app.tunnel.api import mcp as mcp_api
from app.tunnel.api.compat_taobao import router as taobao_compat_router
from app.tunnel.api.v1 import api_router
from app.tunnel.engine.tunnel_engine import TunnelEngine
from app.tunnel.services.taobao_compat_service import TaobaoCompatService
from app.tunnel.services.tunnel_service import TunnelService


# 构建 19000 隧道底座 FastAPI 应用：
# - enable_services=False 时跳过真实 CDP 连接，供离线路由单测使用
# - engine_override 允许测试注入伪造的 TunnelEngine
# - cold_start_sleep_s 控制淘宝兼容层首次打开 Worker 页后的冷启动等待秒数
def create_app(
    *,
    enable_services: bool = True,
    engine_override: TunnelEngine | None = None,
    cold_start_sleep_s: float = 2.0,
) -> FastAPI:
    # 创建底座专用的 4 工具只读调试 MCP 服务，外层套 Bearer Token 鉴权中间件
    mcp_services = mcp_api.McpServices()
    mcp_server = mcp_api.build_mcp(mcp_services)
    mcp_app = BearerAuthASGIMiddleware(mcp_api.build_mcp_app(mcp_server))

    # 管理持久化 CDP 底座、日志环形缓冲与 MCP 会话管理器生命周期
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine: TunnelEngine | None = None
        log_handler: RingBufferLogHandler | None = None
        app_logger = logging.getLogger("app")

        if enable_services:
            try:
                settings.data_path.mkdir(parents=True, exist_ok=True)
                settings.download_path.mkdir(parents=True, exist_ok=True)

                # 1. 建立唯一持久化 Patchright CDP 长连接（首次连接可能触发 Chrome 授权弹窗）
                if engine_override is not None:
                    engine = engine_override
                else:
                    log_buf = RingLogBuffer(capacity=settings.debug_log_capacity)
                    engine = TunnelEngine(cfg=settings, log_buffer=log_buf)
                    await engine.connect()

                # 2. 将 WARNING 及以上日志同步写入内存环形缓冲，供 GET /api/v1/debug 排查
                log_handler = RingBufferLogHandler(engine.log_buffer, level=logging.WARNING)
                app_logger.addHandler(log_handler)

                # 3. 装配通用隧道业务服务与淘宝旧版兼容服务，并注入 app.state 与 MCP 容器
                tunnel_service = TunnelService(engine, download_root=settings.download_path)
                taobao_compat_service = TaobaoCompatService(
                    engine,
                    cold_start_sleep_s=cold_start_sleep_s,
                )

                app.state.engine = engine
                app.state.tunnel_service = tunnel_service
                app.state.taobao_compat_service = taobao_compat_service
                mcp_services.tunnel = tunnel_service
                if engine_override is None:
                    main_loop = asyncio.get_running_loop()

                    # Windows 控制台关闭/注销兜底钩子：在 3 秒内尝试安全关闭所有自建标签页
                    def _cleanup_on_exit() -> None:
                        if engine is None or main_loop.is_closed():
                            return
                        with suppress(Exception):
                            fut = asyncio.run_coroutine_threadsafe(
                                engine.close_owned_tabs(), main_loop
                            )
                            fut.result(timeout=3.0)

                    register_shutdown_hook(_cleanup_on_exit)
            except Exception:
                # 初始化失败时清理日志钩子并安全脱离浏览器（不关闭用户 Chrome）
                if log_handler is not None:
                    app_logger.removeHandler(log_handler)
                if engine is not None and engine_override is None:
                    with suppress(Exception):
                        await engine.close()
                raise

        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            mcp_services.tunnel = None
            if log_handler is not None:
                app_logger.removeHandler(log_handler)
            if engine is not None and engine_override is None:
                with suppress(Exception):
                    # 仅关闭各命名空间自建标签页并停止 Patchright，绝不关闭用户日常 Chrome
                    await engine.close()

    app = FastAPI(title="Chrome CDP Tunnel", version="0.1.0", lifespan=lifespan)
    app.state.mcp = mcp_server
    app.state.mcp_services = mcp_services
    # 强制校验本机 Host/Origin 白名单，防止 DNS 重绑定攻击
    app.add_middleware(LocalOnlyMiddleware)
    app.include_router(api_router, prefix="/api/v1")
    app.include_router(taobao_compat_router)
    # streamable_http_path="/mcp" 且挂到根路径 "/"，避免 POST /mcp 触发 307 重定向
    app.mount("/", mcp_app)
    return app


# ASGI 默认应用实例，供 uvicorn app.tunnel.app:app 直接加载
app = create_app()
