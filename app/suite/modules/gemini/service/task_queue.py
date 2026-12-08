# 通用异步任务队列：只负责排队，不关心任务如何执行。
# - 底层使用 asyncio.Queue，仅传递 task_id（任务详情以数据库为准，避免内存与库不一致）
# - 执行循环（取任务 -> 分配标签页 -> 驱动网页 -> 落库）位于 services/task_runner.py
# - 重启恢复：启动时由 task_runner 从库中把 queued 任务重新放回队列

from __future__ import annotations

import asyncio


# 进程内任务 ID 异步队列封装
class TaskQueue:
    # 初始化底层无界异步队列
    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue()

    # 将待执行任务 ID 放入队列
    async def put(self, task_id: str) -> None:
        await self._queue.put(task_id)

    # 阻塞等待并取出下一个待执行任务 ID
    async def get(self) -> str:
        return await self._queue.get()

    # 通知队列当前取出的任务已处理完毕
    def task_done(self) -> None:
        self._queue.task_done()

    # 返回当前排队中的任务数量
    def qsize(self) -> int:
        return self._queue.qsize()
