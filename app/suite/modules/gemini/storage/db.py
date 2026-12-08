# aiosqlite 连接管理：建库、PRAGMA、建表、轻量字段迁移与串行写事务锁。
# 规划要点：
# - 路径统一取 settings.db_path（不在此处写死）；测试传 ":memory:"
# - 启动时执行 PRAGMA journal_mode = WAL、foreign_keys = ON、busy_timeout
# - 依序执行 ddl.CREATE_STATEMENTS（建表 + 索引）
# - 单连接 + 进程内单例（uvicorn 单进程），由 main.py lifespan 打开/关闭
# - 并发写保护：单连接复用时多协程并发写会共享隐式事务导致 commit/rollback 串扰，
#   因此所有多步写与提交统一走 async with db.write_tx(): 串行化

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from app.suite.modules.gemini.storage.ddl import (
    CREATE_INDEXES_SQL,
    CREATE_STATEMENTS,
    TASKS_TABLE_SQL,
)

# 启动连接时统一应用的 SQLite 性能与一致性配置
PRAGMAS: list[str] = [
    "PRAGMA journal_mode = WAL;",
    "PRAGMA foreign_keys = ON;",
    "PRAGMA busy_timeout = 5000;",
]


# 返回当前 UTC 时间的 ISO-8601 字符串
def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


# 单连接封装：提供写事务互斥锁，避免并发协程交错 commit/rollback
class Database:
    # 保存底层 aiosqlite 连接并初始化写事务锁
    def __init__(self, conn) -> None:
        self.conn = conn
        self._write_lock = asyncio.Lock()

    # 串行化写事务：加锁执行写 SQL，正常退出 commit，异常或取消时 rollback
    @asynccontextmanager
    async def write_tx(self) -> AsyncIterator[object]:
        async with self._write_lock:
            try:
                yield self.conn
                await self.conn.commit()
            except BaseException:
                await self.conn.rollback()
                raise

    # 关闭底层数据库连接
    async def close(self) -> None:
        await self.conn.close()


# 初始化 SQLite 连接、PRAGMA、表结构与增量列迁移，返回 Database 封装
async def init_db(path: str) -> Database:
    if path != ":memory:" and not path.startswith("file::memory:"):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    try:
        for pragma in PRAGMAS:
            await conn.execute(pragma)
        for stmt in CREATE_STATEMENTS:
            await conn.execute(stmt)
        # 兼容旧库平滑升级：补齐后续版本新增的 tasks 表字段
        cols_cur = await conn.execute("PRAGMA table_info(tasks);")
        cols = {row["name"] for row in await cols_cur.fetchall()}
        for col_name, col_type in (
            ("attachments", "TEXT"),
            ("chat_mode", "TEXT"),
            ("download_dir", "TEXT"),
            ("downloaded_files", "TEXT"),
        ):
            if col_name not in cols:
                await conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_type};")
        # 若旧库 tasks 表 CHECK 约束尚未包含 cancelled，则无损重建表结构并恢复索引
        ddl_cur = await conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks';"
        )
        ddl_row = await ddl_cur.fetchone()
        tasks_ddl = (ddl_row["sql"] or "") if ddl_row else ""
        if tasks_ddl and "'cancelled'" not in tasks_ddl:
            await conn.commit()
            await conn.execute("PRAGMA foreign_keys = OFF;")
            await conn.execute("DROP TABLE IF EXISTS tasks_migrating;")
            await conn.execute(TASKS_TABLE_SQL.format(table_name="tasks_migrating"))
            col_list = (
                "id, task_id, thread_id, status, model_tier, mode, chat_mode, "
                "prompt, attachments, download_dir, result_body, downloaded_files, "
                "error, input_chars, output_chars, created_at, started_at, finished_at"
            )
            await conn.execute(
                f"INSERT INTO tasks_migrating ({col_list}) SELECT {col_list} FROM tasks;"
            )
            await conn.execute("DROP TABLE tasks;")
            await conn.execute("ALTER TABLE tasks_migrating RENAME TO tasks;")
            for idx_stmt in CREATE_INDEXES_SQL:
                await conn.execute(idx_stmt)
            await conn.commit()
            await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.commit()
    except Exception:
        await conn.close()
        raise
    return Database(conn)
