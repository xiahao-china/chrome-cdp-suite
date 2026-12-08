# Gemini Web 模块路由：挂载于 /api/v1/gemini/*
# 提供健康检查、异步任务提交/状态/结果/取消，以及多会话管理（列表/新建/绑定/历史/清理/关闭）。

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.core.config import settings
from app.core.security import verify_token
from app.suite.modules.gemini.api.schemas import (
    BatchStatusRequest,
    SessionActionResponse,
    SessionAttachRequest,
    SessionCreateRequest,
    SessionInfo,
    TaskResultResponse,
    TaskStatusItem,
    TaskSubmitRequest,
    TaskSubmitResponse,
)
from app.suite.modules.gemini.driver.driver import GeminiDriver

router = APIRouter(prefix="/gemini", tags=["Gemini"])


# 从 app.state 获取已初始化的 Gemini 任务服务，未就绪时返回 503
def _require_task_service(request: Request):
    svc = getattr(request.app.state, "gemini_task_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="Gemini TaskService 尚未就绪")
    return svc


# 从 app.state 获取已初始化的 Gemini 会话服务，未就绪时返回 503
def _require_session_service(request: Request):
    svc = getattr(request.app.state, "gemini_session_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="Gemini SessionService 尚未就绪")
    return svc


# Gemini 模块健康检查（免鉴权）：探测 CDP 连接、SQLite 连通性、队列积压与登录态
@router.get("/health")
async def gemini_health(request: Request) -> dict:
    browser = getattr(request.app.state, "gemini_browser", None)
    db = getattr(request.app.state, "gemini_db", None)
    queue = getattr(request.app.state, "gemini_queue", None)

    cdp_connected = getattr(browser, "connected", None)
    queue_size = queue.qsize() if queue is not None else None
    pool = browser.pool_stats() if browser is not None and hasattr(browser, "pool_stats") else None

    # 轻量 SQL 探活，确认本地任务数据库可读写
    db_ok: bool | None = None
    if db is not None:
        try:
            cur = await db.conn.execute("SELECT 1")
            await cur.fetchone()
            db_ok = True
        except Exception:
            db_ok = False

    # 若已有活跃 Gemini 标签页，尝试在 2 秒内读取网页登录态
    logged_in: bool | None = None
    if browser is not None and cdp_connected and hasattr(browser, "list_gemini_pages"):
        try:
            pages = browser.list_gemini_pages()
            if pages:
                state = await asyncio.wait_for(GeminiDriver(pages[0]).check_state(), timeout=2.0)
                logged_in = state.logged_in
        except Exception:
            logged_in = None

    return {
        "status": "ok",
        "module": "gemini",
        "cdp_connected": cdp_connected,
        "logged_in": logged_in,
        "queue_size": queue_size,
        "db_ok": db_ok,
        "pool": pool,
    }


# 提交异步 Gemini 提问任务（立即返回 202 与 task_id，由后台 TaskRunner 消费执行）
@router.post(
    "/tasks",
    response_model=TaskSubmitResponse,
    status_code=202,
    dependencies=[Depends(verify_token)],
)
async def gemini_submit_task(req: TaskSubmitRequest, request: Request) -> TaskSubmitResponse:
    task_id = await _require_task_service(request).submit(req)
    return TaskSubmitResponse(task_id=task_id)


# 批量查询多个任务的当前状态（queued / running / done / failed / cancelled）
@router.post(
    "/tasks/status",
    response_model=list[TaskStatusItem],
    dependencies=[Depends(verify_token)],
)
async def gemini_get_task_status(
    req: BatchStatusRequest, request: Request
) -> list[TaskStatusItem]:
    return await _require_task_service(request).get_status(req.task_ids)


# 获取单条已完成任务的最终回答内容（Markdown / 代码块）与下载文件清单
@router.get(
    "/tasks/{task_id}/result",
    response_model=TaskResultResponse,
    dependencies=[Depends(verify_token)],
)
async def gemini_get_task_result(task_id: str, request: Request) -> TaskResultResponse:
    return await _require_task_service(request).get_result(task_id)


# 取消排队中或正在生成的任务（触发 cancel_event 中断轮询）
@router.post(
    "/tasks/{task_id}/cancel",
    response_model=TaskStatusItem,
    dependencies=[Depends(verify_token)],
)
async def gemini_cancel_task(task_id: str, request: Request) -> TaskStatusItem:
    return await _require_task_service(request).cancel(task_id)


# 列出本地记录的会话；include_closed 含已关闭会话，include_web 同步抓取网页侧边栏对话列表
@router.get(
    "/sessions",
    response_model=SessionActionResponse,
    dependencies=[Depends(verify_token)],
)
async def gemini_list_sessions(
    request: Request,
    include_closed: bool = Query(default=False),
    include_web: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
) -> SessionActionResponse:
    data = await _require_session_service(request).list_sessions(
        include_closed=include_closed, include_web=include_web, limit=limit
    )
    return SessionActionResponse(
        action="list",
        ok=True,
        sessions=data["sessions"],
        web_conversations=data["web_conversations"],
    )


# 显式新建一个 Gemini 会话记录（分配 thread_id 与默认模型档位）
@router.post(
    "/sessions",
    response_model=SessionInfo,
    status_code=201,
    dependencies=[Depends(verify_token)],
)
async def gemini_create_session(req: SessionCreateRequest, request: Request) -> SessionInfo:
    return await _require_session_service(request).create(req)


# 将已有的 Gemini 网页对话 URL 纳管绑定为一个本地 thread_id
@router.post(
    "/sessions/attach",
    response_model=SessionInfo,
    dependencies=[Depends(verify_token)],
)
async def gemini_attach_session(req: SessionAttachRequest, request: Request) -> SessionInfo:
    return await _require_session_service(request).attach(req)


# 清理超过闲置阈值（idle_session_minutes）的旧会话及其占用的标签页
@router.post(
    "/sessions/cleanup",
    response_model=SessionActionResponse,
    dependencies=[Depends(verify_token)],
)
async def gemini_cleanup_sessions(request: Request) -> SessionActionResponse:
    return await _require_session_service(request).cleanup_idle(settings.idle_session_minutes)


# 提取指定会话在网页中的多轮历史对话记录
@router.get(
    "/sessions/{thread_id}/history",
    response_model=SessionActionResponse,
    dependencies=[Depends(verify_token)],
)
async def gemini_get_session_history(thread_id: str, request: Request) -> SessionActionResponse:
    data = await _require_session_service(request).get_history(thread_id)
    return SessionActionResponse(
        action="history",
        ok=True,
        thread_id=data["thread_id"],
        url=data.get("url"),
        topic=data.get("topic"),
        turns=data["turns"],
    )


# 关闭指定会话并释放其绑定的标签页（关闭后无法再向该 thread_id 提交新任务）
@router.delete(
    "/sessions/{thread_id}",
    response_model=SessionActionResponse,
    dependencies=[Depends(verify_token)],
)
async def gemini_close_session(thread_id: str, request: Request) -> SessionActionResponse:
    return await _require_session_service(request).close(thread_id)
