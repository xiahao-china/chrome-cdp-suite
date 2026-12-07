# 轻量化异步 Python 隧道客户端 SDK（供 gemini-web-bridge / boss-zhipin-bridge 等热插拔客户端复用）。
# 核心能力：
# 1. health() / is_alive()：零鉴权快速探活 http://127.0.0.1:19000/api/v1/health
# 2. ensure_running()：优先复用已在线的共享 CDP 隧道底座；若未启动且允许 auto_start，
#    自动拉起 chrome-cdp-tunnel（可执行文件或 Python 模块）并轮询等待就绪，实现零二次 Chrome 弹窗
# 3. 完整封装 /api/v1/tabs/*、/api/v1/page/* 与 /api/v1/debug* 原语，支持 httpx AsyncClient 复用

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx


# 隧道客户端调用异常（携带 HTTP 状态码与结构化错误详情）
class TunnelClientError(RuntimeError):
    # 保存状态码与服务端返回的 detail 信息
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        detail: Any = None,
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(message)


# 轻量化异步隧道客户端
class TunnelClient:
    # 初始化隧道地址、可选 Bearer Token、超时与可选自动拉起底座参数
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
            base_url=self.base_url,
            timeout=self.timeout,
            trust_env=False,
        )

    # 支持 async with 自动释放内部 httpx 连接池
    async def __aenter__(self) -> TunnelClient:
        return self

    # 退出异步上下文时关闭内部创建的 httpx 客户端
    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        await self.aclose()

    # 关闭内部 httpx.AsyncClient（外部传入的客户端由调用方自行管理）
    async def aclose(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    # 组装鉴权请求头
    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    # 统一发送 HTTP 请求并解析 JSON 响应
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
            try:
                err_payload = resp.json()
                detail = err_payload.get("detail", err_payload)
            except Exception:
                detail = resp.text[:400]
            raise TunnelClientError(
                f"CDP 隧道请求失败 HTTP {resp.status_code}: {detail}",
                status_code=resp.status_code,
                detail=detail,
            )
        return resp.json()

    # 快速探活 GET /api/v1/health
    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/health", timeout=5.0)

    # 返回隧道底座当前是否在线且 CDP 已连接
    async def is_alive(self) -> bool:
        try:
            data = await self.health()
            return bool(data.get("cdp_connected"))
        except TunnelClientError:
            return False

    # 推导默认自动拉起底座的命令（优先显式配置，其次同级目录下的 chrome-cdp-tunnel.exe）
    def _resolve_start_command(self) -> list[str]:
        if self.tunnel_command:
            return list(self.tunnel_command)
        if self.tunnel_cwd is not None:
            exe = self.tunnel_cwd / "chrome-cdp-tunnel.exe"
            if exe.is_file():
                return [str(exe), "--no-pause"]
        return [sys.executable, "-m", "app.launcher", "--no-pause"]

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
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if self.tunnel_cwd is not None:
            popen_kwargs["cwd"] = str(self.tunnel_cwd)
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            popen_kwargs["start_new_session"] = True

        subprocess.Popen(cmd, **popen_kwargs)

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
        payload: dict[str, Any] = {
            "namespace": namespace,
            "session_key": session_key,
            "wait_until": wait_until,
            "force_refresh": force_refresh,
        }
        if url is not None:
            payload["url"] = url
        if wait_selector is not None:
            payload["wait_selector"] = wait_selector
        if timeout_ms is not None:
            payload["timeout_ms"] = timeout_ms
        return await self._request("POST", "/api/v1/tabs/ensure", json_body=payload)

    # 释放指定命名空间与会话的标签页
    async def release_tab(
        self,
        *,
        namespace: str,
        session_key: str = "default",
        close: bool = False,
    ) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/tabs/release",
            json_body={"namespace": namespace, "session_key": session_key, "close": close},
        )

    # 刷新指定标签页或清空整个命名空间
    async def refresh_tab(
        self,
        *,
        namespace: str,
        session_key: str | None = None,
        url: str | None = None,
        reset_breaker: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "namespace": namespace,
            "reset_breaker": reset_breaker,
        }
        if session_key is not None:
            payload["session_key"] = session_key
        if url is not None:
            payload["url"] = url
        return await self._request("POST", "/api/v1/tabs/refresh", json_body=payload)

    # ── 页面执行原语 ──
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
        payload: dict[str, Any] = {
            "namespace": namespace,
            "session_key": session_key,
            "expression": expression,
            "timeout_ms": timeout_ms,
            "is_sensitive": is_sensitive,
            "skip_pace": skip_pace,
            "isolated_context": isolated_context,
        }
        if arg is not None:
            payload["arg"] = arg
        if url is not None:
            payload["url"] = url
        return await self._request(
            "POST",
            "/api/v1/page/eval",
            json_body=payload,
            timeout=http_timeout or max(self.timeout, timeout_ms / 1000.0 + 15.0),
        )

    # 在指定命名空间执行同域 xhr fetch 或临时 page 导航
    async def fetch(
        self,
        *,
        namespace: str,
        url: str,
        mode: str = "xhr",
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: str | None = None,
        session_key: str | None = None,
        seed_url: str | None = None,
        timeout_ms: int = 20000,
        omit_credentials: bool = False,
        is_sensitive: bool = False,
        skip_pace: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "namespace": namespace,
            "url": url,
            "mode": mode,
            "method": method,
            "headers": headers or {},
            "timeout_ms": timeout_ms,
            "omit_credentials": omit_credentials,
            "is_sensitive": is_sensitive,
            "skip_pace": skip_pace,
        }
        if body is not None:
            payload["body"] = body
        if session_key is not None:
            payload["session_key"] = session_key
        if seed_url is not None:
            payload["seed_url"] = seed_url
        return await self._request(
            "POST",
            "/api/v1/page/fetch",
            json_body=payload,
            timeout=max(self.timeout, timeout_ms / 1000.0 + 15.0),
        )

    # 读取指定域名 Cookie（默认脱敏）
    async def cookies(
        self,
        *,
        namespace: str = "default",
        urls: list[str] | None = None,
        names: list[str] | None = None,
        include_values: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "namespace": namespace,
            "include_values": include_values,
        }
        if urls is not None:
            payload["urls"] = urls
        if names is not None:
            payload["names"] = names
        return await self._request("POST", "/api/v1/page/cookies", json_body=payload)

    # 执行批量高层页面交互（供 Gemini / BOSS / 淘宝执行真实 UI 操作与响应捕获）
    async def interact(
        self,
        *,
        namespace: str = "gemini",
        actions: list[dict[str, Any]],
        session_key: str = "default",
        url: str | None = None,
        timeout_ms: int = 30000,
        http_timeout: float | None = None,
        capture_url_patterns: list[str] | None = None,
        bring_to_front: bool = False,
        is_sensitive: bool = False,
        skip_pace: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "namespace": namespace,
            "session_key": session_key,
            "actions": actions,
            "timeout_ms": timeout_ms,
            "bring_to_front": bring_to_front,
            "is_sensitive": is_sensitive,
            "skip_pace": skip_pace,
        }
        if url is not None:
            payload["url"] = url
        if capture_url_patterns:
            payload["capture_url_patterns"] = list(capture_url_patterns)
        return await self._request(
            "POST",
            "/api/v1/page/interact",
            json_body=payload,
            timeout=http_timeout or max(self.timeout, timeout_ms / 1000.0 + 20.0),
        )

    # ── 统一调试接口 ──
    async def debug_overview(self, *, error_limit: int = 30) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/debug", params={"error_limit": error_limit})

    # 列出全部或指定命名空间的自建标签页
    async def list_tabs(self, *, namespace: str | None = None) -> dict[str, Any]:
        params = {"namespace": namespace} if namespace else None
        return await self._request("GET", "/api/v1/debug/tabs", params=params)

    # 复位指定命名空间防踢循环熔断器
    async def reset_breaker(self, *, namespace: str = "boss") -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/debug/reset-breaker",
            json_body={"namespace": namespace},
        )

    # 探测指定 origin 连通性
    async def probe_origin(self, *, url: str, namespace: str = "debug") -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/v1/debug/probe",
            json_body={"url": url, "namespace": namespace},
        )
