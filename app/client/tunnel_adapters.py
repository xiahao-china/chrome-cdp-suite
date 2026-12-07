# 基于内置 TunnelClient 的业务适配器集合：
# - BossTunnelBrowserManager   : 复用 19000 boss 命名空间，兼容 BossDriver / BossService
# - GeminiTunnelBrowserManager : 复用 19000 gemini 命名空间，完整代理 GeminiDriver 页交互与下载

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.client.tunnel_client import TunnelClient, TunnelClientError
from app.engine.namespaces import WorkerKickLoopError

logger = logging.getLogger(__name__)


# 将隧道侧 503 防踢循环熔断透传为 WorkerKickLoopError
def _raise_if_kick_breaker(exc: TunnelClientError) -> None:
    detail = exc.detail
    if isinstance(detail, dict) and detail.get("error_code") == "WORKER_KICK_LOOP":
        raise WorkerKickLoopError(
            str(detail.get("message") or "BOSS Worker 触发防踢熔断"),
            namespace="boss",
            kick_count=int(detail.get("kick_count") or 0),
            last_url=detail.get("last_url"),
        ) from exc
    if exc.status_code == 503 or "kick" in str(detail).lower() or "breaker" in str(detail).lower():
        raise WorkerKickLoopError(str(detail), namespace="boss", kick_count=1) from exc


class _BossWorkerPage:
    def __init__(
        self,
        manager: BossTunnelBrowserManager,
        url: str,
        *,
        eval_timeout_ms: int,
    ) -> None:
        self._manager = manager
        self.url = url
        self._eval_timeout_ms = eval_timeout_ms

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        try:
            res = await self._manager.client.eval(
                namespace=self._manager.NAMESPACE,
                session_key=self._manager.SESSION_KEY,
                expression=script,
                arg=arg,
                url=self._manager.boss_home_url,
                timeout_ms=self._eval_timeout_ms,
                skip_pace=True,
                isolated_context=True,
            )
            page_url = res.get("url")
            if page_url:
                self.url = str(page_url)
                self._manager._worker_url = str(page_url)
            self._manager._breaker_tripped = False
            return res.get("result")
        except TunnelClientError as exc:
            _raise_if_kick_breaker(exc)
            raise

    async def interact(
        self,
        actions: list[dict[str, Any]],
        *,
        capture_url_patterns: list[str] | None = None,
        timeout_ms: int | None = None,
        bring_to_front: bool = True,
        skip_pace: bool = True,
    ) -> dict[str, Any]:
        try:
            res = await self._manager.client.interact(
                namespace=self._manager.NAMESPACE,
                session_key=self._manager.SESSION_KEY,
                url=self._manager.boss_home_url,
                actions=actions,
                timeout_ms=timeout_ms or max(self._eval_timeout_ms, 30000),
                capture_url_patterns=capture_url_patterns,
                bring_to_front=bring_to_front,
                skip_pace=skip_pace,
            )
            page_url = res.get("url")
            if page_url:
                self.url = str(page_url)
                self._manager._worker_url = str(page_url)
            self._manager._breaker_tripped = False
            return res
        except TunnelClientError as exc:
            _raise_if_kick_breaker(exc)
            raise


# 面向 BOSS 直聘业务模块的共享隧道浏览器管理器
class BossTunnelBrowserManager:
    NAMESPACE = "boss"
    SESSION_KEY = "boss:main"

    def __init__(
        self,
        client: TunnelClient,
        *,
        boss_home_url: str = "https://www.zhipin.com/",
        request_timeout_ms: int = 20000,
    ) -> None:
        self.client = client
        self.boss_home_url = boss_home_url
        self.request_timeout_ms = request_timeout_ms
        self._connected = False
        self._worker_url: str | None = None
        self._worker_requests = 0
        self._breaker_tripped = False
        self._last_request_ts: float | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        health = await self.client.health()
        if not health.get("cdp_connected"):
            raise RuntimeError("共享 CDP 隧道尚未连上 Chrome CDP")
        self._connected = True

    async def close(self) -> None:
        try:
            if self._connected:
                await self.client.refresh_tab(namespace=self.NAMESPACE)
        except Exception as exc:
            logger.debug("清理 boss 命名空间页签失败（可忽略）: %s", exc)
        finally:
            self._connected = False
            self._worker_url = None

    async def ensure_worker_page(self) -> _BossWorkerPage:
        if not self._connected:
            await self.connect()
        try:
            info = await self.client.ensure_tab(
                namespace=self.NAMESPACE,
                session_key=self.SESSION_KEY,
                url=self.boss_home_url,
            )
            self._worker_url = str(info.get("url") or self.boss_home_url)
            self._breaker_tripped = False
            return _BossWorkerPage(
                self,
                self._worker_url,
                eval_timeout_ms=self.request_timeout_ms,
            )
        except TunnelClientError as exc:
            self._breaker_tripped = exc.status_code == 503
            _raise_if_kick_breaker(exc)
            raise

    async def get_zhipin_cookies(self) -> list[dict[str, Any]]:
        if not self._connected:
            return []
        try:
            res = await self.client.cookies(
                namespace=self.NAMESPACE,
                urls=["https://www.zhipin.com"],
                include_values=True,
            )
            raw = res.get("cookies") or []
            return [c for c in raw if isinstance(c, dict)]
        except Exception as exc:
            logger.debug("通过隧道读取 zhipin Cookie 失败: %s", exc)
            return []

    def record_worker_request(self) -> None:
        self._worker_requests += 1
        self._last_request_ts = time.time()

    def is_worker_ready(self) -> bool:
        return self._connected and not self._breaker_tripped and bool(self._worker_url)

    def worker_url(self) -> str | None:
        return self._worker_url.split("?", 1)[0] if self._worker_url else None

    async def reset_kick_breaker(self) -> dict[str, Any]:
        self._breaker_tripped = False
        return await self.client.reset_breaker(namespace=self.NAMESPACE)

    def worker_stats(self) -> dict[str, Any]:
        return {
            "transport": "tunnel",
            "tunnel_url": self.client.base_url,
            "connected": self._connected,
            "worker_ready": self.is_worker_ready(),
            "worker_url": self.worker_url(),
            "worker_requests": self._worker_requests,
            "worker_age_seconds": 0.0,
            "worker_refresh_count": 0,
            "unexpected_kick_count": 0,
            "recent_kick_count": 0,
            "kick_breaker_tripped": self._breaker_tripped,
            "last_kick_reason": None,
            "last_kick_url": None,
        }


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
            {
                "type": "click",
                "locator_chain": self._chain,
                "timeout_ms": timeout,
            },
            timeout_ms=timeout,
        )

    async def fill(self, value: str, timeout: int = 30000) -> None:
        await self._page._interact(
            {
                "type": "fill",
                "locator_chain": self._chain,
                "text": value,
                "timeout_ms": timeout,
            },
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


# 面向 Gemini Web 业务模块的共享隧道浏览器池管理器
class GeminiTunnelBrowserManager:
    NAMESPACE = "gemini"

    def __init__(
        self,
        client: TunnelClient,
        *,
        gemini_url: str = "https://gemini.google.com/app",
    ) -> None:
        self.client = client
        self.gemini_url = gemini_url
        self._connected = False
        self._active_tabs: dict[str, _GeminiPage] = {}

    @property
    def connected(self) -> bool:
        return self._connected

    def list_gemini_pages(self) -> list[_GeminiPage]:
        return list(self._active_tabs.values())

    def pool_stats(self) -> dict[str, Any]:
        return {
            "transport": "tunnel",
            "tunnel_url": self.client.base_url,
            "active_pages": len(self._active_tabs),
            "idle_pool": 0,
            "owned_pages": len(self._active_tabs),
            "max_pool_size": 0,
            "max_active_pages": 0,
        }

    async def connect(self) -> None:
        health = await self.client.health()
        if not health.get("cdp_connected"):
            raise RuntimeError("共享 CDP 隧道尚未连上 Chrome CDP")
        self._connected = True

    async def close(self) -> None:
        try:
            if self._connected:
                await self.release_all()
        finally:
            self._connected = False

    @asynccontextmanager
    async def acquire_page(self, thread_id: str | None) -> AsyncIterator[_GeminiPage]:
        if not self._connected:
            await self.connect()
        ephemeral = thread_id is None
        session_key = f"ephemeral:{uuid4().hex[:8]}" if ephemeral else str(thread_id)
        info = await self.client.ensure_tab(
            namespace=self.NAMESPACE,
            session_key=session_key,
            url=self.gemini_url,
        )
        page = _GeminiPage(
            self.client,
            self.NAMESPACE,
            session_key,
            str(info.get("url") or self.gemini_url),
            seed_url=self.gemini_url,
        )
        if not ephemeral:
            self._active_tabs[session_key] = page
        try:
            yield page
        finally:
            if ephemeral:
                try:
                    await self.client.release_tab(
                        namespace=self.NAMESPACE,
                        session_key=session_key,
                        close=False,
                    )
                except Exception as exc:
                    logger.debug("回收临时 gemini 隧道页失败（可忽略）: %s", exc)

    async def release_page(self, thread_id: str) -> None:
        self._active_tabs.pop(thread_id, None)
        try:
            await self.client.release_tab(
                namespace=self.NAMESPACE,
                session_key=thread_id,
                close=False,
            )
        except Exception as exc:
            logger.debug("释放 gemini 隧道页失败（可忽略）: %s", exc)

    async def close_thread_page(self, thread_id: str) -> None:
        self._active_tabs.pop(thread_id, None)
        try:
            await self.client.release_tab(
                namespace=self.NAMESPACE,
                session_key=thread_id,
                close=True,
            )
        except Exception as exc:
            logger.debug("关闭 gemini 隧道页失败（可忽略）: %s", exc)

    async def release_all(self) -> None:
        self._active_tabs.clear()
        try:
            await self.client.refresh_tab(namespace=self.NAMESPACE)
        except Exception as exc:
            logger.debug("清空 gemini 命名空间标签页失败（可忽略）: %s", exc)
