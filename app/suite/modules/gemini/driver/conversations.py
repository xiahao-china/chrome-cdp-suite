# Gemini 侧边栏会话导航、新建对话与提示词输入发送模块。

from __future__ import annotations

import asyncio
from typing import Any

from app.suite.modules.gemini.driver import _js
from app.suite.modules.gemini.driver.page_state import (
    ConversationItem,
    DomError,
    PageState,
    check_state,
    click_selector,
)
from app.suite.modules.gemini.driver.selectors import SELECTORS


# 若左侧边栏处于收起状态或仍在异步水合，等待对话列表渲染后再读取
async def ensure_sidebar_open(page: Any) -> None:
    items = await page.evaluate(
        _js.LIST_CONVERSATIONS_JS,
        {"itemSelectors": SELECTORS["conversation_item"], "limit": 1},
    )
    if items:
        return
    clicked = await page.evaluate(_js.CLICK_FIRST_JS, SELECTORS["sidebar_open_button"])
    if clicked:
        await asyncio.sleep(0.5)
    if hasattr(page, "wait_for_selector"):
        try:
            await page.wait_for_selector(SELECTORS["conversation_item"][0], timeout=5000)
        except Exception:
            pass


# 获取左侧边栏中的历史对话列表
async def list_conversations(page: Any, limit: int = 50) -> list[ConversationItem]:
    await ensure_sidebar_open(page)
    raw = await page.evaluate(
        _js.LIST_CONVERSATIONS_JS,
        {"itemSelectors": SELECTORS["conversation_item"], "limit": limit},
    )
    return [
        ConversationItem(
            thread_id=str(item["threadId"]),
            title=str(item["title"]),
            href=str(item["href"]),
            active=bool(item["active"]),
        )
        for item in (raw or [])
    ]


# 开启新对话：优先点击页面 new_chat_button，未命中时直接导航回 /app 首页
async def new_chat(page: Any) -> None:
    new_chat_selectors = SELECTORS.get("new_chat_button") or []
    if new_chat_selectors:
        hit = await page.evaluate(_js.CLICK_FIRST_JS, new_chat_selectors)
        if hit:
            await asyncio.sleep(0.6)
            state = await check_state(page)
            if state.url.rstrip("/").endswith("/app") and state.has_editor:
                return
    await page.goto("https://gemini.google.com/app", wait_until="domcontentloaded")
    if hasattr(page, "wait_for_selector"):
        await page.wait_for_selector(SELECTORS["prompt_input"][0], timeout=15000)


# 按 thread_id、href 或标题子串切换历史对话（优先侧边栏点击，兜底直接跳转 URL）
async def select_conversation(page: Any, target: str) -> PageState:
    normalized = target.strip()
    if normalized.startswith("https://gemini.google.com"):
        normalized = normalized.removeprefix("https://gemini.google.com")
    convs = await list_conversations(page, limit=100)
    matched = next(
        (
            c
            for c in convs
            if c.thread_id == normalized
            or c.href == normalized
            or f"/app/{normalized}" == c.href
        ),
        None,
    )
    if matched is None:
        lowered = normalized.lower()
        matched = next((c for c in convs if lowered in c.title.lower()), None)

    if matched is not None and hasattr(page, "locator"):
        link = page.locator(f'a[href="{matched.href}"]')
        if await link.count() > 0:
            await link.first.click()
            await page.wait_for_function(
                "(tid) => location.pathname.includes(tid)",
                arg=matched.thread_id,
                timeout=15000,
            )
            try:
                await page.wait_for_selector(SELECTORS["reply_blocks"][0], timeout=8000)
            except Exception:
                pass
            await asyncio.sleep(0.5)
            return await check_state(page)

    if matched is not None:
        target_url = f"https://gemini.google.com{matched.href}"
    elif normalized.startswith("/app/"):
        target_url = f"https://gemini.google.com{normalized}"
    elif "/" not in normalized and len(normalized) >= 8:
        target_url = f"https://gemini.google.com/app/{normalized}"
    else:
        raise DomError("conversation_not_found", "conversation_item", f"未找到历史对话: {target}")

    await page.goto(target_url, wait_until="domcontentloaded")
    if hasattr(page, "wait_for_selector"):
        await page.wait_for_selector(SELECTORS["prompt_input"][0], timeout=15000)
        try:
            await page.wait_for_selector(SELECTORS["reply_blocks"][0], timeout=8000)
        except Exception:
            pass
        await asyncio.sleep(0.5)
    return await check_state(page)


# 以兼容 TrustedHTML 的方式向富文本输入框写入 prompt（仅填充不发送）
async def fill_prompt(page: Any, prompt: str) -> None:
    write_res = await page.evaluate(
        _js.WRITE_PROMPT_JS,
        {"prompt": prompt, "promptSelectors": SELECTORS["prompt_input"]},
    )
    if not write_res or not write_res.get("ok"):
        detail = (write_res or {}).get("error", "editor not found")
        raise DomError("selector_broken", "prompt_input", str(detail))


# 点击发送按钮；真实页面下短暂等待按钮解除 disabled 状态
async def click_send(page: Any) -> None:
    await click_selector(page, "send_button", timeout=5.0)


# 写入 prompt 并短暂停顿等待前端响应 input 事件后点击发送
async def send_prompt(page: Any, prompt: str) -> None:
    await fill_prompt(page, prompt)
    await asyncio.sleep(0.3)
    await click_send(page)
