# 终端就绪横幅与防重提示文案格式化模块。

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.core.instance_marker import RunningInstance


# 打印 19000 持久化隧道就绪横幅
def _print_banner(
    settings_obj: Any,
    runtime_dir: Path,
    *,
    pid: int,
    background: bool,
    log_path: Path | None = None,
    cdp_mode_override: str | None = None,
) -> None:
    base = f"http://{settings_obj.host}:{settings_obj.port}"
    print("=" * 64)
    print(
        "Chrome CDP Tunnel 已在后台就绪（共享持久化 CDP 底座）"
        if background
        else "Chrome CDP Tunnel 已就绪（共享持久化 CDP 底座）"
    )
    print(f"  运行目录 : {runtime_dir}")
    print(f"  进程 PID : {pid}")
    print(f"  健康探活 : {base}/api/v1/health")
    print(f"  调试全景 : {base}/api/v1/debug")
    print(f"  淘宝兼容 : {base}/compat/taobao")
    print(f"  驱动内核 : patchright ({cdp_mode_override or settings_obj.cdp_mode})")
    if log_path is not None:
        print(f"  后台日志 : {log_path}")
    print("=" * 64)


# 打印三合一能力中枢就绪横幅
def _print_suite_banner(
    settings_obj: Any,
    runtime_dir: Path,
    *,
    pid: int,
    background: bool,
    log_path: Path | None = None,
) -> None:
    suite_base = f"http://{settings_obj.suite_host}:{settings_obj.suite_port}"
    tunnel_base = settings_obj.tunnel_base_url
    print("=" * 68)
    print(
        "Chrome CDP Suite（三合一全能中枢）已在后台就绪"
        if background
        else "Chrome CDP Suite（三合一全能中枢）已就绪"
    )
    print(f"  运行目录 : {runtime_dir}")
    print(f"  中枢 PID : {pid}")
    print(f"  统一 MCP : {suite_base}/mcp  （含 Gemini + BOSS + 淘宝 + Debug 共 22 工具）")
    print(f"  中枢健康 : {suite_base}/api/v1/health")
    print(f"  Gemini   : {suite_base}/api/v1/gemini/tasks")
    print(f"  BOSS直聘 : {suite_base}/api/v1/boss/jobs/search")
    print(f"  淘宝商品 : {suite_base}/api/v1/taobao/search  (兼容: {tunnel_base}/compat/taobao)")
    print(f"  持久隧道 : {tunnel_base}/api/v1/debug  (--stop 默认保留隧道常驻)")
    if log_path is not None:
        print(f"  中枢日志 : {log_path}")
    print(
        "  接口鉴权 : 已启用 Bearer Token"
        if settings_obj.api_token
        else "  接口鉴权 : 未配置 API_TOKEN（仅限本机白名单访问）"
    )
    print("=" * 68)


# 构造检测到已有实例在运行时的友好提示文案
def _format_existing_notice(
    inst: RunningInstance,
    settings_obj: Any,
    *,
    role: str = "suite",
) -> str:
    if role == "tunnel":
        host = inst.host or settings_obj.host
        port = inst.port or settings_obj.port
        label = "Chrome CDP Tunnel 持久化底座"
        endpoint = f"http://{host}:{port}/api/v1/health"
    else:
        host = inst.host or settings_obj.suite_host
        port = inst.port or settings_obj.suite_port
        label = "Chrome CDP Suite（三合一中枢）"
        endpoint = f"http://{host}:{port}/mcp"
    source_desc = "运行标记" if inst.source == "pid_file" else "系统进程"
    return (
        f"[cdp-suite] 检测到 {label} 已在运行"
        f"（PID: {inst.pid}, 来源: {source_desc}, 地址: {endpoint}），不重复启动。"
    )
