# dom_events 表数据访问（阶段一实现插入，阶段三实现统计）。

from __future__ import annotations

from app.suite.modules.gemini.storage.db import utc_now_iso


# 写入一条 DOM 异常或选择器命中诊断事件
async def insert(
    conn,
    *,
    event_type: str,
    task_id: str | None = None,
    thread_id: str | None = None,
    selector_key: str | None = None,
    selector_hit: str | None = None,
    page_digest: str | None = None,
) -> None:
    await conn.execute(
        """
        INSERT INTO dom_events (
            task_id, thread_id, event_type, selector_key, selector_hit, page_digest, occurred_at
        ) VALUES (
            :task_id, :thread_id, :event_type, :selector_key,
            :selector_hit, :page_digest, :occurred_at
        )
        """,
        {
            "task_id": task_id,
            "thread_id": thread_id,
            "event_type": event_type,
            "selector_key": selector_key,
            "selector_hit": selector_hit,
            "page_digest": page_digest,
            "occurred_at": utc_now_iso(),
        },
    )


# 按 event_type 汇总指定时间之后的事件次数（阶段三预留）
async def stats_by_type(conn, since_iso: str) -> list[dict]:
    raise NotImplementedError
