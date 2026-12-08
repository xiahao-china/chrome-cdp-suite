# 主控启动编排与 CLI 主入口模块：
# 负责解析 CLI 参数，协调 19000 持久化 CDP 隧道底座与 19100 三合一业务中枢的启停与复用。

from __future__ import annotations

import multiprocessing
import os
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.core.instance_marker import RunningInstance


# 确保 19000 持久化 CDP 隧道在线：
# - 若已在线且 CDP 已连接：直接复用，避免 Chrome 二次弹出远程调试授权框
# - 若端口被非本服务占用：直接抛错提示用户修改端口
# - 若未启动：自动在后台拉起 19000 隧道进程（打包态使用影子 exe，防止主 exe 升级时文件被锁）
def _ensure_persistent_tunnel_running(
    settings_obj: Any,
    runtime_dir: Path,
    tunnel_marker: Path,
    tunnel_log: Path,
    *,
    frozen: bool,
) -> RunningInstance | None:
    import app.launcher as _pkg

    # 1. 先探测 19000 健康接口，判断隧道是否已在线且 CDP 长连接正常
    health = _pkg._fetch_health_json(settings_obj.host, settings_obj.port)
    if health and health.get("cdp_connected"):
        inst = _pkg._find_role_instance(tunnel_marker, "tunnel")
        print(
            f"[cdp-suite] 检测到持久化 CDP 隧道 ({settings_obj.tunnel_base_url}) 已在线，"
            "直接通过隧道通信复用（零二次 Chrome 弹窗）。"
        )
        # 打包成单文件 exe 时，对比已运行底座与当前 exe 的 SHA256，提示是否存在新版本
        if frozen and inst is not None and inst.exe_sha256:
            with suppress(OSError):
                if inst.exe_sha256 != _pkg._compute_file_sha256(Path(sys.executable).resolve()):
                    print(
                        "[cdp-suite] 提示：检测到新版主程序，当前继续复用已连接的 19000 底座；"
                        "如需升级底座请执行 --stop --all 后重启。"
                    )
        return inst

    # 2. 健康检查未通过但 TCP 端口已被监听，说明端口被其他进程占用
    if _pkg._is_tcp_listening(settings_obj.host, settings_obj.port):
        raise RuntimeError(
            f"端口 {settings_obj.host}:{settings_obj.port} 已被占用但非有效隧道底座健康端口，"
            "请检查或调整 CDP_TUNNEL_PORT 后重试。"
        )

    # 3. 准备 Chrome CDP 连接模式（自动探测 DevToolsActivePort 或指定 endpoint）
    _pkg.prepare_cdp_mode(settings_obj, runtime_dir)
    if frozen:
        # 打包态：复制一份独立影子 exe 来运行 19000 底座，确保后续替换主 exe 不受文件锁影响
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
    # 开发态：直接用当前 Python 解释器在后台拉起 --tunnel-serve 子进程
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


# 分发具体 CLI 子命令或默认双击拉起流程：
# 参数说明：
# - args: cli._build_parser() 解析出的命名空间对象（包含各子命令开关）
# - runtime_dir: 运行时工作目录（用于定位 .env、data/、logs 等）
# - frozen: 是否为 PyInstaller 单文件打包运行态
def _dispatch(args: Any, runtime_dir: Path, *, frozen: bool) -> int:
    import app.launcher as _pkg
    from app.core.config import settings
    from app.core.win_shutdown import register_shutdown_hook

    # 解析 19000 隧道底座（bridge.pid / tunnel.log）与 19100 业务中枢（suite.pid / suite.log）路径
    tunnel_marker, tunnel_log = _pkg.resolve_runtime_paths(
        settings.data_path, marker_name="bridge.pid", log_name="tunnel.log"
    )
    suite_marker, suite_log = _pkg.resolve_runtime_paths(
        settings.data_path, marker_name="suite.pid", log_name="suite.log"
    )

    # [--status] 仅查询并打印 19000 隧道与 19100 中枢的运行状态、端口与能力健康度
    if args.status:
        return _pkg._handle_status(settings, tunnel_marker, tunnel_log, suite_marker, suite_log)

    # [--stop] 停止 19100 业务中枢并清理其自建页签；默认保留 19000 常驻，附加 --all 时连底座一并停止
    if args.stop:
        return _pkg._handle_stop(settings, tunnel_marker, suite_marker, stop_all=args.all)

    # [--tunnel-serve] 内部子进程参数：直接在当前进程阻塞运行 19000 隧道底座（app/main.py）
    if args.tunnel_serve:
        return _pkg._run_tunnel_server(
            settings, runtime_dir, tunnel_marker, tunnel_log, mode="tunnel-serve"
        )

    # [--tunnel-only] 仅拉起或检查 19000 持久化隧道底座，不启动 19100 三合一业务中枢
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

    # [--serve / --foreground] 在当前进程直接运行 19100 三合一业务中枢（app/suite_main.py）：
    # - --serve: 由默认无参启动派生的后台子进程使用
    # - --foreground: 开发者前台阻塞调试模式（日志直接打到控制台，便于 PyCharm 断点调试）
    if args.serve or args.foreground:
        # 注册 Windows 控制台/关机退出钩子：退出 19100 时通过 HTTP 清理三大业务自建标签页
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

    # [默认无参模式 / 双击 exe 启动]：
    # 1. 若 19100 中枢已在运行则直接提示退出（防重启动）
    existing_suite = _pkg._find_role_instance(suite_marker, "suite")
    if existing_suite is not None:
        print(_pkg._format_existing_notice(existing_suite, settings, role="suite"))
        return 0
    # 2. 若 19100 端口已被非本服务占用则报错退出
    if _pkg._is_tcp_listening(settings.suite_host, settings.suite_port):
        raise RuntimeError(
            f"端口 {settings.suite_host}:{settings.suite_port} 已被其他程序占用，"
            "请检查或修改 .env 中的 CDP_SUITE_PORT 后重试。"
        )
    # 3. 先确保 19000 持久化隧道底座已在线（在线则复用，未启动则后台拉起）
    _pkg._ensure_persistent_tunnel_running(
        settings, runtime_dir, tunnel_marker, tunnel_log, frozen=frozen
    )
    # 4. 在后台拉起 19100 三合一能力中枢（内部传入 --serve），等待端口就绪后打印横幅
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


# CLI 全局主入口（由 app/launcher/__main__.py 与根目录 run_launcher.py 调用）
def main(argv: list[str] | None = None) -> int:
    import app.launcher as _pkg

    # 兼容 Windows PyInstaller 打包态下的多进程调用
    multiprocessing.freeze_support()
    # 统一控制台 stdout/stderr 编码为 UTF-8，避免中文日志乱码
    _pkg._configure_console_utf8()
    frozen = getattr(sys, "frozen", False)
    args = _pkg._build_parser().parse_args(argv)
    # 确定运行时根目录（优先使用隐藏参数 --runtime-dir，供影子 exe 继承主目录）
    runtime_dir = (
        Path(args.runtime_dir).expanduser().resolve()
        if args.runtime_dir
        else _pkg._resolve_runtime_dir()
    )
    os.chdir(runtime_dir)
    # 仅在打包态双击打开的交互窗口中，报错时暂停等待按键，防止黑框一闪而过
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
