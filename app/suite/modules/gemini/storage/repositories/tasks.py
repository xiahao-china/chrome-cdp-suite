# tasks 表数据访问（阶段一实现）。

from __future__ import annotations

import json

from app.suite.modules.gemini.storage.db import utc_now_iso


# 插入一条初始状态为 queued 的新任务记录
async def insert(
    conn,
    *,
    task_id: str,
    prompt: str,
    mode: str,
    model_tier: str | None,
    thread_id: str | None,
    attachments: list[str] | None = None,
    chat_mode: str | None = None,
    download_dir: str | None = None,
) -> None:
    att_json = json.dumps(attachments, ensure_ascii=False) if attachments else None
    await conn.execute(
        """
        INSERT INTO tasks (
            task_id, thread_id, status, model_tier, mode, chat_mode,
            prompt, attachments, download_dir, input_chars, created_at
        ) VALUES (
            :task_id, :thread_id, 'queued', :model_tier, :mode, :chat_mode,
            :prompt, :attachments, :download_dir, :input_chars, :created_at
        )
        """,
        {
            "task_id": task_id,
            "thread_id": thread_id,
            "model_tier": model_tier,
            "mode": mode,
            "chat_mode": chat_mode,
            "prompt": prompt,
            "attachments": att_json,
            "download_dir": download_dir,
            "input_chars": len(prompt),
            "created_at": utc_now_iso(),
        },
    )


# 按 task_id 查询完整任务记录
async def get(conn, task_id: str) -> dict | None:
    cur = await conn.execute("SELECT * FROM tasks WHERE task_id = :task_id", {"task_id": task_id})
    row = await cur.fetchone()
    return dict(row) if row is not None else None


# 批量查询任务状态，仅返回 task_id / status / thread_id / error 等轻量字段
async def get_many(conn, task_ids: list[str]) -> list[dict]:
    if not task_ids:
        return []
    placeholders = ", ".join("?" for _ in task_ids)
    sql = f"SELECT task_id, status, thread_id, error FROM tasks WHERE task_id IN ({placeholders})"
    cur = await conn.execute(sql, tuple(task_ids))
    rows = await cur.fetchall()
    return [dict(r) for r in rows]


# 将任务状态更新为 running 并记录开始时间与关联会话
async def mark_running(conn, task_id: str, *, thread_id: str | None = None) -> None:
    await conn.execute(
        """
        UPDATE tasks
        SET status = 'running',
            thread_id = COALESCE(:thread_id, thread_id),
            started_at = :started_at
        WHERE task_id = :task_id
        """,
        {
            "task_id": task_id,
            "thread_id": thread_id,
            "started_at": utc_now_iso(),
        },
    )


# 将任务标记为 done，写入回复正文、下载文件清单与完成时间
async def mark_done(
    conn,
    task_id: str,
    *,
    result_body: str,
    thread_id: str,
    downloaded_files: list[dict] | None = None,
) -> None:
    files_json = json.dumps(downloaded_files, ensure_ascii=False) if downloaded_files else None
    await conn.execute(
        """
        UPDATE tasks
        SET status = 'done',
            result_body = :result_body,
            downloaded_files = :downloaded_files,
            thread_id = :thread_id,
            output_chars = :output_chars,
            error = NULL,
            finished_at = :finished_at
        WHERE task_id = :task_id
        """,
        {
            "task_id": task_id,
            "result_body": result_body,
            "downloaded_files": files_json,
            "thread_id": thread_id,
            "output_chars": len(result_body),
            "finished_at": utc_now_iso(),
        },
    )


# 将任务标记为 failed 并记录错误信息与结束时间
async def mark_failed(conn, task_id: str, *, error: str) -> None:
    await conn.execute(
        """
        UPDATE tasks
        SET status = 'failed',
            error = :error,
            finished_at = :finished_at
        WHERE task_id = :task_id
        """,
        {
            "task_id": task_id,
            "error": error,
            "finished_at": utc_now_iso(),
        },
    )


# 将任务标记为 cancelled 并记录取消原因与结束时间
async def mark_cancelled(
    conn, task_id: str, *, error: str | None = "cancelled by operator"
) -> None:
    await conn.execute(
        """
        UPDATE tasks
        SET status = 'cancelled',
            error = :error,
            finished_at = :finished_at
        WHERE task_id = :task_id
        """,
        {
            "task_id": task_id,
            "error": error,
            "finished_at": utc_now_iso(),
        },
    )


# 启动恢复用：按创建时间升序返回指定状态的 task_id 列表
async def list_by_status(conn, status: str) -> list[str]:
    cur = await conn.execute(
        "SELECT task_id FROM tasks WHERE status = :status ORDER BY created_at ASC, id ASC",
        {"status": status},
    )
    rows = await cur.fetchall()
    return [str(r["task_id"]) for r in rows]


# 启动恢复用：将上次进程异常退出残留的 running 任务置为 interrupted，返回影响行数
async def interrupt_running(conn) -> int:
    cur = await conn.execute(
        """
        UPDATE tasks
        SET status = 'interrupted',
            error = COALESCE(error, 'service restarted while running'),
            finished_at = COALESCE(finished_at, :finished_at)
        WHERE status = 'running'
        """,
        {"finished_at": utc_now_iso()},
    )
    return int(cur.rowcount or 0)
