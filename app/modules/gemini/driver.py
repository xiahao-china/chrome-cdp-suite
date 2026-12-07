# Gemini 网页端无截图 DOM 驱动 Facade（聚合 page_state / attachments / conversations / extractor）。

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Literal

from app.modules.gemini import _js, attachments, conversations, extractor, page_state
from app.modules.gemini.page_state import (
    AttachmentInfo,
    ConversationItem,
    ConversationTurn,
    DomError,
    GeneratedFile,
    ModelListResult,
    ModelOption,
    ModeState,
    PageState,
    Progress,
    TaskCancelledError,
    ViewportSnapshot,
)

# 向后兼容测试与外部引用的写入脚本别名
_WRITE_PROMPT_JS = _js.WRITE_PROMPT_JS


# Gemini 网页端无截图 DOM 驱动
class GeminiDriver:
    def __init__(self, page: Any) -> None:
        self.page = page

    async def check_state(self) -> PageState:
        return await page_state.check_state(self.page)

    async def snapshot_viewport(self) -> ViewportSnapshot:
        return await page_state.snapshot_viewport(self.page)

    async def _ensure_sidebar_open(self) -> None:
        await conversations.ensure_sidebar_open(self.page)

    async def list_conversations(self, limit: int = 50) -> list[ConversationItem]:
        return await conversations.list_conversations(self.page, limit=limit)

    async def new_chat(self) -> None:
        await conversations.new_chat(self.page)

    async def select_conversation(self, target: str) -> PageState:
        return await conversations.select_conversation(self.page, target)

    async def get_mode(self) -> ModeState:
        return await page_state.get_mode(self.page)

    async def set_mode(self, mode: Literal["chat", "task"]) -> ModeState:
        return await page_state.set_mode(self.page, mode)

    async def _close_overlay_if_any(self) -> None:
        await page_state.close_overlay_if_any(self.page)

    async def _click_selector(self, selector_key: str, timeout: float = 15.0) -> str:
        return await page_state.click_selector(self.page, selector_key, timeout=timeout)

    async def get_models(self) -> ModelListResult:
        return await page_state.get_models(self.page)

    async def switch_model(self, tier: str) -> str | None:
        return await page_state.switch_model(self.page, tier)

    async def list_attachments(self) -> list[AttachmentInfo]:
        return await attachments.list_attachments(self.page)

    async def clear_attachments(self) -> int:
        return await attachments.clear_attachments(self.page)

    async def upload_attachments(
        self,
        paths: list[str | Path] | str | Path,
        kind: Literal["auto", "image", "document", "archive"] = "auto",
        timeout: float | None = None,
    ) -> list[AttachmentInfo]:
        return await attachments.upload_attachments(self.page, paths, kind=kind, timeout=timeout)

    async def upload_image(
        self, path: str | Path, timeout: float | None = None
    ) -> list[AttachmentInfo]:
        return await self.upload_attachments(path, kind="image", timeout=timeout)

    async def upload_document(
        self, path: str | Path, timeout: float | None = None
    ) -> list[AttachmentInfo]:
        return await self.upload_attachments(path, kind="document", timeout=timeout)

    async def upload_archive(
        self, path: str | Path, timeout: float | None = None
    ) -> list[AttachmentInfo]:
        return await self.upload_attachments(path, kind="archive", timeout=timeout)

    async def fill_prompt(self, prompt: str) -> None:
        await conversations.fill_prompt(self.page, prompt)

    async def click_send(self) -> None:
        await conversations.click_send(self.page)

    async def send_prompt(self, prompt: str) -> None:
        await conversations.send_prompt(self.page, prompt)

    async def poll_progress(self) -> Progress:
        return await extractor.poll_progress(self.page)

    @staticmethod
    def _has_new_response(
        progress: Progress,
        *,
        min_response_count: int,
        before_progress: Progress | None,
        ever_generating: bool,
    ) -> bool:
        return extractor.has_new_response(
            progress,
            min_response_count=min_response_count,
            before_progress=before_progress,
            ever_generating=ever_generating,
        )

    async def wait_until_done(
        self,
        poll_interval: float,
        timeout: float,
        min_response_count: int = 0,
        stable_polls: int | None = None,
        *,
        before_progress: Progress | None = None,
        cancel_event: asyncio.Event | None = None,
        no_response_timeout: float | None = None,
    ) -> Progress:
        return await extractor.wait_until_done(
            self.page,
            poll_interval,
            timeout,
            min_response_count=min_response_count,
            stable_polls=stable_polls,
            before_progress=before_progress,
            cancel_event=cancel_event,
            no_response_timeout=no_response_timeout,
        )

    async def extract_code(self) -> list[dict]:
        return await extractor.extract_code(self.page)

    async def extract_markdown(self) -> str:
        return await extractor.extract_markdown(self.page)

    async def extract_conversation(self) -> list[ConversationTurn]:
        return await extractor.extract_conversation(self.page)

    async def list_generated_files(self) -> list[GeneratedFile]:
        return await extractor.list_generated_files(self.page)

    @staticmethod
    def _safe_download_filename(raw_name: str | None, file_type: str, fallback_idx: int) -> str:
        return extractor.safe_download_filename(raw_name, file_type, fallback_idx)

    async def download_generated_files(
        self, dest_dir: Path | str, timeout: float = 60.0
    ) -> list[GeneratedFile]:
        return await extractor.download_generated_files(self.page, dest_dir, timeout=timeout)


__all__ = [
    "AttachmentInfo",
    "ConversationItem",
    "ConversationTurn",
    "DomError",
    "GeminiDriver",
    "GeneratedFile",
    "ModeState",
    "ModelListResult",
    "ModelOption",
    "PageState",
    "Progress",
    "TaskCancelledError",
    "ViewportSnapshot",
    "_WRITE_PROMPT_JS",
]
