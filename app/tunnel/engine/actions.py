# 高层页面交互原语实现：执行 UI 动作序列与网络响应捕获。

from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.tunnel.engine.download import ScopedCdpDownloadSession, save_download_resiliently
from app.tunnel.engine.locators import resolve_action_locator, resolve_safe_download_path


# 执行单步交互动作并返回结构化结果
async def _execute_action_step(
    page: Any,
    idx: int,
    action: dict[str, Any],
    *,
    timeout_ms: int,
    allowed_download_root: Path,
    allow_bring_to_front: bool = False,
) -> dict[str, Any]:
    kind = str(action.get("type") or "").strip().lower()
    selector = action.get("selector")
    locator_chain = action.get("locator_chain")
    act_timeout = int(action.get("timeout_ms") or timeout_ms)

    if kind == "goto":
        target_url = str(action.get("url") or "")
        if not target_url:
            raise ValueError(f"第 {idx} 步 goto 缺少 url")
        wait_until = str(action.get("wait_until") or "domcontentloaded")
        await page.goto(target_url, wait_until=wait_until, timeout=act_timeout)
        return {"step": idx, "type": kind, "url": str(page.url or "")}

    if kind == "bring_to_front":
        if allow_bring_to_front and hasattr(page, "bring_to_front"):
            await page.bring_to_front()
            return {"step": idx, "type": kind}
        return {"step": idx, "type": kind, "skipped": True}

    if kind == "sleep":
        ms = max(0, min(30000, int(action.get("ms") or 300)))
        await asyncio.sleep(ms / 1000.0)
        return {"step": idx, "type": kind, "ms": ms}

    if kind == "wait_for_selector":
        state = action.get("state")
        wait_kwargs: dict[str, Any] = {"timeout": act_timeout}
        if state:
            wait_kwargs["state"] = state
        if locator_chain or action.get("has_text") is not None or action.get("nth") is not None:
            loc = resolve_action_locator(page, action, default_first=True)
            await loc.wait_for(**wait_kwargs)
        else:
            if not selector:
                raise ValueError(f"第 {idx} 步 wait_for_selector 缺少 selector")
            await page.wait_for_selector(selector, **wait_kwargs)
        return {"step": idx, "type": kind, "selector": selector}

    if kind == "wait_for_function":
        expr = str(action.get("expression") or "")
        if not expr:
            raise ValueError(f"第 {idx} 步 wait_for_function 缺少 expression")
        handle = await page.wait_for_function(expr, arg=action.get("arg"), timeout=act_timeout)
        val: Any = True
        if hasattr(handle, "json_value"):
            with suppress(Exception):
                val = await handle.json_value()
        return {"step": idx, "type": kind, "value": val}

    if kind == "count":
        loc = resolve_action_locator(page, action, default_first=False)
        return {"step": idx, "type": kind, "count": int(await loc.count())}

    if kind == "hover":
        loc = resolve_action_locator(page, action, default_first=True)
        await loc.hover(timeout=act_timeout)
        return {"step": idx, "type": kind, "selector": selector}

    if kind in ("scroll", "mouse_wheel"):
        if selector or locator_chain:
            loc = resolve_action_locator(page, action, default_first=True)
            if hasattr(loc, "scroll_into_view_if_needed"):
                await loc.scroll_into_view_if_needed(timeout=act_timeout)
        dx = int(action.get("dx") or 0)
        dy = int(action.get("dy") if action.get("dy") is not None else 600)
        if (dx or dy) and hasattr(page, "mouse"):
            await page.mouse.wheel(dx, dy)
        return {"step": idx, "type": kind, "dx": dx, "dy": dy}

    if kind == "click":
        loc = resolve_action_locator(page, action, default_first=True)
        click_kwargs: dict[str, Any] = {"timeout": act_timeout}
        if action.get("force"):
            click_kwargs["force"] = True
        await loc.click(**click_kwargs)
        return {"step": idx, "type": kind, "selector": selector}

    if kind == "fill":
        text = str(action.get("text") or "")
        loc = resolve_action_locator(page, action, default_first=True)
        delay_ms = action.get("delay_ms")
        if delay_ms and hasattr(loc, "press_sequentially"):
            await loc.fill("", timeout=act_timeout)
            await loc.press_sequentially(text, delay=int(delay_ms), timeout=act_timeout)
        else:
            await loc.fill(text, timeout=act_timeout)
        return {"step": idx, "type": kind, "selector": selector}

    if kind == "press":
        key = str(action.get("key") or "Enter")
        if selector or locator_chain:
            loc = resolve_action_locator(page, action, default_first=True)
            await loc.press(key, timeout=act_timeout)
        else:
            await page.keyboard.press(key)
        return {"step": idx, "type": kind, "selector": selector, "key": key}

    if kind == "upload_files":
        raw_files = action.get("files") or []
        if not raw_files:
            raise ValueError(f"第 {idx} 步 upload_files 缺少 files 列表")
        resolved_files: list[str] = []
        for fpath in raw_files:
            p = Path(str(fpath)).resolve()
            if not p.is_file():
                raise FileNotFoundError(f"上传文件不存在: {p}")
            resolved_files.append(str(p))
        loc = resolve_action_locator(page, action, default_first=True)
        await loc.set_input_files(resolved_files)
        return {
            "step": idx,
            "type": kind,
            "selector": selector,
            "uploaded_count": len(resolved_files),
        }

    if kind == "download_click":
        save_rel = str(action.get("save_as") or "").strip()
        if not save_rel:
            save_rel = f"dl_{int(time.time() * 1000)}_{uuid4().hex[:6]}.bin"
        target_path = resolve_safe_download_path(save_rel, allowed_download_root)
        target_loc = resolve_action_locator(page, action, default_first=True)
        async with ScopedCdpDownloadSession(page) as dl_session:
            dl_session.begin_file()
            async with page.expect_download(timeout=act_timeout) as dl_info:
                await target_loc.click(timeout=act_timeout)
            dl = await dl_info.value
            size = await save_download_resiliently(
                dl,
                target_path,
                session=dl_session,
                timeout=max(5.0, act_timeout / 1000.0),
            )
        return {
            "step": idx,
            "type": kind,
            "selector": selector,
            "saved_path": str(target_path),
            "suggested_filename": str(getattr(dl, "suggested_filename", "") or ""),
            "size_bytes": size,
        }

    if kind == "evaluate":
        expr = str(action.get("expression") or "")
        if not expr:
            raise ValueError(f"第 {idx} 步 evaluate 缺少 expression")
        arg = action.get("arg")
        val = await (page.evaluate(expr, arg) if arg is not None else page.evaluate(expr))
        return {"step": idx, "type": kind, "result": val}

    raise ValueError(f"不支持的交互动作类型: {kind!r}")


# 在指定命名空间页签执行高层 UI 交互序列并可选捕获匹配响应
async def interact_on_page(
    engine: Any,
    *,
    namespace: str,
    session_key: str = "default",
    url: str | None = None,
    actions: list[dict[str, Any]],
    allowed_download_root: Path,
    timeout_ms: int = 30000,
    capture_url_patterns: list[str] | None = None,
    bring_to_front: bool = False,
    is_sensitive: bool = False,
    skip_pace: bool = False,
    request_weight: int = 1,
) -> dict[str, Any]:
    pool = engine.get_namespace(namespace)
    started = time.time()
    async with pool.lock:
        ctx = await engine.get_default_context()
        entry, created = await pool.ensure_tab_unlocked(
            ctx,
            session_key=session_key,
            url=url,
            timeout_ms=timeout_ms,
            count_request=True,
            page_factory=engine._make_page_factory(pool),
        )
        if not skip_pace:
            await pool.throttle.wait_before_request(
                is_sensitive=is_sensitive, weight=request_weight
            )

        page = entry.page
        allow_front = bool(engine.cfg.ui_bring_to_front)
        want_front = allow_front and (bring_to_front or pool.policy.separate_window)
        if want_front and hasattr(page, "bring_to_front"):
            with suppress(Exception):
                await page.bring_to_front()

        results: list[dict[str, Any]] = []
        captured_responses: list[dict[str, Any]] = []
        pending_capture_tasks: list[asyncio.Task[Any]] = []
        patterns = [p for p in (capture_url_patterns or []) if p]

        # 监听页面响应事件并按 URL 规则过滤收集目标接口负载
        def _on_response(resp: Any) -> None:
            if len(captured_responses) >= 20:
                return
            resp_url = str(getattr(resp, "url", "") or "")
            if not any(pat in resp_url for pat in patterns):
                return

            # 异步读取匹配响应的状态码与正文并写入捕获列表
            async def _collect() -> None:
                with suppress(Exception):
                    status = int(getattr(resp, "status", 0) or 0)
                    item: dict[str, Any] = {"url": resp_url, "status": status}
                    body_text = await resp.text()
                    if body_text and len(body_text) <= 524_288:
                        try:
                            item["json"] = json.loads(body_text)
                        except Exception:
                            item["text"] = body_text[:4000]
                    elif body_text:
                        item["text"] = body_text[:4000]
                    if len(captured_responses) < 20:
                        captured_responses.append(item)

            pending_capture_tasks.append(asyncio.create_task(_collect()))

        listener_attached = False
        if patterns and hasattr(page, "on") and hasattr(page, "remove_listener"):
            page.on("response", _on_response)
            listener_attached = True

        try:
            for idx, action in enumerate(actions):
                step_res = await _execute_action_step(
                    page,
                    idx,
                    action,
                    timeout_ms=timeout_ms,
                    allowed_download_root=allowed_download_root,
                    allow_bring_to_front=allow_front,
                )
                results.append(step_res)
        finally:
            if pending_capture_tasks:
                await asyncio.gather(*pending_capture_tasks, return_exceptions=True)
            if listener_attached:
                with suppress(Exception):
                    page.remove_listener("response", _on_response)
            if not skip_pace:
                pool.throttle.mark_request_completed()

        resp_payload: dict[str, Any] = {
            "ok": True,
            "namespace": pool.policy.name,
            "session_key": session_key,
            "created": created,
            "url": str(page.url or "").split("?", 1)[0],
            "results": results,
            "elapsed_ms": int((time.time() - started) * 1000),
        }
        if patterns:
            resp_payload["captured_responses"] = captured_responses
        return resp_payload
