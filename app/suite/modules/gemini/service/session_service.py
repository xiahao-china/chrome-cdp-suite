# 会话业务：负责新建/复用对话、列出本地与网页历史对话、绑定恢复已有对话、读取对话内容、关闭与清理。
# 经 engine/browser 操作标签页池，经 storage/repositories/sessions 落库。
# thread_id 统一由本地生成 UUID（或绑定网页对话时复用其真实 ID）并在建会话时立即落库，
# 网页发出首条消息产生真实链接后再回填 sessions.url，保证 tasks.thread_id 外键始终有效。

from __future__ import annotations

from contextlib import suppress
from uuid import uuid4

from fastapi import HTTPException

from app.suite.modules.gemini.api.schemas import (
    SessionActionResponse,
    SessionAttachRequest,
    SessionCreateRequest,
    SessionInfo,
)
from app.suite.modules.gemini.driver.driver import DomError, GeminiDriver
from app.suite.modules.gemini.storage.repositories import sessions as sessions_repo


# 会话管理业务服务
class SessionService:
    # 注入数据库封装、浏览器管理器与页面驱动工厂
    def __init__(self, db, browser, driver_factory=GeminiDriver) -> None:
        self.db = db
        self.browser = browser
        self._driver_factory = driver_factory

    # 创建新会话（若传入 topic 且 reuse_if_open=True 且存在未关闭会话则直接复用）
    async def create(self, req: SessionCreateRequest) -> SessionInfo:
        if req.topic and req.reuse_if_open:
            existing = await sessions_repo.get_open_by_topic(self.db.conn, req.topic)
            if existing is not None:
                async with self.db.write_tx() as conn:
                    await sessions_repo.touch(conn, existing["thread_id"])
                return SessionInfo(
                    thread_id=existing["thread_id"],
                    url=existing.get("url"),
                    model_tier=existing.get("model_tier") or req.model_tier,
                    topic=existing.get("topic"),
                    reused=True,
                )

        thread_id = uuid4().hex
        async with self.db.write_tx() as conn:
            await sessions_repo.upsert(
                conn,
                thread_id=thread_id,
                url=None,
                model_tier=req.model_tier,
                topic=req.topic,
            )

        try:
            async with self.browser.acquire_page(thread_id) as page:
                driver = self._driver_factory(page)
                await driver.new_chat()
                if req.model_tier:
                    await driver.switch_model(req.model_tier)
        except Exception:
            # 浏览器初始化失败时回收标签页并将刚落库的会话标为关闭
            with suppress(Exception):
                await self.browser.release_page(thread_id)
            async with self.db.write_tx() as conn:
                await sessions_repo.mark_closed(conn, thread_id)
            raise

        return SessionInfo(
            thread_id=thread_id,
            url=None,
            model_tier=req.model_tier,
            topic=req.topic,
            reused=False,
        )

    # 列举本地数据库会话，并按需拉取网页左侧边栏的历史对话列表
    async def list_sessions(
        self,
        *,
        include_closed: bool = False,
        include_web: bool = False,
        limit: int = 50,
    ) -> dict:
        local_rows = await sessions_repo.list_sessions(
            self.db.conn, include_closed=include_closed, limit=limit
        )
        web_convs: list[dict] | None = None
        if include_web:
            async with self.browser.acquire_page(None) as page:
                driver = self._driver_factory(page)
                items = await driver.list_conversations(limit=limit)
                web_convs = [
                    {
                        "thread_id": item.thread_id,
                        "title": item.title,
                        "href": item.href,
                        "active": item.active,
                    }
                    for item in items
                ]
        return {"sessions": local_rows, "web_conversations": web_convs}

    # 绑定/恢复已有对话（支持传入本地 thread_id、网页 ID、完整 URL 或标题关键字）
    async def attach(self, req: SessionAttachRequest) -> SessionInfo:
        target = req.target.strip()
        if not target:
            raise HTTPException(status_code=400, detail="target 不能为空")

        existing = await sessions_repo.get(self.db.conn, target)
        if existing is None and target.startswith("https://gemini.google.com/app/"):
            existing = await sessions_repo.get_by_url(self.db.conn, target)
        elif existing is None and target.startswith("/app/"):
            existing = await sessions_repo.get_by_url(
                self.db.conn, f"https://gemini.google.com{target}"
            )

        if existing is not None:
            async with self.db.write_tx() as conn:
                await sessions_repo.upsert(
                    conn,
                    thread_id=existing["thread_id"],
                    url=existing.get("url"),
                    model_tier=req.model_tier,
                    topic=req.topic,
                )
            updated = await sessions_repo.get(self.db.conn, existing["thread_id"])
            assert updated is not None
            return SessionInfo(
                thread_id=updated["thread_id"],
                url=updated.get("url"),
                model_tier=updated.get("model_tier"),
                topic=updated.get("topic"),
                reused=True,
            )

        try:
            async with self.browser.acquire_page(None) as page:
                driver = self._driver_factory(page)
                state = await driver.select_conversation(target)
                if not state.logged_in:
                    raise HTTPException(status_code=401, detail="Gemini 网页未登录")
        except DomError as exc:
            if exc.event_type == "conversation_not_found":
                raise HTTPException(status_code=404, detail=exc.detail) from exc
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        resolved_url = state.url
        web_id = (
            resolved_url.rstrip("/").split("/app/")[-1] if "/app/" in resolved_url else uuid4().hex
        )
        matched = await sessions_repo.get_by_url(self.db.conn, resolved_url)
        if matched is None:
            matched = await sessions_repo.get(self.db.conn, web_id)
        chosen_tid = matched["thread_id"] if matched is not None else web_id
        reused = matched is not None

        async with self.db.write_tx() as conn:
            await sessions_repo.upsert(
                conn,
                thread_id=chosen_tid,
                url=resolved_url,
                model_tier=req.model_tier,
                topic=req.topic,
            )
        saved = await sessions_repo.get(self.db.conn, chosen_tid)
        assert saved is not None
        return SessionInfo(
            thread_id=saved["thread_id"],
            url=saved.get("url"),
            model_tier=saved.get("model_tier"),
            topic=saved.get("topic"),
            reused=reused,
        )

    # 读取指定 thread_id 当前在网页端的多轮历史消息
    async def get_history(self, thread_id: str) -> dict:
        session = await sessions_repo.get(self.db.conn, thread_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"会话不存在: {thread_id}")

        async with self.browser.acquire_page(thread_id) as page:
            driver = self._driver_factory(page)
            state = await driver.check_state()
            if not state.logged_in:
                raise HTTPException(status_code=401, detail="Gemini 网页未登录")
            if session.get("url") and not state.url.startswith(session["url"]):
                state = await driver.select_conversation(session["url"])
            turns = await driver.extract_conversation()

        return {
            "thread_id": thread_id,
            "url": session.get("url") or state.url,
            "topic": session.get("topic"),
            "turns": [
                {
                    "index": t.index,
                    "role": t.role,
                    "text": t.text,
                    "code_blocks": t.code_blocks,
                }
                for t in turns
            ],
        }

    # 关闭指定会话：释放绑定标签页并在数据库中标记为已关闭
    async def close(self, thread_id: str) -> SessionActionResponse:
        session = await sessions_repo.get(self.db.conn, thread_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"会话不存在: {thread_id}")

        await self.browser.release_page(thread_id)
        async with self.db.write_tx() as conn:
            await sessions_repo.mark_closed(conn, thread_id)
        return SessionActionResponse(action="close", ok=True, thread_id=thread_id)

    # 批量清理超过空闲阈值的会话标签页并标记关闭
    async def cleanup_idle(self, idle_minutes: float) -> SessionActionResponse:
        idle_ids = await sessions_repo.list_idle(self.db.conn, idle_minutes)
        for tid in idle_ids:
            await self.browser.release_page(tid)
            async with self.db.write_tx() as conn:
                await sessions_repo.mark_closed(conn, tid)
        return SessionActionResponse(action="cleanup", ok=True, cleaned=len(idle_ids))
