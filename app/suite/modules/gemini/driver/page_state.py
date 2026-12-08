# Gemini 网页状态探测、模式切换与模型选择模块（模型数据结构委托 models 并兼容重导出）。

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from app.suite.modules.gemini.driver import _js
from app.suite.modules.gemini.driver.models import (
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
from app.suite.modules.gemini.driver.selectors import SELECTORS

# 模型档位别名到网页菜单关键词（中英文及 data-test-id）的映射表
_MODEL_TIER_KEYWORDS: dict[str, list[str]] = {
    "thinking": ["neon", "thinking", "pro", "更深入"],
    "pro": ["neon", "pro", "thinking", "更深入"],
    "neon": ["neon", "更深入"],
    "flash": ["hydrogen", "flash", "fast", "日常帮助", "快速"],
    "fast": ["hydrogen", "fast", "flash", "日常帮助", "快速"],
    "hydrogen": ["hydrogen", "日常帮助"],
    "auto": ["自动", "auto"],
    "自动": ["自动", "auto"],
    "ultra": ["carbon", "ultra", "复杂工作"],
    "carbon": ["carbon", "复杂工作"],
}


# 发送 Escape 键关闭可能遗留的模型/上传弹层
async def close_overlay_if_any(page: Any) -> None:
    if hasattr(page, "keyboard"):
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.2)


# 按候选选择器列表尝试点击；真实页面下轮询等待 Angular 水合完成，超时抛 DomError
async def click_selector(page: Any, selector_key: str, timeout: float = 15.0) -> str:
    selectors = SELECTORS[selector_key]
    deadline = time.monotonic() + (timeout if hasattr(page, "locator") else 0.0)
    while True:
        hit = await page.evaluate(_js.CLICK_FIRST_JS, selectors)
        if hit:
            return str(hit)
        if time.monotonic() >= deadline:
            raise DomError("selector_broken", selector_key, f"{selector_key} not found")
        await asyncio.sleep(0.25)


# 检查当前页面 URL、登录态、输入框、模型档位与回复数
async def check_state(page: Any) -> PageState:
    data = await page.evaluate(_js.CHECK_STATE_JS, SELECTORS)
    url = str(data.get("url") or "")
    logged_out = bool(data.get("loggedOut")) or url.startswith("https://accounts.google.com")
    return PageState(
        url=url,
        logged_in=not logged_out,
        has_editor=bool(data.get("hasEditor")),
        model_label=data.get("modeLabel"),
        response_count=int(data.get("responseCount") or 0),
    )


# 获取当前对话框模式：chat（普通对话）或 task（任务模式）
async def get_mode(page: Any) -> ModeState:
    data = await page.evaluate(_js.GET_MODE_JS, SELECTORS)
    mode_val: Literal["chat", "task"] = "task" if data.get("mode") == "task" else "chat"
    return ModeState(
        mode=mode_val,
        locked=bool(data.get("locked")),
        available=list(data.get("available") or []),
    )


# 采集当前视窗交互状态快照，用于判断新对话页是否残留草稿或附件
async def snapshot_viewport(page: Any) -> ViewportSnapshot:
    data = await page.evaluate(_js.VIEWPORT_SNAPSHOT_JS, SELECTORS)
    return ViewportSnapshot(
        url=str(data.get("url") or ""),
        mode=await get_mode(page),
        model_label=data.get("modelLabel"),
        editor_text=str(data.get("editorText") or ""),
        attachment_count=int(data.get("attachmentCount") or 0),
        attachments=list(data.get("attachments") or []),
        can_send=bool(data.get("canSend")),
        is_generating=bool(data.get("isGenerating")),
        user_query_count=int(data.get("userQueryCount") or 0),
        response_count=int(data.get("responseCount") or 0),
    )


# 切换新对话页的对话模式为普通对话（chat）或任务模式（task）
async def set_mode(page: Any, mode: Literal["chat", "task"]) -> ModeState:
    current = await get_mode(page)
    if current.mode == mode:
        return current
    if current.locked:
        cur_url = str(getattr(page, "url", "") or "").rstrip("/")
        if cur_url.endswith("/app") and hasattr(page, "locator"):
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                await asyncio.sleep(0.5)
                current = await get_mode(page)
                if not current.locked:
                    break
    if current.mode == mode:
        return current
    if current.locked:
        raise DomError(
            "mode_locked",
            "mode_segmented_button",
            "已有对话不可切换任务/普通模式，请先调用 new_chat()",
        )
    label = "任务" if mode == "task" else "对话"
    alt_label = "Task" if mode == "task" else "Chat"
    if hasattr(page, "locator"):
        btn = page.locator(SELECTORS["mode_segmented_button"][0], has_text=label)
        if await btn.count() == 0:
            btn = page.locator(SELECTORS["mode_segmented_button"][0], has_text=alt_label)
        if await btn.count() == 0:
            raise DomError("selector_broken", "mode_segmented_button", f"未找到模式按钮: {label}")
        await btn.first.click()
        await asyncio.sleep(0.4)
    else:
        clicked = await page.evaluate(_js.CLICK_FIRST_JS, SELECTORS["mode_segmented_button"])
        if not clicked:
            raise DomError("selector_broken", "mode_segmented_button", "mode button not found")

    updated = await get_mode(page)
    if updated.mode != mode:
        raise DomError(
            "mode_switch_failed",
            "mode_segmented_button",
            f"目标模式={mode}, 实际={updated.mode}",
        )
    return updated


# 打开模型选择菜单并读取当前可用模型选项与思考等级列表
async def get_models(page: Any) -> ModelListResult:
    await click_selector(page, "model_switcher")
    state = await check_state(page)
    await asyncio.sleep(0.35)
    try:
        menu_data = await page.evaluate(_js.READ_MODEL_MENU_JS, SELECTORS)
        if not menu_data:
            raise DomError("selector_broken", "model_menu", "model menu did not open")
        options = [
            ModelOption(
                label=str(item["label"]),
                test_id=item.get("testId"),
                selected=bool(item.get("selected")),
                disabled=bool(item.get("disabled")),
            )
            for item in menu_data.get("options", [])
        ]
        levels = [
            ModelOption(
                label=str(item["label"]),
                test_id=item.get("testId"),
                selected=bool(item.get("selected")),
                disabled=bool(item.get("disabled")),
            )
            for item in menu_data.get("thinkingLevels", [])
        ]
        return ModelListResult(
            current_label=state.model_label, options=options, thinking_levels=levels
        )
    finally:
        await close_overlay_if_any(page)


# 切换 Gemini 模型档位或思考等级（若当前已处于目标档位则直接跳过点击）
async def switch_model(page: Any, tier: str) -> str | None:
    keywords = _MODEL_TIER_KEYWORDS.get(tier.lower(), [tier.lower()])
    state = await check_state(page)
    if state.model_label and any(kw in state.model_label.lower() for kw in keywords):
        return state.model_label
    await click_selector(page, "model_switcher")
    await asyncio.sleep(0.35)
    selected = await page.evaluate(_js.SELECT_MODEL_OPTION_JS, keywords)
    if not selected:
        await close_overlay_if_any(page)
        raise DomError("selector_broken", "model_switcher", f"model option not found for {tier}")
    await asyncio.sleep(0.35)
    return str(selected)


__all__ = [
    "AttachmentInfo",
    "ConversationItem",
    "ConversationTurn",
    "DomError",
    "GeneratedFile",
    "ModeState",
    "ModelListResult",
    "ModelOption",
    "PageState",
    "Progress",
    "TaskCancelledError",
    "ViewportSnapshot",
    "check_state",
    "click_selector",
    "close_overlay_if_any",
    "get_mode",
    "get_models",
    "set_mode",
    "snapshot_viewport",
    "switch_model",
]
