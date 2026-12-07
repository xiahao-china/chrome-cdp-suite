# 任务执行循环（Worker）与启动恢复模块。
# 职责：
# - recover(): 启动时将残留 running 置为 interrupted；queued 按 created_at 重新入队
# - _worker_loop(): 从 TaskQueue 消费 task_id 并驱动 GeminiDriver 完成端到端执行
# - 并发锁顺序：先通过 browser.acquire_page(thread_id) 获取页锁，再标 running 落库
# - DomError 捕获后经 db.write_tx() 写入 dom_events 诊断表，再标记任务失败
# - 阶段一启动 1 个 worker；阶段二按 settings.max_concurrent_tasks 启动多个（同会话由页锁串行）

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from app.modules.gemini.driver import DomError, GeminiDriver, TaskCancelledError
from app.modules.gemini.repositories import dom_events as dom_events_repo
from app.modules.gemini.repositories import sessions as sessions_repo
from app.modules.gemini.repositories import tasks as tasks_repo
from app.modules.gemini.task_queue import TaskQueue

logger = logging.getLogger(__name__)


# 后台任务调度器，负责崩溃恢复与多 Worker 异步消费
class TaskRunner:
    # 注入数据库、内存任务队列、浏览器管理器、配置与页面驱动工厂
    def __init__(
        self,
        db,
        queue: TaskQueue,
        browser,
        settings,
        driver_factory=GeminiDriver,
    ) -> None:
        self.db = db
        self.queue = queue
        self.browser = browser
        self.settings = settings
        self._driver_factory = driver_factory
        self._workers: list[asyncio.Task] = []
        self._cancel_events: dict[str, asyncio.Event] = {}

    # 触发指定任务的取消事件，使正在运行的 wait_until_done 立即退出
    def cancel_task(self, task_id: str) -> bool:
        ev = self._cancel_events.get(task_id)
        if ev is not None:
            ev.set()
            return True
        return False

    # 启动恢复：将残留 running 标为 interrupted，并把 queued 任务按创建时间重新入队
    async def recover(self) -> None:
        async with self.db.write_tx() as conn:
            await tasks_repo.interrupt_running(conn)
        queued_ids = await tasks_repo.list_by_status(self.db.conn, "queued")
        for tid in queued_ids:
            await self.queue.put(tid)

    # 启动后台 Worker 协程组（幂等，不阻塞调用方）
    async def start(self) -> None:
        if self._workers:
            return
        count = max(1, int(getattr(self.settings, "max_concurrent_tasks", 1) or 1))
        self._workers = [asyncio.create_task(self._worker_loop(i)) for i in range(count)]

    # 取消全部运行中的 Worker 协程并等待其退出
    async def stop(self) -> None:
        for w in self._workers:
            w.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    # 单个 Worker 的常驻消费循环：持续取 task_id 并执行，捕获非取消异常避免循环退出
    async def _worker_loop(self, worker_id: int) -> None:
        while True:
            task_id = await self.queue.get()
            try:
                await self._execute(task_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "TaskRunner worker %d failed unexpectedly on %s", worker_id, task_id
                )
            finally:
                self.queue.task_done()

    # 判断用于新对话的标签页是否带有残留对话、草稿或附件，决定是否先触发 new_chat
    async def _is_dirty_new_chat_page(self, driver, state) -> bool:
        if state.response_count > 0:
            return True
        if state.url and not state.url.rstrip("/").endswith("/app"):
            return True
        if hasattr(driver, "snapshot_viewport"):
            snap = await driver.snapshot_viewport()
            if snap.editor_text or snap.attachment_count > 0 or snap.user_query_count > 0:
                return True
        return False

    # 执行单条任务：准备会话 -> 获取页锁 -> 驱动页面发问并轮询 -> 提取结果与文件 -> 落库
    async def _execute(self, task_id: str) -> None:
        task = await tasks_repo.get(self.db.conn, task_id)
        if task is None or task.get("status") == "cancelled":
            return

        cancel_ev = asyncio.Event()
        self._cancel_events[task_id] = cancel_ev
        has_initial_thread = task["thread_id"] is not None
        thread_id = task["thread_id"] or uuid4().hex
        model_tier = task["model_tier"] or getattr(self.settings, "default_model_tier", None)

        if not has_initial_thread:
            # 新对话先落库 sessions 行，满足后续 tasks.thread_id 外键约束
            async with self.db.write_tx() as conn:
                await sessions_repo.upsert(
                    conn,
                    thread_id=thread_id,
                    url=None,
                    model_tier=model_tier,
                    topic=None,
                )
        else:
            pre_session = await sessions_repo.get(self.db.conn, thread_id)
            if pre_session is not None and not pre_session.get("is_open", 1):
                async with self.db.write_tx() as conn:
                    await tasks_repo.mark_failed(
                        conn, task_id, error=f"会话已关闭，无法继续执行: {thread_id}"
                    )
                self._cancel_events.pop(task_id, None)
                return

        active_page = None
        try:
            # 先拿到标签页独占锁再标 running，确保同会话任务严格串行
            async with self.browser.acquire_page(thread_id) as page:
                active_page = page
                latest_task = await tasks_repo.get(self.db.conn, task_id)
                if latest_task is None or latest_task.get("status") == "cancelled":
                    return
                # 持锁后再读取最新 sessions 记录，确保前序同会话任务回填的 URL 已可见
                session = await sessions_repo.get(self.db.conn, thread_id)
                if session is not None and not session.get("is_open", 1):
                    async with self.db.write_tx() as conn:
                        await tasks_repo.mark_failed(
                            conn, task_id, error=f"会话已关闭，无法继续执行: {thread_id}"
                        )
                    return

                is_new_chat = (
                    (not has_initial_thread) or (session is None) or (not session.get("url"))
                )

                async with self.db.write_tx() as conn:
                    await tasks_repo.mark_running(conn, task_id, thread_id=thread_id)

                driver = self._driver_factory(page)
                state = await driver.check_state()
                if not state.logged_in:
                    raise DomError("not_logged_in", "sign_in", "Gemini 网页未登录")

                if is_new_chat:
                    if await self._is_dirty_new_chat_page(driver, state):
                        await driver.new_chat()
                elif (
                    session is not None
                    and session.get("url")
                    and not state.url.startswith(session["url"])
                ):
                    await driver.select_conversation(session["url"])

                if task.get("chat_mode") and hasattr(driver, "set_mode"):
                    await driver.set_mode(task["chat_mode"])

                if model_tier:
                    await driver.switch_model(model_tier)

                if task.get("attachments"):
                    att_paths = json.loads(task["attachments"])
                    if att_paths:
                        if hasattr(driver, "list_attachments") and hasattr(
                            driver, "clear_attachments"
                        ):
                            with suppress(Exception):
                                if await driver.list_attachments():
                                    await driver.clear_attachments()
                        await driver.upload_attachments(att_paths)

                # 记录发问前的回复数与上下文快照，支持长对话虚拟滚动识别、停滞超时与取消
                before_progress = await driver.poll_progress()
                await driver.send_prompt(task["prompt"])

                poll_interval = float(getattr(self.settings, "poll_interval", 2.0))
                base_timeout = float(getattr(self.settings, "task_timeout", 600.0))
                is_task_mode = task.get("chat_mode") == "task"
                timeout = (
                    max(
                        base_timeout,
                        float(getattr(self.settings, "task_mode_timeout", 1800.0)),
                    )
                    if is_task_mode
                    else base_timeout
                )
                no_resp_timeout = min(timeout, 120.0 if is_task_mode else 60.0)
                await driver.wait_until_done(
                    poll_interval,
                    timeout,
                    min_response_count=before_progress.response_count + 1,
                    before_progress=before_progress,
                    cancel_event=cancel_ev,
                    no_response_timeout=no_resp_timeout,
                )

                if task["mode"] == "code":
                    blocks = await driver.extract_code()
                    result_body = json.dumps(blocks, ensure_ascii=False)
                else:
                    result_body = await driver.extract_markdown()

                # 若任务模式产出了可下载文件，拉取到指定目录或默认 data/downloads/<task_id>/
                downloaded_files: list[dict] | None = None
                if hasattr(driver, "download_generated_files"):
                    dest_dir = (
                        Path(task["download_dir"])
                        if task.get("download_dir")
                        else Path(self.settings.db_path).resolve().parent / "downloads" / task_id
                    )
                    gen_files = await driver.download_generated_files(dest_dir)
                    if gen_files:
                        downloaded_files = [
                            {
                                "name": gf.name,
                                "file_type": gf.file_type,
                                "path": gf.path,
                                "size": gf.size,
                            }
                            for gf in gen_files
                        ]

                # 首轮对话后网页会分配真实 /app/<id> URL，在同一写事务内回填并标记任务完成
                after_state = await driver.check_state()
                async with self.db.write_tx() as conn:
                    if after_state.url.startswith("https://gemini.google.com/app/"):
                        await sessions_repo.update_url(
                            conn, thread_id=thread_id, url=after_state.url
                        )
                    await tasks_repo.mark_done(
                        conn,
                        task_id,
                        result_body=result_body,
                        thread_id=thread_id,
                        downloaded_files=downloaded_files,
                    )
                    await sessions_repo.touch(conn, thread_id)
        except TaskCancelledError as exc:
            async with self.db.write_tx() as conn:
                cur_url = str(getattr(active_page, "url", "") or "")
                if cur_url.startswith("https://gemini.google.com/app/"):
                    await sessions_repo.update_url(conn, thread_id=thread_id, url=cur_url)
                await tasks_repo.mark_cancelled(conn, task_id, error=str(exc))
        except DomError as exc:
            async with self.db.write_tx() as conn:
                cur_url = str(getattr(active_page, "url", "") or "")
                if cur_url.startswith("https://gemini.google.com/app/"):
                    await sessions_repo.update_url(conn, thread_id=thread_id, url=cur_url)
                await dom_events_repo.insert(
                    conn,
                    event_type=exc.event_type,
                    task_id=task_id,
                    thread_id=thread_id,
                    selector_key=exc.selector_key,
                    page_digest=exc.detail[:500] if exc.detail else None,
                )
                await tasks_repo.mark_failed(conn, task_id, error=str(exc))
        except Exception as exc:
            async with self.db.write_tx() as conn:
                cur_url = str(getattr(active_page, "url", "") or "")
                if cur_url.startswith("https://gemini.google.com/app/"):
                    await sessions_repo.update_url(conn, thread_id=thread_id, url=cur_url)
                await tasks_repo.mark_failed(conn, task_id, error=f"{type(exc).__name__}: {exc}")
        finally:
            self._cancel_events.pop(task_id, None)
