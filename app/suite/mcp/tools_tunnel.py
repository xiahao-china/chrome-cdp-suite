# 统一调试域 MCP 工具注册（代理 19000 底座）。

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from app.suite.mcp.server import SuiteMcpServices, require_svc


# 向 MCPServer 注册 19000 底座诊断、列页签、刷新命名空间与探活 4 个工具
def register_tunnel_tools(server: MCPServer, svc: SuiteMcpServices) -> None:
    @server.tool()
    async def tunnel_debug_overview(error_limit: int = 30) -> dict[str, Any]:
        """查看共享 19000 隧道 CDP 连接状态、命名空间页签池、冷却倒计时与最近日志。"""
        client = require_svc(svc.tunnel_client, "tunnel_client")
        return await client.debug_overview(error_limit=error_limit)

    @server.tool()
    async def tunnel_list_tabs(namespace: str | None = None) -> dict[str, Any]:
        """列出共享 CDP 隧道中全部或指定命名空间（gemini/taobao/boss）的自建标签页。"""
        client = require_svc(svc.tunnel_client, "tunnel_client")
        return await client.list_tabs(namespace=namespace)

    @server.tool()
    async def tunnel_refresh_namespace(
        namespace: str,
        session_key: str | None = None,
        url: str | None = None,
        reset_breaker: bool = False,
    ) -> dict[str, Any]:
        """刷新或清理指定命名空间的自建标签页，可选复位防踢熔断器。"""
        client = require_svc(svc.tunnel_client, "tunnel_client")
        return await client.refresh_tab(
            namespace=namespace,
            session_key=session_key,
            url=url,
            reset_breaker=reset_breaker,
        )

    @server.tool()
    async def tunnel_probe_origin(url: str, namespace: str = "debug") -> dict[str, Any]:
        """用临时标签页只读探测目标 origin 连通性与标题。"""
        client = require_svc(svc.tunnel_client, "tunnel_client")
        return await client.probe_origin(url=url, namespace=namespace)
