# 任务执行循环（Worker）与启动恢复模块：负责崩溃恢复、页锁串行执行与结果落库。

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.suite.modules.gemini.driver.driver import DomError, GeminiDriver, TaskCancelledError
from app.suite.modules.gemini.service.task_queue import TaskQueue
from app.suite.modules.gemini.storage.repositories import dom_events as dom_events_repo
from app.suite.modules.gemini.storage.repositories import sessions as sessions_repo
from app.suite.modules.gemini.storage.repositories import tasks as tasks_repo

logger = logging.getLogger(__name__)


# 后台任务调度器，负责崩溃恢复与多 Worker 异步消费
class TaskRunner:
    # 初始化数据库、内存队列、浏览器页签管理器与驱动工厂
    def __init__(
        self,
        db: Any,
        queue: TaskQueue,
        browser: Any,
        settings: Any,
        driver_factory: Any = GeminiDriver,
    ) -> None:
        self.db = db
        self.queue = queue
        self.browser = browser
        self.settings = settings
        self._driver_factory = driver_factory
        self._workers: list[asyncio.Task] = []
        # 记录每条运行中任务对应的取消信号，供 cancel_task() 即时中断等待循环
        self._cancel_events: dict[str, asyncio.Event] = {}

    # 触发指定任务的取消事件，使正在运行的 wait_until_done 立即退出
    def cancel_task(self, task_id: str) -> bool:
        ev = self._cancel_events.get(task_id)
        if ev is not None:
            ev.set()
            return True
        return False

    # 启动恢复：将上次进程异常退出残留的 running 标为 interrupted，并将 queued 任务重新入队
    async def recover(self) -> None:
        async with self.db.write_tx() as conn:
            await tasks_repo.interrupt_running(conn)
        for tid in await tasks_repo.list_by_status(self.db.conn, "queued"):
            await self.queue.put(tid)

    # 启动后台消费协程池（并发数由 settings.max_concurrent_tasks 控制）
    async def start(self) -> None:
        if self._workers:
            return
        count = max(1, int(getattr(self.settings, "max_concurrent_tasks", 1) or 1))
        self._workers = [asyncio.create_task(self._worker_loop(i)) for i in range(count)]

    # 优雅停止所有消费协程并等待取消完成
    async def stop(self) -> None:
        for w in self._workers:
            w.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    # 单个 Worker 常驻循环：持续从队列拉取 task_id 并执行，异常不退出循环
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

    # 判断即将用于“新对话”的页面是否残留历史内容/草稿/附件（脏页需显式触发 new_chat）
    async def _is_dirty_new_chat_page(self, driver: Any, state: Any) -> bool:
        if state.response_count > 0:
            return True
        if state.url and not state.url.rstrip("/").endswith("/app"):
            return True
        if hasattr(driver, "snapshot_viewport"):
            snap = await driver.snapshot_viewport()
            if snap.editor_text or snap.attachment_count > 0 or snap.user_query_count > 0:
                return True
        return False

    # 若页面已跳转至具体对话链接（/app/<id>），回填保存到 sessions 表便于后续续聊
    async def _maybe_backfill_url(self, conn: Any, thread_id: str, url: str) -> None:
        if url.startswith("https://gemini.google.com/app/"):
            await sessions_repo.update_url(conn, thread_id=thread_id, url=url)

    # 检测并下载 Gemini 回复中生成的文件附件（落盘到任务指定目录或默认 downloads/<task_id>）
    async def _collect_generated_files(
        self, driver: Any, task: dict[str, Any], task_id: str
    ) -> list[dict[str, Any]] | None:
        if not hasattr(driver, "download_generated_files"):
            return None
        dest_dir = (
            Path(task["download_dir"])
            if task.get("download_dir")
            else Path(self.settings.db_path).resolve().parent / "downloads" / task_id
        )
        gen_files = await driver.download_generated_files(dest_dir)
        if not gen_files:
            return None
        return [
            {"name": gf.name, "file_type": gf.file_type, "path": gf.path, "size": gf.size}
            for gf in gen_files
        ]

    # 准备页面会话、模式、模型与附件，随后发送提示词并等待完成
    async def _run_driver_flow(
        self,
        driver: Any,
        task: dict[str, Any],
        *,
        is_new_chat: bool,
        session: dict[str, Any] | None,
        model_tier: str | None,
        cancel_ev: asyncio.Event,
    ) -> tuple[str, list[dict[str, Any]] | None, str]:
        # 1. 校验网页登录态
        state = await driver.check_state()
        if not state.logged_in:
            raise DomError("not_logged_in", "sign_in", "Gemini 网页未登录")

        # 2. 对齐会话上下文：新对话遇到脏页时清空重开；续聊时若 URL 不一致则切回目标对话
        if is_new_chat:
            if await self._is_dirty_new_chat_page(driver, state):
                await driver.new_chat()
        elif (
            session is not None
            and session.get("url")
            and not state.url.startswith(session["url"])
        ):
            await driver.select_conversation(session["url"])

        # 3. 切换对话模式（如 task / 常规）与目标模型档位（如 thinking / pro）
        if task.get("chat_mode") and hasattr(driver, "set_mode"):
            await driver.set_mode(task["chat_mode"])
        if model_tier:
            await driver.switch_model(model_tier)

        # 4. 如有附件则先清理输入框可能残留的旧附件，再上传本次附件
        if task.get("attachments"):
            att_paths = json.loads(task["attachments"])
            if att_paths:
                if hasattr(driver, "list_attachments") and hasattr(driver, "clear_attachments"):
                    with suppress(Exception):
                        if await driver.list_attachments():
                            await driver.clear_attachments()
                await driver.upload_attachments(att_paths)

        # 5. 记录发送前回复数量基线，提交提示词并轮询等待生成结束
        before_progress = await driver.poll_progress()
        await driver.send_prompt(task["prompt"])

        poll_interval = float(getattr(self.settings, "poll_interval", 2.0))
        base_timeout = float(getattr(self.settings, "task_timeout", 600.0))
        is_task_mode = task.get("chat_mode") == "task"
        # 任务模式（如 Deep Research 等长耗时任务）使用更长超时与无响应容忍窗口
        timeout = (
            max(base_timeout, float(getattr(self.settings, "task_mode_timeout", 1800.0)))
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

        # 6. 按模式提取代码块 JSON 或 Markdown 正文，并收集生成的文件附件
        if task["mode"] == "code":
            result_body = json.dumps(await driver.extract_code(), ensure_ascii=False)
        else:
            result_body = await driver.extract_markdown()

        downloaded = await self._collect_generated_files(driver, task, task["id"])
        after_state = await driver.check_state()
        return result_body, downloaded, after_state.url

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

        # 未指定 thread_id 时预创建会话记录；指定了则先校验该会话是否已关闭
        if not has_initial_thread:
            async with self.db.write_tx() as conn:
                await sessions_repo.upsert(
                    conn, thread_id=thread_id, url=None, model_tier=model_tier, topic=None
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
            # 按 thread_id 独占对应浏览器标签页，避免同一会话并发操作串台
            async with self.browser.acquire_page(thread_id) as page:
                active_page = page
                # 拿到页锁后再次复查任务是否已被取消、会话是否已关闭
                latest_task = await tasks_repo.get(self.db.conn, task_id)
                if latest_task is None or latest_task.get("status") == "cancelled":
                    return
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
                result_body, downloaded, after_url = await self._run_driver_flow(
                    driver,
                    {**task, "id": task_id},
                    is_new_chat=is_new_chat,
                    session=session,
                    model_tier=model_tier,
                    cancel_ev=cancel_ev,
                )
                # 执行成功：回填对话 URL、写入结果并刷新会话活跃时间
                async with self.db.write_tx() as conn:
                    await self._maybe_backfill_url(conn, thread_id, after_url)
                    await tasks_repo.mark_done(
                        conn,
                        task_id,
                        result_body=result_body,
                        thread_id=thread_id,
                        downloaded_files=downloaded,
                    )
                    await sessions_repo.touch(conn, thread_id)
        except TaskCancelledError as exc:
            # 用户主动取消：尽量回填已生成的对话 URL 并标记 cancelled
            async with self.db.write_tx() as conn:
                await self._maybe_backfill_url(
                    conn, thread_id, str(getattr(active_page, "url", "") or "")
                )
                await tasks_repo.mark_cancelled(conn, task_id, error=str(exc))
        except DomError as exc:
            # DOM 结构异常或未登录：记录诊断事件到 dom_events 表并标记任务失败
            async with self.db.write_tx() as conn:
                await self._maybe_backfill_url(
                    conn, thread_id, str(getattr(active_page, "url", "") or "")
                )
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
            # 其他未预期异常：记录异常类型与消息，标记任务失败
            async with self.db.write_tx() as conn:
                await self._maybe_backfill_url(
                    conn, thread_id, str(getattr(active_page, "url", "") or "")
                )
                await tasks_repo.mark_failed(conn, task_id, error=f"{type(exc).__name__}: {exc}")
        finally:
            self._cancel_events.pop(task_id, None)
