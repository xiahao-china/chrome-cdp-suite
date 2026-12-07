# 轻量化异步 Python 隧道客户端 SDK（复用共享 CDP 底座、自动拉起与全原语封装）。

from __future__ import annotations

import asyncio
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from app.client.tunnel_models import (
    TunnelClientError,
    TunnelClientOpsMixin,
    build_headers,
    build_popen_kwargs,
    compact_payload,
    parse_error_detail,
    resolve_start_command,
)


# 轻量化异步隧道客户端
class TunnelClient(TunnelClientOpsMixin):
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:19000",
        *,
        token: str | None = None,
        timeout: float = 30.0,
        auto_start: bool = False,
        tunnel_command: Sequence[str] | None = None,
        tunnel_cwd: str | Path | None = None,
        startup_timeout_s: float = 45.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.auto_start = auto_start
        self.tunnel_command = list(tunnel_command) if tunnel_command else None
        self.tunnel_cwd = Path(tunnel_cwd) if tunnel_cwd else None
        self.startup_timeout_s = max(2.0, startup_timeout_s)

        self._external_client = http_client is not None
        self._client = http_client or httpx.AsyncClient(
            base_url=self.base_url, timeout=self.timeout, trust_env=False
        )

    async def __aenter__(self) -> TunnelClient:
        return self

    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        return build_headers(self.token)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        try:
            resp = await self._client.request(
                method,
                path,
                json=json_body,
                params=params,
                headers=self._headers(),
                timeout=timeout or self.timeout,
            )
        except httpx.HTTPError as exc:
            raise TunnelClientError(
                f"无法连接 CDP 隧道底座 ({self.base_url}{path}): {exc}"
            ) from exc

        if resp.status_code >= 400:
            detail = parse_error_detail(resp)
            raise TunnelClientError(
                f"CDP 隧道请求失败 HTTP {resp.status_code}: {detail}",
                status_code=resp.status_code,
                detail=detail,
            )
        return resp.json()

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/health", timeout=5.0)

    async def is_alive(self) -> bool:
        try:
            return bool((await self.health()).get("cdp_connected"))
        except TunnelClientError:
            return False

    def _resolve_start_command(self) -> list[str]:
        return resolve_start_command(self.tunnel_command, self.tunnel_cwd)

    # 确保共享 CDP 隧道底座在线：已在线直接复用；未启动且 auto_start=True 时自动拉起并等待就绪
    async def ensure_running(self) -> dict[str, Any]:
        try:
            data = await self.health()
            if data.get("cdp_connected"):
                return data
        except TunnelClientError:
            pass

        if not self.auto_start:
            raise TunnelClientError(
                f"CDP 隧道底座未运行 ({self.base_url})，请先启动 chrome-cdp-tunnel "
                "或初始化 TunnelClient(auto_start=True)。"
            )

        cmd = self._resolve_start_command()
        subprocess.Popen(cmd, **build_popen_kwargs(self.tunnel_cwd))

        deadline = time.monotonic() + self.startup_timeout_s
        while time.monotonic() < deadline:
            try:
                data = await self.health()
                if data.get("cdp_connected"):
                    return data
            except TunnelClientError:
                pass
            await asyncio.sleep(0.3)

        raise TunnelClientError(
            f"自动拉起 CDP 隧道底座超时（{int(self.startup_timeout_s)}s）：{self.base_url}"
        )

    # ── 标签页管理原语 ──
    async def ensure_tab(
        self,
        *,
        namespace: str,
        session_key: str = "default",
        url: str | None = None,
        wait_until: str = "domcontentloaded",
        wait_selector: str | None = None,
        timeout_ms: int | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        payload = compact_payload(
            {
                "namespace": namespace,
                "session_key": session_key,
                "wait_until": wait_until,
                "force_refresh": force_refresh,
            },
            url=url,
            wait_selector=wait_selector,
            timeout_ms=timeout_ms,
        )
        return await self._request("POST", "/api/v1/tabs/ensure", json_body=payload)

    async def release_tab(
        self, *, namespace: str, session_key: str = "default", close: bool = False
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/tabs/release",
            json_body={"namespace": namespace, "session_key": session_key, "close": close},
        )

    async def refresh_tab(
        self,
        *,
        namespace: str,
        session_key: str | None = None,
        url: str | None = None,
        reset_breaker: bool = False,
    ) -> dict[str, Any]:
        payload = compact_payload(
            {"namespace": namespace, "reset_breaker": reset_breaker},
            session_key=session_key,
            url=url,
        )
        return await self._request("POST", "/api/v1/tabs/refresh", json_body=payload)

    async def eval(
        self,
        *,
        namespace: str,
        expression: str,
        arg: Any = None,
        session_key: str = "default",
        url: str | None = None,
        timeout_ms: int = 20000,
        is_sensitive: bool = False,
        skip_pace: bool = False,
        isolated_context: bool = True,
        http_timeout: float | None = None,
    ) -> dict[str, Any]:
        payload = compact_payload(
            {
                "namespace": namespace,
                "session_key": session_key,
                "expression": expression,
                "timeout_ms": timeout_ms,
                "is_sensitive": is_sensitive,
                "skip_pace": skip_pace,
                "isolated_context": isolated_context,
            },
            arg=arg,
            url=url,
        )
        return await self._request(
            "POST",
            "/api/v1/page/eval",
            json_body=payload,
            timeout=http_timeout or max(self.timeout, timeout_ms / 1000.0 + 15.0),
        )


__all__ = ["TunnelClient", "TunnelClientError"]
