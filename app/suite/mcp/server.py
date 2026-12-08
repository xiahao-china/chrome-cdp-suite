# 三合一统一能力中枢 MCP 服务端骨架与公共辅助方法：
# 声明全部 22 个 MCP 工具清单、服务依赖注入容器，以及 Streamable HTTP 挂载构造器。

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from app.core.config import settings
from app.core.security import mcp_transport_security

# 暴露给外部 AI 客户端（Cursor / Claude / Gemini CLI 等）的 MCP 系统使用说明
INSTRUCTIONS = (
    "Chrome CDP 三合一全能本地桥接中枢（底层共享 19000 持久 CDP 隧道，零重复弹窗）："
    "1) Gemini：gemini_submit_task 提交重推理/代码设计子任务，gemini_get_task_status 轮询，"
    "gemini_get_task_result 取结果，gemini_manage_session 管会话；"
    "2) BOSS 直聘（只读）：boss_get_status / boss_search_jobs / "
    "boss_get_job_detail / boss_clear_risk_lock；"
    "3) 淘宝（当前 Chrome 窗口 DOM 操作）：taobao_search / taobao_specs / taobao_detail / "
    "taobao_shop_search / taobao_orders / taobao_cart_list / taobao_cart_add / "
    "taobao_cart_remove / taobao_review_pictures / taobao_clear_risk_lock；"
    "4) 调试排障：tunnel_debug_overview / tunnel_list_tabs / "
    "tunnel_refresh_namespace / tunnel_probe_origin。"
)

# 统一对外注册的全部 22 个 MCP 工具名称白名单（用于自检与单测断言）
SUITE_TOOL_NAMES = (
    "tunnel_debug_overview",
    "tunnel_list_tabs",
    "tunnel_refresh_namespace",
    "tunnel_probe_origin",
    "gemini_submit_task",
    "gemini_get_task_status",
    "gemini_get_task_result",
    "gemini_manage_session",
    "boss_get_status",
    "boss_search_jobs",
    "boss_get_job_detail",
    "boss_clear_risk_lock",
    "taobao_health",
    "taobao_search",
    "taobao_specs",
    "taobao_detail",
    "taobao_shop_search",
    "taobao_orders",
    "taobao_cart_list",
    "taobao_cart_add",
    "taobao_cart_remove",
    "taobao_review_pictures",
    "taobao_clear_risk_lock",
)


# 延迟注入的业务服务容器：在 suite_main.lifespan 初始化完毕后由外部填充，退出时清空
@dataclass
class SuiteMcpServices:
    tunnel_client: Any = None
    gemini_task: Any = None
    gemini_session: Any = None
    boss: Any = None
    taobao: Any = None
    taobao_media: Any = None


# 校验某项业务服务已完成初始化，未就绪时抛出明确提示
def require_svc(svc: Any, name: str) -> Any:
    if svc is None:
        raise RuntimeError(f"{name} 尚未初始化")
    return svc


# 将业务层抛出的 FastAPI HTTPException 统一转化为 MCP 规范可识别的 ToolError（保留完整错误详情）
async def call_http_tool(coro: Awaitable[Any]) -> Any:
    """将业务层的 HTTPException 统一转化为 MCP ToolError，透传状态码与错误说明。"""
    try:
        return await coro
    except HTTPException as exc:
        raise ToolError(f"HTTP {exc.status_code}: {exc.detail}") from exc


# 构建挂载于 /mcp 的 Streamable HTTP ASGI 应用（附加本机 DNS 重绑定防护）
def build_suite_mcp_app(server: MCPServer):
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=mcp_transport_security(),
        host=settings.suite_host,
    )


# 避免未使用 import 告警
_ = Callable
