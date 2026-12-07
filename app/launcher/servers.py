# 19000 隧道服务进程、19100 三合一中枢服务进程与 --status 状态查询模块。

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any


# 运行 19000 持久化隧道进程主体
def _run_tunnel_server(
    settings_obj: Any,
    runtime_dir: Path,
    marker_path: Path,
    log_path: Path,
    *,
    mode: str,
) -> int:
    import uvicorn

    import app.launcher as _pkg
    from app.main import create_app

    existing = _pkg._find_role_instance(marker_path, "tunnel")
    if existing is not None:
        print(_pkg._format_existing_notice(existing, settings_obj, role="tunnel"))
        return 0
    if _pkg._is_tcp_listening(settings_obj.host, settings_obj.port):
        raise RuntimeError(
            f"端口 {settings_obj.host}:{settings_obj.port} 已被其他程序占用，"
            "请检查或修改 .env 中的 CDP_TUNNEL_PORT 后重试。"
        )

    exe_hash = (
        _pkg._compute_file_sha256(Path(sys.executable).resolve())
        if getattr(sys, "frozen", False)
        else None
    )
    _pkg.write_pid_marker(
        marker_path,
        mode=mode,
        host=settings_obj.host,
        port=settings_obj.port,
        log_file=log_path,
        cdp_mode=settings_obj.cdp_mode,
        exe_sha256=exe_hash,
    )
    try:
        _pkg.prepare_cdp_mode(settings_obj, runtime_dir)
        _pkg.write_pid_marker(
            marker_path,
            mode=mode,
            host=settings_obj.host,
            port=settings_obj.port,
            log_file=log_path,
            cdp_mode=settings_obj.cdp_mode,
            exe_sha256=exe_hash,
        )
        _pkg._print_banner(
            settings_obj,
            runtime_dir,
            pid=os.getpid(),
            background=(mode != "foreground"),
            log_path=log_path if mode != "foreground" else None,
        )
        uvicorn.run(
            create_app(),
            host=settings_obj.host,
            port=settings_obj.port,
            workers=1,
            log_level="info",
        )
        return 0
    finally:
        _pkg.remove_pid_marker(marker_path, expected_pid=os.getpid())


# 运行 19100 三合一能力中枢进程主体
def _run_suite_server(
    settings_obj: Any,
    runtime_dir: Path,
    suite_marker: Path,
    suite_log: Path,
    tunnel_marker: Path,
    tunnel_log: Path,
    *,
    mode: str,
    frozen: bool,
) -> int:
    import uvicorn

    import app.launcher as _pkg
    from app.suite_main import create_suite_app

    existing = _pkg._find_role_instance(suite_marker, "suite")
    if existing is not None:
        print(_pkg._format_existing_notice(existing, settings_obj, role="suite"))
        return 0
    if _pkg._is_tcp_listening(settings_obj.suite_host, settings_obj.suite_port):
        raise RuntimeError(
            f"端口 {settings_obj.suite_host}:{settings_obj.suite_port} 已被其他程序占用，"
            "请检查或修改 CDP_SUITE_PORT 后重试。"
        )

    _pkg._ensure_persistent_tunnel_running(
        settings_obj, runtime_dir, tunnel_marker, tunnel_log, frozen=frozen
    )
    _pkg.write_pid_marker(
        suite_marker,
        mode=mode,
        host=settings_obj.suite_host,
        port=settings_obj.suite_port,
        log_file=suite_log,
        cdp_mode=f"tunnel ({settings_obj.tunnel_base_url})",
    )
    try:
        _pkg._print_suite_banner(
            settings_obj,
            runtime_dir,
            pid=os.getpid(),
            background=(mode == "serve"),
            log_path=suite_log if mode == "serve" else None,
        )
        uvicorn.run(
            create_suite_app(),
            host=settings_obj.suite_host,
            port=settings_obj.suite_port,
            workers=1,
            log_level="info",
        )
        return 0
    finally:
        _pkg.remove_pid_marker(suite_marker, expected_pid=os.getpid())


# 处理 --status 子命令：同时展示 19000 隧道与 19100 三合一中枢运行状态
def _handle_status(
    settings_obj: Any,
    tunnel_marker: Path,
    tunnel_log: Path,
    suite_marker: Path | None = None,
    suite_log: Path | None = None,
) -> int:
    import app.launcher as _pkg

    t_inst = _pkg._find_role_instance(tunnel_marker, "tunnel")
    s_inst = _pkg._find_role_instance(suite_marker, "suite") if suite_marker is not None else None

    if t_inst is None and s_inst is None:
        if _pkg._is_tcp_listening(settings_obj.host, settings_obj.port):
            print(
                f"[cdp-tunnel] 未发现运行中的实例，但端口 "
                f"{settings_obj.host}:{settings_obj.port} 已被其他程序占用。"
            )
            return 1
        print("[cdp-tunnel] Chrome CDP Tunnel / Suite 当前均未运行。")
        return 0

    if t_inst is not None:
        host = t_inst.host or settings_obj.host
        port = t_inst.port or settings_obj.port
        health = _pkg._fetch_health_json(host, port)
        print(f"[cdp-tunnel] Chrome CDP Tunnel 正在运行 (PID: {t_inst.pid}, 来源: {t_inst.source})")
        print(f"  健康检查 : http://{host}:{port}/api/v1/health")
        print(f"  调试全景 : http://{host}:{port}/api/v1/debug")
        print(f"  淘宝兼容 : http://{host}:{port}/compat/taobao")
        print(f"  日志路径 : {t_inst.log_file or tunnel_log}")
        if t_inst.started_at:
            print(f"  启动时间 : {t_inst.started_at}")
        if health:
            print(
                f"  CDP 状态 : connected={health.get('cdp_connected')}, "
                f"mode={health.get('cdp_mode')}, uptime={health.get('uptime_s')}s"
            )
    else:
        print("[cdp-tunnel] Chrome CDP Tunnel（19000 底座）当前未运行。")

    if suite_marker is not None:
        if s_inst is not None:
            s_host = s_inst.host or settings_obj.suite_host
            s_port = s_inst.port or settings_obj.suite_port
            s_health = _pkg._fetch_health_json(s_host, s_port)
            print(f"[cdp-suite] 三合一能力中枢正在运行 (PID: {s_inst.pid}, 来源: {s_inst.source})")
            print(f"  统一 MCP : http://{s_host}:{s_port}/mcp")
            print(f"  中枢健康 : http://{s_host}:{s_port}/api/v1/health")
            print(f"  日志路径 : {s_inst.log_file or suite_log}")
            if s_health:
                caps = s_health.get("capabilities") or {}
                print(
                    f"  能力状态 : gemini={bool((caps.get('gemini') or {}).get('ready'))}, "
                    f"boss={bool((caps.get('boss') or {}).get('cdp_connected'))}, "
                    f"taobao={bool((caps.get('taobao') or {}).get('ok'))}"
                )
        else:
            print("[cdp-suite] 三合一能力中枢（19100）当前未运行。")
    return 0
