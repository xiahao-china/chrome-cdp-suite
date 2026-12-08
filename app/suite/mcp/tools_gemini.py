# Gemini Web 能力域 MCP 工具注册。

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from app.core.config import settings
from app.suite.mcp.server import SuiteMcpServices, call_http_tool, require_svc
from app.suite.modules.gemini.api.schemas import (
    ChatMode,
    ResultMode,
    SessionAction,
    SessionActionResponse,
    SessionAttachRequest,
    SessionCreateRequest,
    TaskSubmitRequest,
    TaskSubmitResponse,
)


# 向 MCPServer 注册 Gemini 任务提交、状态、结果与会话管理 4 个工具
def register_gemini_tools(server: MCPServer, svc: SuiteMcpServices) -> None:
    @server.tool()
    async def gemini_submit_task(
        prompt: str,
        model_tier: str | None = None,
        thread_id: str | None = None,
        topic: str | None = None,
        mode: ResultMode = "markdown",
        attachments: list[str] | None = None,
        chat_mode: ChatMode | None = None,
        download_dir: str | None = None,
    ) -> dict[str, Any]:
        """提交异步子任务给网页版 Gemini，立即返回 task_id。"""
        task_svc = require_svc(svc.gemini_task, "gemini_task_service")
        req = TaskSubmitRequest(
            prompt=prompt,
            model_tier=model_tier,
            thread_id=thread_id,
            topic=topic,
            mode=mode,
            attachments=attachments,
            chat_mode=chat_mode,
            download_dir=download_dir,
        )
        task_id = await call_http_tool(task_svc.submit(req))
        return TaskSubmitResponse(task_id=task_id).model_dump()

    @server.tool()
    async def gemini_get_task_status(task_ids: list[str]) -> list[dict[str, Any]]:
        """批量查询 Gemini 异步子任务状态。"""
        task_svc = require_svc(svc.gemini_task, "gemini_task_service")
        items = await task_svc.get_status(task_ids)
        return [item.model_dump() for item in items]

    @server.tool()
    async def gemini_get_task_result(task_id: str) -> dict[str, Any]:
        """获取已完成 Gemini 子任务正文与生成附件信息。"""
        task_svc = require_svc(svc.gemini_task, "gemini_task_service")
        res = await call_http_tool(task_svc.get_result(task_id))
        return res.model_dump()

    @server.tool()
    async def gemini_manage_session(
        action: SessionAction,
        thread_id: str | None = None,
        topic: str | None = None,
        model_tier: str | None = None,
        target: str | None = None,
        include_closed: bool = False,
        include_web: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        """管理 Gemini 对话会话：create/list/attach/history/close/cleanup。"""
        sess_svc = require_svc(svc.gemini_session, "gemini_session_service")

        # 按 action 分发执行 Gemini 会话创建/列举/绑定/历史/关闭/清理
        async def _dispatch() -> dict[str, Any]:
            if action == "create":
                info = await sess_svc.create(
                    SessionCreateRequest(topic=topic, model_tier=model_tier)
                )
                return SessionActionResponse(
                    action="create",
                    ok=True,
                    thread_id=info.thread_id,
                    url=info.url,
                    topic=info.topic,
                    reused=info.reused,
                ).model_dump()
            if action == "list":
                data = await sess_svc.list_sessions(
                    include_closed=include_closed, include_web=include_web, limit=limit
                )
                return SessionActionResponse(
                    action="list",
                    ok=True,
                    sessions=data["sessions"],
                    web_conversations=data["web_conversations"],
                ).model_dump()
            if action == "attach":
                if not target:
                    raise ValueError("action='attach' 时必须传 target")
                info = await sess_svc.attach(
                    SessionAttachRequest(target=target, topic=topic, model_tier=model_tier)
                )
                return SessionActionResponse(
                    action="attach",
                    ok=True,
                    thread_id=info.thread_id,
                    url=info.url,
                    topic=info.topic,
                    reused=info.reused,
                ).model_dump()
            if action == "history":
                if not thread_id:
                    raise ValueError("action='history' 时必须传 thread_id")
                data = await sess_svc.get_history(thread_id)
                return SessionActionResponse(
                    action="history",
                    ok=True,
                    thread_id=data["thread_id"],
                    url=data.get("url"),
                    topic=data.get("topic"),
                    turns=data["turns"],
                ).model_dump()
            if action == "close":
                if not thread_id:
                    raise ValueError("action='close' 时必须传 thread_id")
                return (await sess_svc.close(thread_id)).model_dump()
            if action == "cleanup":
                return (await sess_svc.cleanup_idle(settings.idle_session_minutes)).model_dump()
            raise ValueError(f"不支持的会话动作: {action!r}")

        return await call_http_tool(_dispatch())
