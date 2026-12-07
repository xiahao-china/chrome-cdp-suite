# 兼容 Facade：重导出 app.mcp 中的 FastMCP 构造器与统一工具目录。

from app.mcp import (
    INSTRUCTIONS,
    SUITE_TOOL_NAMES,
    SuiteMcpServices,
    build_suite_mcp,
    build_suite_mcp_app,
)

__all__ = [
    "INSTRUCTIONS",
    "SUITE_TOOL_NAMES",
    "SuiteMcpServices",
    "build_suite_mcp",
    "build_suite_mcp_app",
]
