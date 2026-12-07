# Chrome CDP 接入地址解析与目标摘要脱敏模块。
# 兼容两种远程调试接入模式：
# 1. active_port（默认推荐）：读取日常 Chrome User Data 目录的 DevToolsActivePort，
#    拼接为 ws://127.0.0.1:<port><path>
# 2. endpoint：直连以 --remote-debugging-port 启动的 Chrome HTTP 端点（如 http://127.0.0.1:9222）

from __future__ import annotations

import os
import sys
from pathlib import Path
from urllib.parse import urlparse


# 返回当前系统默认的 Chrome User Data 目录
def default_chrome_user_data_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    if sys.platform.startswith("linux"):
        return Path.home() / ".config" / "google-chrome"
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / "Google" / "Chrome" / "User Data"
    return Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data"


# 解析 Chrome 写入的 DevToolsActivePort 文件为 ws://127.0.0.1:<port><path> 地址
def parse_devtools_active_port(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(
            f"未找到 DevToolsActivePort: {path}；"
            "请先在日常 Chrome 打开 chrome://inspect/#remote-debugging 并开启远程调试"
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


# 根据 cdp_mode 解析可直接传给 patchright.chromium.connect_over_cdp 的接入地址
def resolve_cdp_endpoint(
    mode: str,
    cdp_endpoint: str,
    chrome_user_data_dir: str | None = None,
) -> str:
    if mode == "endpoint":
        return cdp_endpoint
    if mode == "active_port":
        data_dir = (
            Path(chrome_user_data_dir) if chrome_user_data_dir else default_chrome_user_data_dir()
        )
        return parse_devtools_active_port(data_dir / "DevToolsActivePort")
    raise ValueError(f"未知 cdp_mode: {mode}")


# 生成适合展示在 /api/v1/health 与 /api/v1/debug 的脱敏目标摘要（隐藏完整 ws guid）
def summarize_cdp_target(target: str | None) -> str | None:
    if not target:
        return None
    parsed = urlparse(target)
    if not parsed.scheme or not parsed.netloc:
        return target[:64]
    path = parsed.path or ""
    if path.startswith("/devtools/browser/"):
        token = path.rsplit("/", 1)[-1]
        masked = f"{token[:6]}...{token[-4:]}" if len(token) > 12 else "***"
        return f"{parsed.scheme}://{parsed.netloc}/devtools/browser/{masked}"
    return f"{parsed.scheme}://{parsed.netloc}{path}"
