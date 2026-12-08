# 任务业务：负责任务提交、批量查状态与取结果。
# 只调用 core/task_queue（入队）与 storage/repositories/*（落库），不碰浏览器、不写 SQL。
# 真正执行任务的后台循环位于 services/task_runner.py。

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException

from app.core.config import settings
from app.suite.modules.gemini.api.schemas import (
    CodeBlock,
    DownloadedFile,
    TaskResultResponse,
    TaskStatusItem,
    TaskSubmitRequest,
)
from app.suite.modules.gemini.service.task_queue import TaskQueue
from app.suite.modules.gemini.storage.repositories import sessions as sessions_repo
from app.suite.modules.gemini.storage.repositories import tasks as tasks_repo

# 禁止作为附件上传的敏感文件名黑名单（密钥、凭据与浏览器数据库）
_BLOCKED_FILENAMES = frozenset(
    {
        ".env",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "authorized_keys",
        "known_hosts",
        "credentials",
        "cookies",
        "login data",
        "web data",
        "local state",
    }
)

# 禁止作为附件上传的敏感文件扩展名黑名单
_BLOCKED_SUFFIXES = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".jks",
        ".kdbx",
        ".ovpn",
        ".ppk",
    }
)


# 判断目标路径是否命中敏感文件名或敏感后缀黑名单
def _is_sensitive_file(path: Path) -> bool:
    name = path.name.lower()
    if name in _BLOCKED_FILENAMES or name.startswith(".env."):
        return True
    return path.suffix.lower() in _BLOCKED_SUFFIXES


# 返回允许读写附件/下载文件的根目录白名单（未配置时默认当前工作目录与系统临时目录）
def _allowed_attachment_roots() -> list[Path]:
    configured = getattr(settings, "allowed_attachment_dirs", None) or []
    if configured:
        return [Path(d).expanduser().resolve() for d in configured]
    return [
        Path.cwd().resolve(),
        settings.data_path.resolve(),
        Path(tempfile.gettempdir()).resolve(),
    ]


# 校验单个附件路径的合法性、敏感性、白名单沙箱与存在性，返回解析后的绝对路径
def _validate_attachment_path(raw_path: str) -> str:
    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无效附件路径: {raw_path}") from exc

    if _is_sensitive_file(resolved):
        raise HTTPException(status_code=403, detail=f"禁止上传敏感文件: {resolved.name}")

    allowed_roots = _allowed_attachment_roots()
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise HTTPException(status_code=403, detail=f"附件路径不在允许目录内: {raw_path}")

    if not resolved.is_file():
        raise HTTPException(status_code=400, detail=f"附件文件不存在: {raw_path}")
    return str(resolved)


# 校验自定义下载目录是否在允许目录白名单内且非普通文件
def _validate_download_dir(raw_dir: str) -> str:
    try:
        resolved = Path(raw_dir).expanduser().resolve()
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"无效下载目录路径: {raw_dir}") from exc

    allowed_roots = _allowed_attachment_roots()
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        raise HTTPException(status_code=403, detail=f"下载目录不在允许目录内: {raw_dir}")

    if resolved.exists() and not resolved.is_dir():
        raise HTTPException(status_code=400, detail=f"下载目录路径不是文件夹: {raw_dir}")
    return str(resolved)


# 任务提交与查询业务服务
class TaskService:
    # 注入数据库封装与进程内异步任务队列
    def __init__(self, db, queue: TaskQueue, runner=None) -> None:
        self.db = db
        self.queue = queue
        self.runner = runner

    # 绑定运行中的 TaskRunner，便于取消正在执行中的任务
    def attach_runner(self, runner) -> None:
        self.runner = runner

    # 校验 thread_id/topic（同 topic 自动复用活跃会话）与沙箱路径，落库 queued 后入队
    async def submit(self, req: TaskSubmitRequest) -> str:
        resolved_attachments: list[str] | None = None
        if req.attachments:
            resolved_attachments = [_validate_attachment_path(p) for p in req.attachments]

        resolved_download_dir: str | None = None
        if req.download_dir:
            resolved_download_dir = _validate_download_dir(req.download_dir)

        task_id = uuid4().hex
        async with self.db.write_tx() as conn:
            resolved_thread_id = req.thread_id
            if resolved_thread_id is not None:
                session = await sessions_repo.get(conn, resolved_thread_id)
                if session is None:
                    raise HTTPException(status_code=404, detail=f"会话不存在: {resolved_thread_id}")
                if not session.get("is_open", 1):
                    raise HTTPException(status_code=400, detail=f"会话已关闭: {resolved_thread_id}")
            elif req.topic:
                existing = await sessions_repo.get_open_by_topic(conn, req.topic)
                if existing is not None:
                    resolved_thread_id = existing["thread_id"]
                    await sessions_repo.touch(conn, resolved_thread_id)
                else:
                    resolved_thread_id = uuid4().hex
                    await sessions_repo.upsert(
                        conn,
                        thread_id=resolved_thread_id,
                        url=None,
                        model_tier=req.model_tier,
                        topic=req.topic,
                    )

            await tasks_repo.insert(
                conn,
                task_id=task_id,
                prompt=req.prompt,
                mode=req.mode,
                model_tier=req.model_tier,
                thread_id=resolved_thread_id,
                attachments=resolved_attachments,
                chat_mode=req.chat_mode,
                download_dir=resolved_download_dir,
            )
        await self.queue.put(task_id)
        return task_id

    # 按输入顺序批量返回任务状态，不存在的 task_id 补齐为 failed(not found)
    async def get_status(self, task_ids: list[str]) -> list[TaskStatusItem]:
        rows = await tasks_repo.get_many(self.db.conn, task_ids)
        by_id = {row["task_id"]: row for row in rows}
        items: list[TaskStatusItem] = []
        for tid in task_ids:
            row = by_id.get(tid)
            if row is None:
                items.append(
                    TaskStatusItem(task_id=tid, status="failed", thread_id=None, error="not found")
                )
            else:
                items.append(
                    TaskStatusItem(
                        task_id=tid,
                        status=row["status"],
                        thread_id=row["thread_id"],
                        error=row["error"],
                    )
                )
        return items

    # 获取任务最终结果：未完成仅返回状态；已完成时按 mode 组装正文或代码块及下载文件清单
    async def get_result(self, task_id: str) -> TaskResultResponse:
        row = await tasks_repo.get(self.db.conn, task_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

        if row["status"] != "done":
            return TaskResultResponse(
                task_id=task_id,
                status=row["status"],
                thread_id=row["thread_id"],
                mode=row["mode"],
                content=None,
                code_blocks=None,
            )

        downloaded: list[DownloadedFile] | None = None
        if row.get("downloaded_files"):
            raw_files = json.loads(row["downloaded_files"] or "[]")
            if raw_files:
                downloaded = [DownloadedFile(**item) for item in raw_files]

        if row["mode"] == "code":
            raw_blocks = json.loads(row["result_body"] or "[]")
            return TaskResultResponse(
                task_id=task_id,
                status=row["status"],
                thread_id=row["thread_id"],
                mode=row["mode"],
                content=None,
                code_blocks=[CodeBlock(**blk) for blk in raw_blocks],
                files=downloaded,
            )

        return TaskResultResponse(
            task_id=task_id,
            status=row["status"],
            thread_id=row["thread_id"],
            mode=row["mode"],
            content=row["result_body"],
            code_blocks=None,
            files=downloaded,
        )

    # 取消指定任务：queued 直接标 cancelled，running 触发运行器 cancel_event 并更新状态
    async def cancel(self, task_id: str) -> TaskStatusItem:
        row = await tasks_repo.get(self.db.conn, task_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")

        status = row["status"]
        if status in ("done", "failed", "interrupted", "cancelled"):
            return TaskStatusItem(
                task_id=task_id,
                status=status,
                thread_id=row["thread_id"],
                error=row["error"],
            )

        if self.runner is not None:
            self.runner.cancel_task(task_id)

        async with self.db.write_tx() as conn:
            await tasks_repo.mark_cancelled(conn, task_id, error="cancelled by operator")

        return TaskStatusItem(
            task_id=task_id,
            status="cancelled",
            thread_id=row["thread_id"],
            error="cancelled by operator",
        )
