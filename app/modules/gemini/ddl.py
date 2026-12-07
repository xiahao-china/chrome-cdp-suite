# 建表 DDL：sessions / tasks / dom_events 三张核心表及索引。
# SQL 对齐约定：
# - 布尔值用 INTEGER(0/1)；时间用 TEXT 存 ISO-8601（UTC）；代理主键用 INTEGER PRIMARY KEY
# - 业务主键（thread_id / task_id）TEXT UNIQUE，对外只暴露业务主键
# - 原生 SQL 统一使用命名占位符 :param
# - 外键真实声明，配合 PRAGMA foreign_keys = ON 生效
# tasks.status 状态机：queued -> running -> done / failed；
# 服务重启时残留 running 置为 interrupted，queued 重新入队（见 services/task_runner.py）。

from __future__ import annotations

# 任务生命周期合法状态枚举
TASK_STATUSES = ("queued", "running", "done", "failed", "interrupted", "cancelled")

# tasks 表建表 SQL（供 init_db 首次建表与旧库 CHECK 约束升级复用）
TASKS_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS {table_name} (
        id               INTEGER PRIMARY KEY,
        task_id          TEXT NOT NULL UNIQUE,
        thread_id        TEXT REFERENCES sessions(thread_id) ON DELETE SET NULL,
        status           TEXT NOT NULL DEFAULT 'queued'
                         CHECK (status IN (
                             'queued','running','done','failed','interrupted','cancelled'
                         )),
        model_tier       TEXT,
        mode             TEXT NOT NULL DEFAULT 'markdown' CHECK (mode IN ('code','markdown')),
        chat_mode        TEXT,
        prompt           TEXT NOT NULL,
        attachments      TEXT,
        download_dir     TEXT,
        result_body      TEXT,
        downloaded_files TEXT,
        error            TEXT,
        input_chars      INTEGER,
        output_chars     INTEGER,
        created_at       TEXT NOT NULL,
        started_at       TEXT,
        finished_at      TEXT
    );
"""

# 核心业务表建表语句（sessions、tasks、dom_events）
CREATE_TABLES_SQL: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id               INTEGER PRIMARY KEY,
        thread_id        TEXT NOT NULL UNIQUE,
        url              TEXT,
        model_tier       TEXT,
        topic            TEXT,
        is_open          INTEGER NOT NULL DEFAULT 1,
        created_at       TEXT NOT NULL,
        last_active_at   TEXT NOT NULL
    );
    """,
    TASKS_TABLE_SQL.format(table_name="tasks"),
    """
    CREATE TABLE IF NOT EXISTS dom_events (
        id               INTEGER PRIMARY KEY,
        task_id          TEXT REFERENCES tasks(task_id) ON DELETE SET NULL,
        thread_id        TEXT,
        event_type       TEXT NOT NULL,
        selector_key     TEXT,
        selector_hit     TEXT,
        page_digest      TEXT,
        occurred_at      TEXT NOT NULL
    );
    """,
]

# 常用查询与统计索引
CREATE_INDEXES_SQL: list[str] = [
    "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);",
    "CREATE INDEX IF NOT EXISTS idx_tasks_thread ON tasks(thread_id);",
    "CREATE INDEX IF NOT EXISTS idx_dom_events_type_time ON dom_events(event_type, occurred_at);",
]

# 初始化数据库时按顺序执行的完整 DDL 列表
CREATE_STATEMENTS: list[str] = CREATE_TABLES_SQL + CREATE_INDEXES_SQL

# 说明：排队耗时 = started_at - created_at，生成耗时 = finished_at - started_at，
# 统计时用 julianday() 计算，不冗余存储。
