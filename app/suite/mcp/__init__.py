# 统一能力中枢 FastMCP 聚合包（显式静态导入四个工具子模块，确保 PyInstaller 零遗漏打包）。

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from app.suite.mcp.server import (
    INSTRUCTIONS,
    SUITE_TOOL_NAMES,
    SuiteMcpServices,
    build_suite_mcp_app,
)
from app.suite.mcp.tools_boss import register_boss_tools
from app.suite.mcp.tools_gemini import register_gemini_tools
from app.suite.mcp.tools_taobao import register_taobao_tools
from app.suite.mcp.tools_tunnel import register_tunnel_tools


# 组装 19100 三合一统一 MCPServer 并注册全部 22 个业务与调试工具
def build_suite_mcp(services: SuiteMcpServices | None = None) -> MCPServer:
    svc = services if services is not None else SuiteMcpServices()
    server = MCPServer(name="chrome-cdp-suite", instructions=INSTRUCTIONS)
    register_tunnel_tools(server, svc)
    register_gemini_tools(server, svc)
    register_boss_tools(server, svc)
    register_taobao_tools(server, svc)
    return server


__all__ = [
    "INSTRUCTIONS",
    "SUITE_TOOL_NAMES",
    "SuiteMcpServices",
    "build_suite_mcp",
    "build_suite_mcp_app",
]
