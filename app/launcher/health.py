# 健康探活、端口监听检测、优雅清理请求与 CDP 模式自动协商模块。

from __future__ import annotations

import json
import socket
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.tunnel.engine.cdp import default_chrome_user_data_dir, parse_devtools_active_port

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# 将通配监听地址映射为本地环回连接地址
def _connect_host(host: str) -> str:
    if host in ("0.0.0.0", ""):
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


# 尝试建立短超时 TCP 连接，检测指定主机与端口是否处于监听状态
def _is_tcp_listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((_connect_host(host), port), timeout=0.6):
            return True
    except OSError:
        return False


# 通过访问 /json/version 探测 HTTP CDP 调试端口是否已就绪
def _is_http_cdp_ready(endpoint: str) -> bool:
    url = f"{endpoint.rstrip('/')}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


# 探测本地 HTTP /api/v1/health 接口并返回解析后的 JSON（失败返回 None）
def _fetch_health_json(host: str, port: int) -> dict | None:
    url = f"http://{_connect_host(host)}:{port}/api/v1/health"
    try:
        with _NO_PROXY_OPENER.open(url, timeout=1.5) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


# 向正在运行的 19000 底座发送安全退出前清理（仅清业务标签页，绝不关底座）
def _post_compat_cleanup(host: str, port: int) -> None:
    url = f"http://{_connect_host(host)}:{port}/compat/taobao/shutdown"
    req = urllib.request.Request(url, data=b"{}", method="POST")
    req.add_header("Content-Type", "application/json")
    with suppress(Exception):
        with _NO_PROXY_OPENER.open(req, timeout=2.0):
            pass


# 同步通知 19000 底座关闭自建命名空间标签页（--stop 与 --stop --all 提前清理使用）
def _post_tabs_cleanup(
    host: str,
    port: int,
    *,
    namespaces: list[str] | None = None,
    api_token: str | None = None,
) -> None:
    url = f"http://{_connect_host(host)}:{port}/api/v1/tabs/cleanup"
    body = json.dumps({"namespaces": namespaces}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_token:
        req.add_header("Authorization", f"Bearer {api_token}")
    with suppress(Exception):
        with _NO_PROXY_OPENER.open(req, timeout=3.0):
            pass


# 检测 Chrome DevToolsActivePort 文件存在且对应调试端口正在监听
def _active_port_available(user_data_dir: str | None) -> str | None:
    data_dir = Path(user_data_dir) if user_data_dir else default_chrome_user_data_dir()
    port_file = data_dir / "DevToolsActivePort"
    if not port_file.is_file():
        return None
    try:
        ws_url = parse_devtools_active_port(port_file)
    except Exception:
        return None
    parsed = urlparse(ws_url)
    if parsed.hostname and parsed.port and _is_tcp_listening(parsed.hostname, parsed.port):
        return ws_url
    return None


# 按显式配置或自动探测顺序确保 Chrome CDP 可用（优先日常 Chrome active_port，其次 endpoint）
def prepare_cdp_mode(settings_obj: Any, runtime_dir: Path) -> None:
    import app.launcher as _pkg

    explicit = _pkg._has_explicit_cdp_mode(runtime_dir)

    if settings_obj.cdp_mode == "active_port":
        if _pkg._active_port_available(settings_obj.chrome_user_data_dir):
            return
        if not explicit and _pkg._is_http_cdp_ready(settings_obj.cdp_endpoint):
            settings_obj.cdp_mode = "endpoint"
            print(
                "[cdp-tunnel] 检测到 HTTP CDP 端点，自动切换 endpoint 模式: "
                f"{settings_obj.cdp_endpoint}"
            )
            return
        raise RuntimeError(
            "未检测到日常 Chrome 的 DevToolsActivePort 远程调试监听。"
            "请在日常 Chrome 地址栏打开 chrome://inspect/#remote-debugging 并开启远程调试，"
            "或配置 CDP_MODE=endpoint 指向可用 CDP 端口。"
        )

    if _pkg._is_http_cdp_ready(settings_obj.cdp_endpoint):
        return
    if not explicit and _pkg._active_port_available(settings_obj.chrome_user_data_dir):
        settings_obj.cdp_mode = "active_port"
        print("[cdp-tunnel] 检测到本机 Chrome 远程调试，自动使用 active_port 模式")
        return
    raise RuntimeError(
        f"无法连接到 Chrome CDP 端点 ({settings_obj.cdp_endpoint})，"
        "也未检测到日常 Chrome 的 active_port 远程调试监听。请先开启 Chrome 远程调试后重试。"
    )
