# Gemini 网页端无截图 DOM 驱动 Facade（聚合 page_state / attachments / conversations / extractor）。

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Literal

from app.suite.modules.gemini.driver import _js, attachments, conversations, extractor, page_state
from app.suite.modules.gemini.driver.page_state import (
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
    # 绑定用于驱动 Gemini 网页的页面代理对象
    def __init__(self, page: Any) -> None:
        self.page = page

    # 检查当前 Gemini 页面 URL、登录态与编辑器就绪状态
    async def check_state(self) -> PageState:
        return await page_state.check_state(self.page)

    # 抓取当前视口模式、模型标签与输入框内容快照
    async def snapshot_viewport(self) -> ViewportSnapshot:
        return await page_state.snapshot_viewport(self.page)

    # 确保 Gemini 左侧历史对话侧边栏处于展开状态
    async def _ensure_sidebar_open(self) -> None:
        await conversations.ensure_sidebar_open(self.page)

    # 读取左侧侧边栏中的历史对话条目列表
    async def list_conversations(self, limit: int = 50) -> list[ConversationItem]:
        return await conversations.list_conversations(self.page, limit=limit)

    # 点击开启一个全新的 Gemini 空白对话
    async def new_chat(self) -> None:
        await conversations.new_chat(self.page)

    # 按 URL 或标题切换到指定历史对话并返回页面状态
    async def select_conversation(self, target: str) -> PageState:
        return await conversations.select_conversation(self.page, target)

    # 读取当前对话所处的模式状态（chat / task）
    async def get_mode(self) -> ModeState:
        return await page_state.get_mode(self.page)

    # 切换 Gemini 对话模式（普通对话或任务模式）
    async def set_mode(self, mode: Literal["chat", "task"]) -> ModeState:
        return await page_state.set_mode(self.page, mode)

    # 关闭页面上可能遮挡操作的浮层或弹窗
    async def _close_overlay_if_any(self) -> None:
        await page_state.close_overlay_if_any(self.page)

    # 按选择器键名等待并点击匹配的页面元素
    async def _click_selector(self, selector_key: str, timeout: float = 15.0) -> str:
        return await page_state.click_selector(self.page, selector_key, timeout=timeout)

    # 读取模型下拉菜单中当前选中与全部可选模型列表
    async def get_models(self) -> ModelListResult:
        return await page_state.get_models(self.page)

    # 将当前对话切换到目标模型档位（如 thinking / pro）
    async def switch_model(self, tier: str) -> str | None:
        return await page_state.switch_model(self.page, tier)

    # 列出当前输入框中已挂载的附件清单
    async def list_attachments(self) -> list[AttachmentInfo]:
        return await attachments.list_attachments(self.page)

    # 清空输入框中残留的全部附件并返回清除数量
    async def clear_attachments(self) -> int:
        return await attachments.clear_attachments(self.page)

    # 上传一个或多个本地文件附件并等待页面解析就绪
    async def upload_attachments(
        self,
        paths: list[str | Path] | str | Path,
        kind: Literal["auto", "image", "document", "archive"] = "auto",
        timeout: float | None = None,
    ) -> list[AttachmentInfo]:
        return await attachments.upload_attachments(self.page, paths, kind=kind, timeout=timeout)

    # 快捷上传单张图片附件
    async def upload_image(
        self, path: str | Path, timeout: float | None = None
    ) -> list[AttachmentInfo]:
        return await self.upload_attachments(path, kind="image", timeout=timeout)

    # 快捷上传单个文档附件
    async def upload_document(
        self, path: str | Path, timeout: float | None = None
    ) -> list[AttachmentInfo]:
        return await self.upload_attachments(path, kind="document", timeout=timeout)

    # 快捷上传单个压缩包附件
    async def upload_archive(
        self, path: str | Path, timeout: float | None = None
    ) -> list[AttachmentInfo]:
        return await self.upload_attachments(path, kind="archive", timeout=timeout)

    # 将提示词文本写入 Gemini 富文本输入框
    async def fill_prompt(self, prompt: str) -> None:
        await conversations.fill_prompt(self.page, prompt)

    # 点击发送按钮提交当前输入框中的提示词
    async def click_send(self) -> None:
        await conversations.click_send(self.page)

    # 写入提示词并点击发送（组合 fill_prompt 与 click_send）
    async def send_prompt(self, prompt: str) -> None:
        await conversations.send_prompt(self.page, prompt)

    # 采样当前回复生成进度（是否生成中、回复数与代码块数）
    async def poll_progress(self) -> Progress:
        return await extractor.poll_progress(self.page)

    # 判断当前进度相较发送前基线是否已出现新回复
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

    # 持续轮询页面进度直至 Gemini 回复生成完成、取消或超时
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

    # 提取最新一条 Gemini 回复中的所有代码块列表
    async def extract_code(self) -> list[dict]:
        return await extractor.extract_code(self.page)

    # 提取最新一条 Gemini 回复的完整 Markdown 正文
    async def extract_markdown(self) -> str:
        return await extractor.extract_markdown(self.page)

    # 提取当前对话页全部多轮用户与模型发言历史
    async def extract_conversation(self) -> list[ConversationTurn]:
        return await extractor.extract_conversation(self.page)

    # 列出最新回复中可下载的生成文件条目
    async def list_generated_files(self) -> list[GeneratedFile]:
        return await extractor.list_generated_files(self.page)

    # 清洗生成文件名中的非法字符并补齐默认扩展名
    @staticmethod
    def _safe_download_filename(raw_name: str | None, file_type: str, fallback_idx: int) -> str:
        return extractor.safe_download_filename(raw_name, file_type, fallback_idx)

    # 将最新回复中的所有生成文件下载保存到目标目录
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
