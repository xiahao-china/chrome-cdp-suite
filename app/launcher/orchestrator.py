# 主控启动编排与 CLI 主入口模块。

from __future__ import annotations

import multiprocessing
import os
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.core.instance_marker import RunningInstance


# 确保 19000 持久化 CDP 隧道在线（在线则直接复用、零 Chrome 弹窗；不在线则自动拉起独立影子后台隧道）
def _ensure_persistent_tunnel_running(
    settings_obj: Any,
    runtime_dir: Path,
    tunnel_marker: Path,
    tunnel_log: Path,
    *,
    frozen: bool,
) -> RunningInstance | None:
    import app.launcher as _pkg

    health = _pkg._fetch_health_json(settings_obj.host, settings_obj.port)
    if health and health.get("cdp_connected"):
        inst = _pkg._find_role_instance(tunnel_marker, "tunnel")
        print(
            f"[cdp-suite] 检测到持久化 CDP 隧道 ({settings_obj.tunnel_base_url}) 已在线，"
            "直接通过隧道通信复用（零二次 Chrome 弹窗）。"
        )
        if frozen and inst is not None and inst.exe_sha256:
            with suppress(OSError):
                if inst.exe_sha256 != _pkg._compute_file_sha256(Path(sys.executable).resolve()):
                    print(
                        "[cdp-suite] 提示：检测到新版主程序，当前继续复用已连接的 19000 底座；"
                        "如需升级底座请执行 --stop --all 后重启。"
                    )
        return inst

    if _pkg._is_tcp_listening(settings_obj.host, settings_obj.port):
        raise RuntimeError(
            f"端口 {settings_obj.host}:{settings_obj.port} 已被占用但非有效隧道底座健康端口，"
            "请检查或调整 CDP_TUNNEL_PORT 后重试。"
        )

    _pkg.prepare_cdp_mode(settings_obj, runtime_dir)
    if frozen:
        shadow_exe = _pkg._prepare_tunnel_shadow_executable(runtime_dir, frozen=True)
        return _pkg._spawn_background_server(
            settings_obj,
            runtime_dir,
            tunnel_marker,
            tunnel_log,
            frozen=True,
            serve_flag="--tunnel-serve",
            role="tunnel",
            host=settings_obj.host,
            port=settings_obj.port,
            require_cdp_connected=True,
            executable_override=shadow_exe,
            extra_args=["--runtime-dir", str(runtime_dir)],
            extra_env={"CDP_RUNTIME_DIR": str(runtime_dir)},
        )
    return _pkg._spawn_background_server(
        settings_obj,
        runtime_dir,
        tunnel_marker,
        tunnel_log,
        frozen=False,
        serve_flag="--tunnel-serve",
        role="tunnel",
        host=settings_obj.host,
        port=settings_obj.port,
        require_cdp_connected=True,
    )


# 分发具体 CLI 子命令或默认双击拉起流程
def _dispatch(args: Any, runtime_dir: Path, *, frozen: bool) -> int:
    import app.launcher as _pkg
    from app.core.config import settings
    from app.core.win_shutdown import register_shutdown_hook

    tunnel_marker, tunnel_log = _pkg.resolve_runtime_paths(
        settings.data_path, marker_name="bridge.pid", log_name="tunnel.log"
    )
    suite_marker, suite_log = _pkg.resolve_runtime_paths(
        settings.data_path, marker_name="suite.pid", log_name="suite.log"
    )

    if args.status:
        return _pkg._handle_status(settings, tunnel_marker, tunnel_log, suite_marker, suite_log)
    if args.stop:
        return _pkg._handle_stop(settings, tunnel_marker, suite_marker, stop_all=args.all)
    if args.tunnel_serve:
        return _pkg._run_tunnel_server(
            settings, runtime_dir, tunnel_marker, tunnel_log, mode="tunnel-serve"
        )
    if args.tunnel_only:
        existing_t = _pkg._find_role_instance(tunnel_marker, "tunnel")
        if existing_t is not None:
            print(_pkg._format_existing_notice(existing_t, settings, role="tunnel"))
            return 0
        _pkg.prepare_cdp_mode(settings, runtime_dir)
        shadow_exe = _pkg._prepare_tunnel_shadow_executable(runtime_dir, frozen=frozen)
        ready_t = _pkg._spawn_background_server(
            settings,
            runtime_dir,
            tunnel_marker,
            tunnel_log,
            frozen=frozen,
            serve_flag="--tunnel-serve",
            role="tunnel",
            host=settings.host,
            port=settings.port,
            require_cdp_connected=True,
            executable_override=shadow_exe if frozen else None,
            extra_args=["--runtime-dir", str(runtime_dir)] if frozen else None,
            extra_env={"CDP_RUNTIME_DIR": str(runtime_dir)} if frozen else None,
        )
        _pkg._print_banner(
            settings,
            runtime_dir,
            pid=ready_t.pid if ready_t else os.getpid(),
            background=True,
            log_path=tunnel_log,
        )
        return 0
    if args.serve or args.foreground:
        register_shutdown_hook(
            lambda: _pkg._post_tabs_cleanup(
                settings.host,
                settings.port,
                namespaces=["gemini", "boss", "taobao"],
                api_token=getattr(settings, "api_token", None),
            )
        )
        return _pkg._run_suite_server(
            settings,
            runtime_dir,
            suite_marker,
            suite_log,
            tunnel_marker,
            tunnel_log,
            mode="serve" if args.serve else "foreground",
            frozen=frozen,
        )

    existing_suite = _pkg._find_role_instance(suite_marker, "suite")
    if existing_suite is not None:
        print(_pkg._format_existing_notice(existing_suite, settings, role="suite"))
        return 0
    if _pkg._is_tcp_listening(settings.suite_host, settings.suite_port):
        raise RuntimeError(
            f"端口 {settings.suite_host}:{settings.suite_port} 已被其他程序占用，"
            "请检查或修改 .env 中的 CDP_SUITE_PORT 后重试。"
        )
    _pkg._ensure_persistent_tunnel_running(
        settings, runtime_dir, tunnel_marker, tunnel_log, frozen=frozen
    )
    ready_suite = _pkg._spawn_background_server(
        settings,
        runtime_dir,
        suite_marker,
        suite_log,
        frozen=frozen,
        serve_flag="--serve",
        role="suite",
        host=settings.suite_host,
        port=settings.suite_port,
        require_cdp_connected=False,
    )
    _pkg._print_suite_banner(
        settings,
        runtime_dir,
        pid=ready_suite.pid if ready_suite else os.getpid(),
        background=True,
        log_path=suite_log,
    )
    return 0


# CLI 主入口
def main(argv: list[str] | None = None) -> int:
    import app.launcher as _pkg

    multiprocessing.freeze_support()
    _pkg._configure_console_utf8()
    frozen = getattr(sys, "frozen", False)
    args = _pkg._build_parser().parse_args(argv)
    runtime_dir = (
        Path(args.runtime_dir).expanduser().resolve()
        if args.runtime_dir
        else _pkg._resolve_runtime_dir()
    )
    os.chdir(runtime_dir)
    interactive_frozen = frozen and not args.no_pause and _pkg._is_interactive_tty()

    try:
        return _dispatch(args, runtime_dir, frozen=frozen)
    except KeyboardInterrupt:
        print("\n[cdp-suite] 收到中断信号，已停止。")
        return 0
    except BaseException as exc:
        if isinstance(exc, SystemExit) and exc.code in (None, 0):
            return 0
        print(f"\n[cdp-suite] 启动失败: {exc}", file=sys.stderr)
        if interactive_frozen and not (args.serve or args.tunnel_serve):
            input("按回车键退出...")
        return 1
