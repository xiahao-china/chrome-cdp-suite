# TunnelClient 异常类型、请求头组装、启动参数与请求体构造辅助模块。

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx


# 隧道客户端调用异常（携带 HTTP 状态码与结构化错误详情）
class TunnelClientError(RuntimeError):
    # 初始化隧道客户端异常并记录 HTTP 状态码与错误详情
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


# 组装带可选 Bearer Token 的 JSON 请求头
def build_headers(token: str | None) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


# 从非 2xx 响应中解析错误详情
def parse_error_detail(resp: httpx.Response) -> Any:
    try:
        err_payload = resp.json()
        return err_payload.get("detail", err_payload)
    except Exception:
        return resp.text[:400]


# 推导默认自动拉起底座的命令（优先显式配置，其次同级目录下的 chrome-cdp-tunnel.exe）
def resolve_start_command(
    tunnel_command: Sequence[str] | None,
    tunnel_cwd: Path | None,
) -> list[str]:
    if tunnel_command:
        return list(tunnel_command)
    if tunnel_cwd is not None:
        exe = tunnel_cwd / "chrome-cdp-tunnel.exe"
        if exe.is_file():
            return [str(exe), "--no-pause"]
    return [sys.executable, "-m", "app.launcher", "--no-pause"]


# 构造静默后台启动底座的 Popen 参数
def build_popen_kwargs(tunnel_cwd: Path | None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if tunnel_cwd is not None:
        kwargs["cwd"] = str(tunnel_cwd)
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    return kwargs


# 过滤值为 None 的可选字段并合并到基础字典
def compact_payload(base: dict[str, Any], **optional: Any) -> dict[str, Any]:
    payload = dict(base)
    for key, val in optional.items():
        if val is not None:
            payload[key] = val
    return payload


# 隧道原语与调试接口 Mixin（供 TunnelClient 继承）
class TunnelClientOpsMixin:
    timeout: float

    # 供子类实现的底层 HTTP 请求抽象方法
    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    # 通过 19000 底座在目标页面执行同域 xhr 或临时 page 抓取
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
        payload = compact_payload(
            {
                "namespace": namespace,
                "url": url,
                "mode": mode,
                "method": method,
                "headers": headers or {},
                "timeout_ms": timeout_ms,
                "omit_credentials": omit_credentials,
                "is_sensitive": is_sensitive,
                "skip_pace": skip_pace,
            },
            body=body,
            session_key=session_key,
            seed_url=seed_url,
        )
        return await self._request(
            "POST",
            "/api/v1/page/fetch",
            json_body=payload,
            timeout=max(self.timeout, timeout_ms / 1000.0 + 15.0),
        )

    # 通过 19000 底座读取指定 URL 作用域的浏览器 Cookie
    async def cookies(
        self,
        *,
        namespace: str = "default",
        urls: list[str] | None = None,
        names: list[str] | None = None,
        include_values: bool = False,
    ) -> dict[str, Any]:
        payload = compact_payload(
            {"namespace": namespace, "include_values": include_values},
            urls=urls,
            names=names,
        )
        return await self._request("POST", "/api/v1/page/cookies", json_body=payload)

    # 通过 19000 底座在目标页面按序执行批量 DOM 交互动作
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
        request_weight: int = 1,
    ) -> dict[str, Any]:
        payload = compact_payload(
            {
                "namespace": namespace,
                "session_key": session_key,
                "actions": actions,
                "timeout_ms": timeout_ms,
                "bring_to_front": bring_to_front,
                "is_sensitive": is_sensitive,
                "skip_pace": skip_pace,
                "request_weight": max(1, int(request_weight)),
            },
            url=url,
            capture_url_patterns=list(capture_url_patterns) if capture_url_patterns else None,
        )
        return await self._request(
            "POST",
            "/api/v1/page/interact",
            json_body=payload,
            timeout=http_timeout or max(self.timeout, timeout_ms / 1000.0 + 20.0),
        )

    # 获取 19000 底座的完整统一调试诊断快照
    async def debug_overview(self, *, error_limit: int = 30) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/debug", params={"error_limit": error_limit})

    # 列出 19000 底座当前托管的自建标签页清单
    async def list_tabs(self, *, namespace: str | None = None) -> dict[str, Any]:
        params = {"namespace": namespace} if namespace else None
        return await self._request("GET", "/api/v1/debug/tabs", params=params)

    # 手动复位指定命名空间的防踢循环熔断器
    async def reset_breaker(self, *, namespace: str = "boss") -> dict[str, Any]:
        return await self._request(
            "POST", "/api/v1/debug/reset-breaker", json_body={"namespace": namespace}
        )

    # 通过 19000 底座对指定源站发起只读连通性探活
    async def probe_origin(self, *, url: str, namespace: str = "debug") -> dict[str, Any]:
        return await self._request(
            "POST", "/api/v1/debug/probe", json_body={"url": url, "namespace": namespace}
        )
