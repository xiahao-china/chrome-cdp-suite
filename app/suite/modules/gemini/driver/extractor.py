# Gemini 生成进度轮询、完成等待、正文/代码提取与产物下载模块。

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.suite.modules.gemini.driver import _js
from app.suite.modules.gemini.driver.models import (
    ConversationTurn,
    DomError,
    GeneratedFile,
    Progress,
    TaskCancelledError,
)
from app.suite.modules.gemini.driver.selectors import SELECTORS
from app.tunnel.engine.download import ScopedCdpDownloadSession, save_download_resiliently


# 执行前端脚本采样 Gemini 页面当前的生成状态与计数
async def poll_progress(page: Any) -> Progress:
    data = await page.evaluate(_js.POLL_PROGRESS_JS, SELECTORS)
    raw_after = data.get("hasResponseAfterLastUser")
    return Progress(
        is_generating=bool(data.get("isGenerating")),
        response_count=int(data.get("responseCount") or 0),
        code_block_count=int(data.get("codeBlockCount") or 0),
        text_len=int(data.get("textLen") or 0),
        tail=str(data.get("tail") or ""),
        generated_file_count=int(data.get("generatedFileCount") or 0),
        text_hash=str(data.get("textHash") or ""),
        last_response_id=str(data.get("lastResponseId") or ""),
        last_user_query_tail=str(data.get("lastUserQueryTail") or ""),
        has_response_after_last_user=bool(raw_after) if raw_after is not None else None,
    )


# 依据回复数、文本变化与节点结构判断是否产生了新回复
def has_new_response(
    progress: Progress,
    *,
    min_response_count: int,
    before_progress: Progress | None,
    ever_generating: bool,
) -> bool:
    if min_response_count > 0 and progress.response_count >= min_response_count:
        return True
    if min_response_count <= 0 and before_progress is None:
        return True
    if ever_generating and progress.has_response_after_last_user is not False:
        return True
    if before_progress is None or progress.has_response_after_last_user is False:
        return False
    if progress.last_response_id and progress.last_response_id != before_progress.last_response_id:
        return True
    if progress.text_hash and progress.text_hash != before_progress.text_hash:
        return True
    if not progress.text_hash and (
        progress.tail != before_progress.tail or progress.text_len != before_progress.text_len
    ):
        return True
    return bool(
        progress.last_user_query_tail
        and progress.last_user_query_tail != before_progress.last_user_query_tail
        and progress.has_response_after_last_user is True
    )


# 检测到取消事件时尝试点击停止生成按钮并抛出 TaskCancelledError
async def _abort_if_cancelled(page: Any, cancel_event: asyncio.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        with suppress(Exception):
            await page.evaluate(_js.CLICK_FIRST_JS, SELECTORS["stop_button"])
        raise TaskCancelledError("任务已被手动取消")


# 轮询等待 Gemini 生成完毕，兼顾无响应超时、防抖稳定与取消中断
async def wait_until_done(
    page: Any,
    poll_interval: float,
    timeout: float,
    min_response_count: int = 0,
    stable_polls: int | None = None,
    *,
    before_progress: Progress | None = None,
    cancel_event: asyncio.Event | None = None,
    no_response_timeout: float | None = None,
) -> Progress:
    required_stable = (
        max(1, stable_polls)
        if stable_polls is not None
        else (2 if hasattr(page, "locator") else 1)
    )
    started_at = time.monotonic()
    deadline = started_at + timeout
    stable_count = 0
    last_signature: tuple[int, int, int, int, str] | None = None
    ever_generating = False

    while True:
        await _abort_if_cancelled(page, cancel_event)
        progress = await poll_progress(page)
        if progress.is_generating:
            ever_generating = True

        new_response_seen = has_new_response(
            progress,
            min_response_count=min_response_count,
            before_progress=before_progress,
            ever_generating=ever_generating,
        )
        has_content = (
            progress.text_len > 0
            or progress.code_block_count > 0
            or progress.generated_file_count > 0
        )
        ready = (
            not progress.is_generating
            and new_response_seen
            and (has_content or required_stable == 1)
        )
        if ready:
            sig = (
                progress.response_count,
                progress.text_len,
                progress.code_block_count,
                progress.generated_file_count,
                progress.text_hash or progress.tail,
            )
            stable_count = stable_count + 1 if last_signature == sig else 1
            last_signature = sig
            if stable_count >= required_stable:
                return progress
        else:
            stable_count = 0
            last_signature = None

        now = time.monotonic()
        if (
            no_response_timeout is not None
            and not ever_generating
            and not new_response_seen
            and (now - started_at) >= no_response_timeout
        ):
            raise TimeoutError(
                f"Gemini 持续无响应停滞超时（>{no_response_timeout:.0f}s 未检测到生成信号）"
            )

        remaining = deadline - now
        if remaining <= 0:
            raise TimeoutError(f"等待 Gemini 回复超时（>{timeout}s）")
        sleep_s = min(poll_interval, remaining)
        if cancel_event is None:
            await asyncio.sleep(sleep_s)
        else:
            with suppress(TimeoutError):
                await asyncio.wait_for(cancel_event.wait(), timeout=sleep_s)
            await _abort_if_cancelled(page, cancel_event)


# 从最新一条模型回复中提取全部代码块（语言与代码正文）
async def extract_code(page: Any) -> list[dict]:
    data = await page.evaluate(_js.EXTRACT_CODE_JS, SELECTORS)
    if not data or not data.get("hasResponse"):
        raise DomError("empty_response", "reply_blocks", "no model-response found")
    return list(data.get("blocks") or [])


# 从最新一条模型回复中提取还原后的 Markdown 正文
async def extract_markdown(page: Any) -> str:
    data = await page.evaluate(_js.EXTRACT_MARKDOWN_JS, SELECTORS)
    if not data or not data.get("hasResponse"):
        raise DomError("empty_response", "reply_blocks", "no model-response found")
    return str(data.get("markdown") or "")


# 提取当前对话页完整的多轮问答记录列表
async def extract_conversation(page: Any) -> list[ConversationTurn]:
    raw = await page.evaluate(_js.EXTRACT_CONVERSATION_JS, SELECTORS)
    return [
        ConversationTurn(
            index=int(item.get("index") or 0),
            role="user" if item.get("role") == "user" else "model",
            text=str(item.get("text") or ""),
            code_blocks=list(item.get("codeBlocks") or []),
        )
        for item in (raw or [])
    ]


# 扫描最新回复中的文件卡片，返回可下载文件元数据列表
async def list_generated_files(page: Any) -> list[GeneratedFile]:
    raw = await page.evaluate(_js.LIST_GENERATED_FILES_JS, SELECTORS)
    return [
        GeneratedFile(name=str(item.get("name") or ""), file_type=str(item.get("fileType") or ""))
        for item in (raw or [])
    ]


# 过滤文件名中的操作系统保留字符并生成安全落盘文件名
def safe_download_filename(raw_name: str | None, file_type: str, fallback_idx: int) -> str:
    base = Path(raw_name or "").name.strip()
    for ch in '<>:"/\\|?*':
        base = base.replace(ch, "_")
    if base in ("", ".", ".."):
        base = f"artifact_{fallback_idx}"
    if not Path(base).suffix and file_type:
        ext = "".join(c for c in file_type.lower() if c.isalnum())
        if ext:
            base = f"{base}.{ext}"
    return base


# 依次触发并下载最新回复中生成的全部文件到指定目录
async def download_generated_files(
    page: Any, dest_dir: Path | str, timeout: float = 60.0
) -> list[GeneratedFile]:
    listed = await list_generated_files(page)
    if not listed:
        return []
    if not hasattr(page, "locator") or not hasattr(page, "expect_download"):
        raise DomError(
            "download_unsupported", "generated_file_download", "当前 Page 对象不支持文件下载捕获"
        )

    out_dir = Path(dest_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    resp_loc = page.locator(", ".join(SELECTORS["reply_blocks"])).last
    cards = resp_loc.locator(", ".join(SELECTORS["generated_file"]))
    card_count = await cards.count()
    btn_sel = ", ".join(SELECTORS["generated_file_download"])
    saved: list[GeneratedFile] = []

    async with ScopedCdpDownloadSession(page) as dl_session:
        for idx in range(card_count):
            meta = listed[idx] if idx < len(listed) else GeneratedFile(name="")
            btn = cards.nth(idx).locator(btn_sel)
            if await btn.count() == 0:
                raise DomError(
                    "selector_broken", "generated_file_download", f"未找到产物下载按钮: index={idx}"
                )
            dl_session.begin_file()
            async with page.expect_download(timeout=timeout * 1000) as dl_info:
                await btn.first.click()
            dl = await dl_info.value

            chosen = safe_download_filename(
                meta.name or getattr(dl, "suggested_filename", None), meta.file_type, idx
            )
            target_path = out_dir / chosen
            stem, suffix = target_path.stem, target_path.suffix
            dup = 1
            while target_path.exists():
                target_path = out_dir / f"{stem}_{dup}{suffix}"
                dup += 1
            size = await save_download_resiliently(
                dl, target_path, session=dl_session, timeout=timeout
            )
            saved.append(
                GeneratedFile(
                    name=target_path.name,
                    file_type=meta.file_type,
                    path=str(target_path),
                    size=size,
                )
            )
    return saved
