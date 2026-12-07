# Gemini Web 模块路由：挂载于 /api/v1/gemini/*

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.core.config import settings
from app.core.security import verify_token
from app.modules.gemini.driver import GeminiDriver
from app.modules.gemini.schemas import (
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

router = APIRouter(prefix="/gemini", tags=["Gemini"])


def _require_task_service(request: Request):
    svc = getattr(request.app.state, "gemini_task_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="Gemini TaskService 尚未就绪")
    return svc


def _require_session_service(request: Request):
    svc = getattr(request.app.state, "gemini_session_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="Gemini SessionService 尚未就绪")
    return svc


# Gemini 模块状态检查（无需鉴权）
@router.get("/health")
async def gemini_health(request: Request) -> dict:
    browser = getattr(request.app.state, "gemini_browser", None)
    db = getattr(request.app.state, "gemini_db", None)
    queue = getattr(request.app.state, "gemini_queue", None)

    cdp_connected = getattr(browser, "connected", None)
    queue_size = queue.qsize() if queue is not None else None
    pool = browser.pool_stats() if browser is not None and hasattr(browser, "pool_stats") else None

    db_ok: bool | None = None
    if db is not None:
        try:
            cur = await db.conn.execute("SELECT 1")
            await cur.fetchone()
            db_ok = True
        except Exception:
            db_ok = False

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


@router.post(
    "/tasks",
    response_model=TaskSubmitResponse,
    status_code=202,
    dependencies=[Depends(verify_token)],
)
async def gemini_submit_task(req: TaskSubmitRequest, request: Request) -> TaskSubmitResponse:
    task_id = await _require_task_service(request).submit(req)
    return TaskSubmitResponse(task_id=task_id)


@router.post(
    "/tasks/status",
    response_model=list[TaskStatusItem],
    dependencies=[Depends(verify_token)],
)
async def gemini_get_task_status(
    req: BatchStatusRequest, request: Request
) -> list[TaskStatusItem]:
    return await _require_task_service(request).get_status(req.task_ids)


@router.get(
    "/tasks/{task_id}/result",
    response_model=TaskResultResponse,
    dependencies=[Depends(verify_token)],
)
async def gemini_get_task_result(task_id: str, request: Request) -> TaskResultResponse:
    return await _require_task_service(request).get_result(task_id)


@router.post(
    "/tasks/{task_id}/cancel",
    response_model=TaskStatusItem,
    dependencies=[Depends(verify_token)],
)
async def gemini_cancel_task(task_id: str, request: Request) -> TaskStatusItem:
    return await _require_task_service(request).cancel(task_id)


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


@router.post(
    "/sessions",
    response_model=SessionInfo,
    status_code=201,
    dependencies=[Depends(verify_token)],
)
async def gemini_create_session(req: SessionCreateRequest, request: Request) -> SessionInfo:
    return await _require_session_service(request).create(req)


@router.post(
    "/sessions/attach",
    response_model=SessionInfo,
    dependencies=[Depends(verify_token)],
)
async def gemini_attach_session(req: SessionAttachRequest, request: Request) -> SessionInfo:
    return await _require_session_service(request).attach(req)


@router.post(
    "/sessions/cleanup",
    response_model=SessionActionResponse,
    dependencies=[Depends(verify_token)],
)
async def gemini_cleanup_sessions(request: Request) -> SessionActionResponse:
    return await _require_session_service(request).cleanup_idle(settings.idle_session_minutes)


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


@router.delete(
    "/sessions/{thread_id}",
    response_model=SessionActionResponse,
    dependencies=[Depends(verify_token)],
)
async def gemini_close_session(thread_id: str, request: Request) -> SessionActionResponse:
    return await _require_session_service(request).close(thread_id)
