# Gemini Web 隧道页面代理对象：封装 Page、Locator、Keyboard 与下载上下文。

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from app.client.tunnel_client import TunnelClient


class _GeminiDownload:
    def __init__(self, saved_path: str, suggested_filename: str = "") -> None:
        self._saved_path = saved_path
        self.suggested_filename = suggested_filename or Path(saved_path).name

    async def failure(self) -> str | None:
        return None

    async def path(self) -> str:
        return self._saved_path

    async def save_as(self, dst: str | Path) -> None:
        dst_path = Path(dst)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        src_path = Path(self._saved_path)
        if src_path.resolve() != dst_path.resolve():
            shutil.copy2(src_path, dst_path)


class _GeminiDownloadInfo:
    def __init__(self) -> None:
        self._download: _GeminiDownload | None = None

    def set_result(self, dl: _GeminiDownload) -> None:
        self._download = dl

    @property
    async def value(self) -> _GeminiDownload:
        if self._download is None:
            raise RuntimeError("expect_download 上下文中未触发下载动作")
        return self._download


class _GeminiKeyboard:
    def __init__(self, page: _GeminiPage) -> None:
        self._page = page

    async def press(self, key: str) -> None:
        await self._page._interact({"type": "press", "key": key})


class _GeminiLocator:
    def __init__(self, page: _GeminiPage, chain: list[dict[str, Any]]) -> None:
        self._page = page
        self._chain = chain

    def locator(self, selector: str, has_text: str | None = None) -> _GeminiLocator:
        step: dict[str, Any] = {"selector": selector}
        if has_text is not None:
            step["has_text"] = has_text
        return _GeminiLocator(self._page, [*self._chain, step])

    def nth(self, index: int) -> _GeminiLocator:
        chain = [dict(s) for s in self._chain]
        chain[-1]["nth"] = index
        return _GeminiLocator(self._page, chain)

    @property
    def first(self) -> _GeminiLocator:
        return self.nth(0)

    @property
    def last(self) -> _GeminiLocator:
        return self.nth(-1)

    async def count(self) -> int:
        res = await self._page._interact({"type": "count", "locator_chain": self._chain})
        steps = res.get("results") or []
        return int(steps[0].get("count", 0)) if steps else 0

    async def wait_for(self, state: str = "visible", timeout: int = 30000) -> None:
        await self._page._interact(
            {
                "type": "wait_for_selector",
                "locator_chain": self._chain,
                "state": state,
                "timeout_ms": timeout,
            },
            timeout_ms=timeout,
        )

    async def click(self, timeout: int = 30000) -> None:
        if self._page._active_download_info is not None:
            dl_timeout = max(timeout, self._page._active_download_timeout)
            res = await self._page._interact(
                {
                    "type": "download_click",
                    "locator_chain": self._chain,
                    "timeout_ms": dl_timeout,
                },
                timeout_ms=dl_timeout,
                http_timeout=dl_timeout / 1000.0 + 20.0,
            )
            steps = res.get("results") or []
            step_res = steps[0] if steps else {}
            saved_path = str(step_res.get("saved_path") or "")
            if not saved_path:
                raise RuntimeError("共享隧道 download_click 未返回 saved_path")
            self._page._active_download_info.set_result(
                _GeminiDownload(saved_path, str(step_res.get("suggested_filename") or ""))
            )
            return

        await self._page._interact(
            {"type": "click", "locator_chain": self._chain, "timeout_ms": timeout},
            timeout_ms=timeout,
        )

    async def fill(self, value: str, timeout: int = 30000) -> None:
        await self._page._interact(
            {"type": "fill", "locator_chain": self._chain, "text": value, "timeout_ms": timeout},
            timeout_ms=timeout,
        )

    async def set_input_files(self, files: str | list[str], timeout: int = 30000) -> None:
        raw_list = [files] if isinstance(files, str) else list(files)
        file_list = [str(Path(f).resolve()) for f in raw_list]
        await self._page._interact(
            {
                "type": "upload_files",
                "locator_chain": self._chain,
                "files": file_list,
                "timeout_ms": timeout,
            },
            timeout_ms=timeout,
        )


class _GeminiPage:
    def __init__(
        self,
        client: TunnelClient,
        namespace: str,
        session_key: str,
        url: str = "",
        *,
        seed_url: str = "https://gemini.google.com/app",
    ) -> None:
        self._client = client
        self._ns = namespace
        self._session_key = session_key
        self._seed_url = seed_url
        self.url = url or seed_url
        self.keyboard = _GeminiKeyboard(self)
        self._active_download_info: _GeminiDownloadInfo | None = None
        self._active_download_timeout: int = 60000

    async def _interact(
        self,
        action: dict[str, Any],
        *,
        timeout_ms: int = 30000,
        http_timeout: float | None = None,
    ) -> dict[str, Any]:
        safe_timeout = max(1000, min(180000, int(timeout_ms)))
        res = await self._client.interact(
            namespace=self._ns,
            session_key=self._session_key,
            actions=[action],
            url=self._seed_url,
            timeout_ms=safe_timeout,
            http_timeout=http_timeout,
        )
        if res.get("url"):
            self.url = str(res["url"])
        return res

    async def goto(
        self, url: str, wait_until: str = "domcontentloaded", timeout: int = 30000
    ) -> None:
        res = await self._interact(
            {"type": "goto", "url": url, "wait_until": wait_until, "timeout_ms": timeout},
            timeout_ms=timeout,
        )
        steps = res.get("results") or []
        if steps and steps[0].get("url"):
            self.url = str(steps[0]["url"])

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        res = await self._client.eval(
            namespace=self._ns,
            session_key=self._session_key,
            expression=expression,
            arg=arg,
            url=self._seed_url,
            isolated_context=True,
        )
        if res.get("url"):
            self.url = str(res["url"])
        return res.get("result")

    async def wait_for_selector(
        self, selector: str, state: str = "visible", timeout: int = 30000
    ) -> None:
        await self._interact(
            {
                "type": "wait_for_selector",
                "selector": selector,
                "state": state,
                "timeout_ms": timeout,
            },
            timeout_ms=timeout,
        )

    async def wait_for_function(
        self, expression: str, arg: Any = None, timeout: int = 30000
    ) -> Any:
        res = await self._interact(
            {
                "type": "wait_for_function",
                "expression": expression,
                "arg": arg,
                "timeout_ms": timeout,
            },
            timeout_ms=timeout,
            http_timeout=timeout / 1000.0 + 15.0,
        )
        steps = res.get("results") or []
        return steps[0].get("value") if steps else True

    def locator(self, selector: str, has_text: str | None = None) -> _GeminiLocator:
        step: dict[str, Any] = {"selector": selector}
        if has_text is not None:
            step["has_text"] = has_text
        return _GeminiLocator(self, [step])

    @asynccontextmanager
    async def expect_download(
        self, timeout: float | int = 60000
    ) -> AsyncIterator[_GeminiDownloadInfo]:
        info = _GeminiDownloadInfo()
        self._active_download_info = info
        self._active_download_timeout = int(timeout)
        try:
            yield info
        finally:
            self._active_download_info = None
