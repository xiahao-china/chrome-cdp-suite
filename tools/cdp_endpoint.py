# -*- coding: utf-8 -*-
"""CDP 双模式自适应解析模块（active_port / endpoint）。

支持两种 Chrome 远程调试接入方式：
1. active_port 模式（Chrome 144+ 默认日常浏览器推荐）：
   用户在 Chrome 打开 chrome://inspect/#remote-debugging 并开启远程调试，
   读取 %LOCALAPPDATA%\\Google\\Chrome\\User Data\\DevToolsActivePort 拼出 ws://127.0.0.1:<port><path>。
2. endpoint 模式（显式 --remote-debugging-port 启动的 Chrome）：
   直接连接 TAOBAO_CDP_ENDPOINT（默认 http://127.0.0.1:9222，亦支持 ws://...）。

环境变量：
- TAOBAO_CDP_MODE: auto（默认，自动探测） | active_port | endpoint
- TAOBAO_CDP_ENDPOINT: 默认 http://127.0.0.1:9222
- TAOBAO_CHROME_USER_DATA_DIR: 可选，覆盖默认 Chrome User Data 目录
"""

from __future__ import annotations

import os
import socket
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_CDP_ENDPOINT = "http://127.0.0.1:9222"


def default_chrome_user_data_dir() -> Path:
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / "Google" / "Chrome" / "User Data"
    return Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data"


def connect_host(host: str) -> str:
    if host in ("0.0.0.0", ""):
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


def is_tcp_listening(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((connect_host(host), port), timeout=timeout):
            return True
    except OSError:
        return False


def is_endpoint_ready(endpoint: str, timeout: float = 1.5) -> bool:
    parsed = urlparse(endpoint)
    if parsed.scheme in ("ws", "wss"):
        return bool(parsed.hostname and parsed.port and is_tcp_listening(parsed.hostname, parsed.port, timeout))
    url = f"{endpoint.rstrip('/')}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def parse_devtools_active_port(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(
            f"未找到 DevToolsActivePort: {path}；"
            "请先在 Chrome 打开 chrome://inspect/#remote-debugging 并开启远程调试"
        )
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError(f"DevToolsActivePort 格式无效（需至少两行端口与路径）: {path}")
    try:
        port = int(lines[0])
    except ValueError as exc:
        raise ValueError(f"DevToolsActivePort 端口号无效: {lines[0]!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"DevToolsActivePort 端口号超出范围 (1-65535): {port}")
    ws_path = lines[1]
    if not ws_path.startswith("/"):
        ws_path = f"/{ws_path}"
    return f"ws://127.0.0.1:{port}{ws_path}"


def active_port_available(user_data_dir: str | None = None) -> str | None:
    data_dir = Path(user_data_dir) if user_data_dir else default_chrome_user_data_dir()
    port_file = data_dir / "DevToolsActivePort"
    if not port_file.is_file():
        return None
    try:
        ws_url = parse_devtools_active_port(port_file)
    except Exception:
        return None
    parsed = urlparse(ws_url)
    if parsed.hostname and parsed.port and is_tcp_listening(parsed.hostname, parsed.port):
        return ws_url
    return None


def resolve_cdp_target(
    mode: str | None = None,
    endpoint: str | None = None,
    user_data_dir: str | None = None,
) -> tuple[str, str]:
    """解析并返回 (resolved_mode, target_url)。

    resolved_mode 为 'active_port' 或 'endpoint'；target_url 可直接传给 connect_over_cdp。
    """
    raw_mode = (mode if mode is not None else os.environ.get("TAOBAO_CDP_MODE", "auto")).strip().lower() or "auto"
    env_endpoint = os.environ.get("TAOBAO_CDP_ENDPOINT", "").strip()
    target_endpoint = (endpoint or env_endpoint or DEFAULT_CDP_ENDPOINT).strip()
    data_dir = user_data_dir or os.environ.get("TAOBAO_CHROME_USER_DATA_DIR") or None

    if raw_mode == "active_port":
        ws_url = active_port_available(data_dir)
        if not ws_url:
            port_file = (Path(data_dir) if data_dir else default_chrome_user_data_dir()) / "DevToolsActivePort"
            raise RuntimeError(
                f"已配置 TAOBAO_CDP_MODE=active_port，但未检测到可用的 Chrome 远程调试监听（{port_file}）。"
                "请在 Chrome 打开 chrome://inspect/#remote-debugging 并开启远程调试。"
            )
        return "active_port", ws_url

    if raw_mode == "endpoint":
        return "endpoint", target_endpoint

    if raw_mode != "auto":
        raise ValueError(f"未知 TAOBAO_CDP_MODE: {raw_mode!r}（可选：auto / active_port / endpoint）")

    # auto 模式：若用户显式设置了 TAOBAO_CDP_ENDPOINT 且可用，优先使用 endpoint；
    # 否则优先探测本机日常 Chrome 的 active_port，再回退默认 endpoint。
    if env_endpoint and is_endpoint_ready(target_endpoint):
        return "endpoint", target_endpoint

    ws_url = active_port_available(data_dir)
    if ws_url:
        return "active_port", ws_url

    if is_endpoint_ready(target_endpoint):
        return "endpoint", target_endpoint

    raise RuntimeError(
        "未检测到可用的 Chrome CDP 远程调试端口（active_port 与 endpoint 均不可达）。"
        "请任选其一：\n"
        "  1) 在日常 Chrome 打开 chrome://inspect/#remote-debugging 并开启远程调试（active_port 模式）；\n"
        f"  2) 以 --remote-debugging-port 启动 Chrome 并设置 TAOBAO_CDP_ENDPOINT（当前检查：{target_endpoint}）。"
    )
