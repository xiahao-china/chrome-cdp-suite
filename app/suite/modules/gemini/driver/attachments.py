# Gemini 附件上传、预览列表、错误弹窗检测与残留清理模块。

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from app.suite.modules.gemini.driver import _js
from app.suite.modules.gemini.driver.page_state import (
    AttachmentInfo,
    DomError,
    close_overlay_if_any,
)
from app.suite.modules.gemini.driver.selectors import SELECTORS

# 归类为媒体上传通道（file_input_image）的文件扩展名集合
_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".svg",
    ".mp4",
    ".mov",
    ".webm",
}


# 读取当前输入区已挂载的附件预览列表及其加载状态
async def list_attachments(page: Any) -> list[AttachmentInfo]:
    raw = await page.evaluate(_js.ATTACHMENTS_STATE_JS, SELECTORS)
    return [
        AttachmentInfo(
            name=str(item.get("name") or ""),
            is_image=bool(item.get("isImage")),
            loading=bool(item.get("loading")),
        )
        for item in (raw or [])
    ]


# 清理输入框上方残留或上传卡住的附件预览卡片；若卡死无法移除则刷新页面兜底
async def clear_attachments(page: Any) -> int:
    clicked = 0
    with suppress(Exception):
        clicked = int(await page.evaluate(_js.CLEAR_ATTACHMENTS_JS) or 0)
    await asyncio.sleep(0.3)
    remaining: list[AttachmentInfo] = []
    with suppress(Exception):
        remaining = await list_attachments(page)
    if any(att.loading for att in remaining) and hasattr(page, "reload"):
        with suppress(Exception):
            await page.reload(wait_until="domcontentloaded", timeout=15000)
    return clicked


# 定位隐藏的 file input；若尚未渲染则先点击“上传和工具”按钮触发挂载
async def _ensure_file_input(page: Any, selectors: list[str]) -> Any:
    for sel in selectors:
        loc = page.locator(sel)
        if await loc.count() > 0:
            return loc.first
    clicked = await page.evaluate(_js.CLICK_FIRST_JS, SELECTORS["upload_menu_button"])
    if not clicked:
        raise DomError("selector_broken", "upload_menu_button", "未找到上传和工具按钮")
    await asyncio.sleep(0.4)
    for sel in selectors:
        loc = page.locator(sel)
        if await loc.count() > 0:
            return loc.first
    return None


# 上传图片、文档或压缩包附件，实时检测页面错误提示并轮询等待上传进度完成
async def upload_attachments(
    page: Any,
    paths: list[str | Path] | str | Path,
    kind: Literal["auto", "image", "document", "archive"] = "auto",
    timeout: float | None = None,
) -> list[AttachmentInfo]:
    path_list = [Path(paths)] if isinstance(paths, (str, Path)) else [Path(p) for p in paths]
    if not path_list:
        return await list_attachments(page)

    resolved: list[Path] = []
    for p in path_list:
        if not p.is_file():
            raise FileNotFoundError(f"待上传附件不存在: {p}")
        resolved.append(p.resolve())

    if timeout is None:
        total_mb = sum(p.stat().st_size for p in resolved) / (1024 * 1024)
        eff_timeout = min(180.0, max(30.0, 30.0 + total_mb * 10.0))
    else:
        eff_timeout = float(timeout)

    before = await list_attachments(page)
    expected_total = len(before) + len(resolved)

    image_files: list[str] = []
    doc_files: list[str] = []
    for p in resolved:
        is_img = kind == "image" or (kind == "auto" and p.suffix.lower() in _IMAGE_EXTENSIONS)
        if is_img:
            image_files.append(str(p))
        else:
            doc_files.append(str(p))

    if not hasattr(page, "locator"):
        raise RuntimeError("upload_attachments 需要真实 Playwright Page 支持 set_input_files")

    if image_files:
        img_input = await _ensure_file_input(page, SELECTORS["file_input_image"])
        if img_input is None:
            await close_overlay_if_any(page)
            raise DomError("selector_broken", "file_input_image", "未找到图片上传 input")
        await img_input.set_input_files(image_files)
        await asyncio.sleep(0.3)

    if doc_files:
        doc_input = await _ensure_file_input(page, SELECTORS["file_input_file"])
        if doc_input is None:
            await close_overlay_if_any(page)
            raise DomError("selector_broken", "file_input_file", "未找到文档/压缩包上传 input")
        await doc_input.set_input_files(doc_files)
        await asyncio.sleep(0.3)

    await close_overlay_if_any(page)

    deadline = time.monotonic() + eff_timeout
    try:
        while True:
            upload_error = await page.evaluate(_js.CHECK_UPLOAD_ERROR_JS)
            if upload_error:
                raise DomError("upload_failed", "attachment_preview", str(upload_error))
            current = await list_attachments(page)
            if len(current) >= expected_total and all(not a.loading for a in current):
                return current
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"等待附件上传完成超时（>{eff_timeout:.1f}s）："
                    f"期望 {expected_total} 个，当前 {len(current)} 个"
                )
            await asyncio.sleep(0.4)
    except (TimeoutError, DomError):
        with suppress(Exception):
            await clear_attachments(page)
        raise
