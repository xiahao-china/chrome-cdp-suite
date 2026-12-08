# sessions 表数据访问（阶段一实现）。
# 约定：thread_id 由本地生成 UUID（新建会话或新对话首跑时立即落库），
# Gemini 网页生成真实链接后再通过 update_url 写回 sessions.url，避免触发外键冲突。

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.suite.modules.gemini.storage.db import utc_now_iso


# 新增或更新会话记录，并刷新活跃时间与打开状态
async def upsert(
    conn, *, thread_id: str, url: str | None, model_tier: str | None, topic: str | None
) -> None:
    now = utc_now_iso()
    await conn.execute(
        """
        INSERT INTO sessions (
            thread_id, url, model_tier, topic, is_open, created_at, last_active_at
        ) VALUES (
            :thread_id, :url, :model_tier, :topic, 1, :created_at, :last_active_at
        )
        ON CONFLICT(thread_id) DO UPDATE SET
            url = COALESCE(excluded.url, sessions.url),
            model_tier = COALESCE(excluded.model_tier, sessions.model_tier),
            topic = COALESCE(excluded.topic, sessions.topic),
            is_open = 1,
            last_active_at = excluded.last_active_at
        """,
        {
            "thread_id": thread_id,
            "url": url,
            "model_tier": model_tier,
            "topic": topic,
            "created_at": now,
            "last_active_at": now,
        },
    )


# 首条消息发出且网页跳转后回填真实对话 URL
async def update_url(conn, *, thread_id: str, url: str) -> None:
    await conn.execute(
        """
        UPDATE sessions
        SET url = :url,
            last_active_at = :last_active_at
        WHERE thread_id = :thread_id
        """,
        {"thread_id": thread_id, "url": url, "last_active_at": utc_now_iso()},
    )


# 按 thread_id 查询单条会话记录
async def get(conn, thread_id: str) -> dict | None:
    cur = await conn.execute(
        "SELECT * FROM sessions WHERE thread_id = :thread_id", {"thread_id": thread_id}
    )
    row = await cur.fetchone()
    return dict(row) if row is not None else None


# 按 topic 查找最近一个仍处于打开状态的会话（用于同一主题/用户跨请求续聊复用）
async def get_open_by_topic(conn, topic: str) -> dict | None:
    cur = await conn.execute(
        """
        SELECT * FROM sessions
        WHERE topic = :topic AND is_open = 1
        ORDER BY last_active_at DESC, id DESC
        LIMIT 1
        """,
        {"topic": topic},
    )
    row = await cur.fetchone()
    return dict(row) if row is not None else None


# 按网页对话 URL 精确查找本地已绑定会话
async def get_by_url(conn, url: str) -> dict | None:
    cur = await conn.execute(
        "SELECT * FROM sessions WHERE url = :url ORDER BY last_active_at DESC, id DESC LIMIT 1",
        {"url": url},
    )
    row = await cur.fetchone()
    return dict(row) if row is not None else None


# 列出本地持久化的会话记录（默认仅返回未关闭会话，按最近活跃时间倒序）
async def list_sessions(conn, *, include_closed: bool = False, limit: int = 50) -> list[dict]:
    if include_closed:
        sql = """
        SELECT thread_id, url, model_tier, topic, is_open, created_at, last_active_at
        FROM sessions
        ORDER BY last_active_at DESC, id DESC
        LIMIT :limit
        """
    else:
        sql = """
        SELECT thread_id, url, model_tier, topic, is_open, created_at, last_active_at
        FROM sessions
        WHERE is_open = 1
        ORDER BY last_active_at DESC, id DESC
        LIMIT :limit
        """
    cur = await conn.execute(sql, {"limit": max(1, limit)})
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


# 更新指定会话的最后活跃时间 last_active_at
async def touch(conn, thread_id: str) -> None:
    await conn.execute(
        "UPDATE sessions SET last_active_at = :last_active_at WHERE thread_id = :thread_id",
        {"thread_id": thread_id, "last_active_at": utc_now_iso()},
    )


# 将指定会话标记为已关闭（is_open = 0）
async def mark_closed(conn, thread_id: str) -> None:
    await conn.execute(
        """
        UPDATE sessions
        SET is_open = 0,
            last_active_at = :last_active_at
        WHERE thread_id = :thread_id
        """,
        {"thread_id": thread_id, "last_active_at": utc_now_iso()},
    )


# 查询超过指定空闲分钟数且仍处于打开状态的会话 thread_id 列表
async def list_idle(conn, idle_minutes: float) -> list[str]:
    cutoff = (datetime.now(UTC) - timedelta(minutes=idle_minutes)).isoformat()
    cur = await conn.execute(
        """
        SELECT thread_id FROM sessions
        WHERE is_open = 1 AND last_active_at <= :cutoff
        ORDER BY last_active_at ASC
        """,
        {"cutoff": cutoff},
    )
    rows = await cur.fetchall()
    return [str(r["thread_id"]) for r in rows]
