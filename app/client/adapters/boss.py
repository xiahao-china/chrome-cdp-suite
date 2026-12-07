# BOSS 直聘命名空间共享隧道浏览器适配器。

from __future__ import annotations

import logging
import time
from typing import Any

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
