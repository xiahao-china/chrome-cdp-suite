# 统一调试 MCP 入口（Streamable HTTP，挂载于 /mcp）：
# 对外暴露 4 个统一调试与诊断工具（严格隔离于具体业务写操作）：
# - tunnel_debug_overview     : 全景诊断（CDP、active_port 摘要、冷却/熔断与错误）
# - tunnel_list_tabs          : 列出所有或指定命名空间的自建标签页 URL / 年龄 / 请求次数
# - tunnel_refresh_namespace  : 刷新或清理指定命名空间的自建标签页，可选复位防踢熔断器
# - tunnel_probe_origin       : 使用临时只读标签页探测目标 origin 连通性与页面标题

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer

from app.core.config import settings
from app.core.security import mcp_transport_security
from app.tunnel.schemas.tunnel import TabRefreshRequest

# 提供给 MCP 客户端的统一调试操作说明
INSTRUCTIONS = (
    "Chrome CDP 持久隧道底座统一调试工具集。"
    "可使用 tunnel_debug_overview 查看底层 Patchright CDP 连接状态、各命名空间"
    "（gemini / taobao / boss / 自定义）自建标签页、冷却倒计时、防踢熔断器与最近错误日志；"
    "使用 tunnel_list_tabs 按命名空间列出活跃标签页；"
    "使用 tunnel_refresh_namespace 刷新指定命名空间或复位熔断器；"
    "使用 tunnel_probe_origin 临时探测指定站点的连通性与标题。"
)

# 对外暴露的 MCP 调试工具名列表
TOOL_NAMES = (
    "tunnel_debug_overview",
    "tunnel_list_tabs",
    "tunnel_refresh_namespace",
    "tunnel_probe_origin",
)


# 每个 FastAPI / MCPServer 实例独享的服务容器，由 lifespan 注入
@dataclass
class McpServices:
    tunnel: Any = None


# 校验依赖服务是否已在 lifespan 中初始化
def _require_service(service: Any, name: str) -> Any:
    if service is None:
        raise RuntimeError(f"{name} 未初始化")
    return service


# 每次 create_app 新建独立 MCPServer，避免多实例共享全局状态
def build_mcp(services: McpServices | None = None) -> MCPServer:
    svc = services if services is not None else McpServices()
    server = MCPServer(name="chrome-cdp-tunnel", instructions=INSTRUCTIONS)

    # MCP 调试工具 1：获取隧道底座全景诊断快照
    @server.tool()
    async def tunnel_debug_overview(error_limit: int = 30) -> dict[str, Any]:
        """查看 CDP 连接、active_port 摘要、各命名空间页签/冷却/熔断与最近错误日志。"""
        tunnel_svc = _require_service(svc.tunnel, "tunnel_service")
        return tunnel_svc.get_debug_overview(error_limit=error_limit)

    # MCP 调试工具 2：列出所有或指定命名空间的自建标签页
    @server.tool()
    async def tunnel_list_tabs(namespace: str | None = None) -> dict[str, Any]:
        """列出共享 CDP 隧道中全部或指定命名空间（gemini / taobao / boss）的自建标签页清单。"""
        tunnel_svc = _require_service(svc.tunnel, "tunnel_service")
        return tunnel_svc.list_tabs(namespace=namespace)

    # MCP 调试工具 3：刷新指定命名空间标签页并可选复位防踢熔断器
    @server.tool()
    async def tunnel_refresh_namespace(
        namespace: str,
        session_key: str | None = None,
        url: str | None = None,
        reset_breaker: bool = False,
    ) -> dict[str, Any]:
        """刷新或清理指定命名空间的自建标签页；session_key 留空时清理该命名空间全部自建页。"""
        tunnel_svc = _require_service(svc.tunnel, "tunnel_service")
        req = TabRefreshRequest(
            namespace=namespace,
            session_key=session_key,
            url=url,
            reset_breaker=reset_breaker,
        )
        try:
            return await tunnel_svc.refresh_tab(req)
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    # MCP 调试工具 4：临时只读探测目标 origin 连通性与页面标题
    @server.tool()
    async def tunnel_probe_origin(url: str, namespace: str = "debug") -> dict[str, Any]:
        """用临时标签页只读探测目标 origin 的状态码、最终 URL 与标题并自动关闭。"""
        tunnel_svc = _require_service(svc.tunnel, "tunnel_service")
        try:
            return await tunnel_svc.probe_origin(url=url, namespace=namespace)
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    return server


# 返回 Streamable HTTP ASGI 应用，供 main.py 挂载到根路径 "/"（对外路径为 /mcp）
def build_mcp_app(server: MCPServer):
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=mcp_transport_security(),
        host=settings.host,
    )
