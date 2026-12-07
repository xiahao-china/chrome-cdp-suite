# Gemini Web 命名空间共享隧道浏览器池管理器（页面代理委托 gemini_proxy 并兼容重导出）。

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from app.client.adapters.gemini_proxy import (
    _GeminiDownload,
    _GeminiDownloadInfo,
    _GeminiKeyboard,
    _GeminiLocator,
    _GeminiPage,
)
from app.client.tunnel_client import TunnelClient

logger = logging.getLogger(__name__)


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
                namespace=self.NAMESPACE, session_key=thread_id, close=False
            )
        except Exception as exc:
            logger.debug("释放 gemini 隧道页失败（可忽略）: %s", exc)

    async def close_thread_page(self, thread_id: str) -> None:
        self._active_tabs.pop(thread_id, None)
        try:
            await self.client.release_tab(
                namespace=self.NAMESPACE, session_key=thread_id, close=True
            )
        except Exception as exc:
            logger.debug("关闭 gemini 隧道页失败（可忽略）: %s", exc)

    async def release_all(self) -> None:
        self._active_tabs.clear()
        try:
            await self.client.refresh_tab(namespace=self.NAMESPACE)
        except Exception as exc:
            logger.debug("清空 gemini 命名空间标签页失败（可忽略）: %s", exc)


__all__ = [
    "GeminiTunnelBrowserManager",
    "_GeminiDownload",
    "_GeminiDownloadInfo",
    "_GeminiKeyboard",
    "_GeminiLocator",
    "_GeminiPage",
]
