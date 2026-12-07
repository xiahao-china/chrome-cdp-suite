# 三合一统一启动与双进程生命周期管理入口（兼容源码运行、Windows venv shim 与单文件 exe）。
# 双进程职责隔离设计：
# 1. 持久化 CDP 隧道守护进程（--tunnel-serve，端口 19000，标记 data/bridge.pid）：
#    - 唯一持锁 Chrome Patchright CDP 连接；提供 /api/v1/tabs/*、/page/*、/compat/taobao 与 /debug。
#    - 即使业务中枢 --stop 也绝不退出，绝不关闭用户 Chrome。
# 2. 三合一能力中枢服务（默认双击 / --serve / --foreground，端口 19100，标记 data/suite.pid）：
#    - 挂载 Gemini Web + BOSS 直聘（只读）+ 淘宝 CLI + 统一调试 REST 与 21 个 MCP 工具。
#    - 启动时先探测 19000 是否在线：若在运行直接走隧道连接（零 Chrome 弹窗），
#      若不在线则先以独立后台子进程拉起 19000 隧道并等待 cdp_connected=True 后再启动中枢。
# 3. 停止与查看命令：
#    - --status      : 同时报告 19000 隧道与 19100 三合一中枢运行状态
#    - --stop        : 默认仅停止 19100 业务中枢并清业务标签页，保留 19000 持久化隧道常驻
#    - --stop --all  : 连同 19000 持久化隧道一起安全停止（仍绝不关闭用户 Chrome）
#    - --tunnel-only : 仅确保/拉起 19000 隧道底座（不拉起 19100 中枢）

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlparse

from app.core.instance_marker import (
    SHADOW_TUNNEL_EXE_NAME,
    RunningInstance,
    find_all_running_instances,
    find_existing_instance,
    is_process_alive,
    remove_pid_marker,
    resolve_runtime_paths,
    terminate_process,
    write_pid_marker,
)
from app.engine.cdp import default_chrome_user_data_dir, parse_devtools_active_port

# 后台日志轮转阈值（5 MiB）与等待服务端口就绪的最大超时秒数
_MAX_LOG_BYTES = 5 * 1024 * 1024
_BG_READY_TIMEOUT_SEC = 195.0
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# 强制将标准输出/错误流切换为 UTF-8，避免 Windows PowerShell / cmd 中文输出乱码
def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            with suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")


# 推导服务运行目录：显式参数 > CDP_RUNTIME_DIR > 影子副本自动上溯 > exe 所在目录 / 仓库根目录
def _resolve_runtime_dir(runtime_dir_arg: str | None = None) -> Path:
    if runtime_dir_arg:
        return Path(runtime_dir_arg).expanduser().resolve()
    env_dir = os.environ.get("CDP_RUNTIME_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        if (
            exe.name.lower() == SHADOW_TUNNEL_EXE_NAME
            and len(exe.parents) >= 3
            and exe.parent.name.lower() == "runtime"
            and exe.parent.parent.name.lower() == "data"
        ):
            return exe.parents[2]
        return exe.parent
    return Path(__file__).resolve().parent.parent


# 计算文件 SHA-256 摘要，用于影子副本比对与版本提示
def _compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# 为 19000 底座准备独立影子可执行文件，避免锁死 dist 下的主程序致使重筑失败
def _prepare_tunnel_shadow_executable(runtime_dir: Path, *, frozen: bool) -> Path:
    src = Path(sys.executable).resolve()
    if not frozen:
        return src
    dst_dir = runtime_dir / "data" / "runtime"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / SHADOW_TUNNEL_EXE_NAME
    src_hash = _compute_file_sha256(src)
    if dst.is_file():
        with suppress(OSError):
            if _compute_file_sha256(dst) == src_hash:
                return dst

    tmp = dst.with_suffix(".exe.tmp")
    shutil.copy2(src, tmp)
    last_exc: OSError | None = None
    for _ in range(3):
        try:
            os.replace(tmp, dst)
            return dst
        except OSError as exc:
            last_exc = exc
            time.sleep(0.3)
    with suppress(OSError):
        tmp.unlink(missing_ok=True)
    if last_exc is not None:
        raise last_exc
    return dst


# 判断当前标准输入是否挂载在交互式终端
def _is_interactive_tty() -> bool:
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except Exception:
        return False


# 兼容单参 monkeypatch 的按角色查重包装函数
def _find_role_instance(marker_path: Path, role: str) -> RunningInstance | None:
    try:
        return find_existing_instance(marker_path, role=role)
    except TypeError:
        return find_existing_instance(marker_path)


# 兼容单参 monkeypatch 的按角色全量扫描包装函数
def _find_all_role_instances(marker_path: Path, role: str) -> list[RunningInstance]:
    try:
        return find_all_running_instances(marker_path, role=role)
    except TypeError:
        return find_all_running_instances(marker_path)


# 检查环境变量或运行目录 .env 中是否显式指定了 CDP_MODE
def _has_explicit_cdp_mode(runtime_dir: Path) -> bool:
    if os.environ.get("CDP_MODE") or os.environ.get("CDP_TUNNEL_CDP_MODE"):
        return True
    env_file = runtime_dir / ".env"
    if not env_file.is_file():
        return False
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        upper = line.upper()
        if upper.startswith("CDP_MODE=") or upper.startswith("CDP_TUNNEL_CDP_MODE="):
            return True
    return False


# 通过访问 /json/version 探测 HTTP CDP 调试端口是否已就绪
def _is_http_cdp_ready(endpoint: str) -> bool:
    url = f"{endpoint.rstrip('/')}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            return resp.status == 200
    except Exception:
        return False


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
def prepare_cdp_mode(settings_obj, runtime_dir: Path) -> None:
    explicit = _has_explicit_cdp_mode(runtime_dir)

    if settings_obj.cdp_mode == "active_port":
        if _active_port_available(settings_obj.chrome_user_data_dir):
            return
        if not explicit and _is_http_cdp_ready(settings_obj.cdp_endpoint):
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

    if _is_http_cdp_ready(settings_obj.cdp_endpoint):
        return
    if not explicit and _active_port_available(settings_obj.chrome_user_data_dir):
        settings_obj.cdp_mode = "active_port"
        print("[cdp-tunnel] 检测到本机 Chrome 远程调试，自动使用 active_port 模式")
        return
    raise RuntimeError(
        f"无法连接到 Chrome CDP 端点 ({settings_obj.cdp_endpoint})，"
        "也未检测到日常 Chrome 的 active_port 远程调试监听。请先开启 Chrome 远程调试后重试。"
    )


# 当后台日志超过单文件上限时滚动备份为 .log.1
def _rotate_log_if_needed(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.is_file() and log_path.stat().st_size > _MAX_LOG_BYTES:
        backup = log_path.with_suffix(".log.1")
        try:
            backup.unlink(missing_ok=True)
            log_path.replace(backup)
        except OSError:
            pass


# 读取自指定字节偏移之后新增的日志尾部内容，用于在启动失败时展示报错原因
def _read_new_log_tail(log_path: Path, offset: int, max_chars: int = 1200) -> str:
    if not log_path.is_file():
        return ""
    try:
        with log_path.open("rb") as fp:
            fp.seek(max(offset, 0))
            chunk = fp.read()
        text = chunk.decode("utf-8", errors="replace").strip()
        if len(text) > max_chars:
            return text[-max_chars:]
        return text
    except OSError:
        return ""


# 启动跨平台脱离式无窗口后台子进程（Windows 上不使用互斥的 DETACHED_PROCESS，防止残留黑框）
def _popen_detached_background(
    cmd: list[str],
    *,
    runtime_dir: Path,
    log_path: Path,
    allow_breakaway: bool = True,
    extra_env: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    # 清除 PyInstaller --onefile 引导层注入的临时目录环境变量，确保脱离启动壳的后台进程
    # 自行解压独立的 _MEIPASS，绝不复用即将被短命启动器删除的父级 _MEI* 目录
    for env_key in list(env.keys()):
        if env_key in {"_MEIPASS", "_MEIPASS2"} or env_key.startswith(("_PYI_", "PYI_")):
            env.pop(env_key, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    if extra_env:
        env.update(extra_env)

    base_kwargs: dict = {
        "cwd": str(runtime_dir),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        new_grp = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        flags = no_win | new_grp | (breakaway if allow_breakaway else 0)
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
        base_kwargs["startupinfo"] = si
        with log_path.open("ab") as log_fp:
            try:
                return subprocess.Popen(
                    cmd,
                    stdout=log_fp,
                    stderr=subprocess.STDOUT,
                    creationflags=flags,
                    **base_kwargs,
                )
            except OSError:
                # 某些受限 Job 禁止 breakaway，回退不带 breakaway 的标志重试
                return subprocess.Popen(
                    cmd,
                    stdout=log_fp,
                    stderr=subprocess.STDOUT,
                    creationflags=no_win | new_grp,
                    **base_kwargs,
                )
    with log_path.open("ab") as log_fp:
        return subprocess.Popen(
            cmd,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            **base_kwargs,
        )


# 打印 19000 持久化隧道就绪横幅
def _print_banner(
    settings_obj,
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
    settings_obj,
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
    settings_obj,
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


# 通用无窗口后台服务拉起函数（供隧道底座与三合一中枢共用）
def _spawn_background_server(
    settings_obj,
    runtime_dir: Path,
    marker_path: Path,
    log_path: Path,
    *,
    frozen: bool,
    serve_flag: str = "--tunnel-serve",
    role: str = "tunnel",
    host: str | None = None,
    port: int | None = None,
    require_cdp_connected: bool = False,
    executable_override: Path | None = None,
    extra_args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> RunningInstance | None:
    target_host = host or settings_obj.host
    target_port = port or settings_obj.port
    _rotate_log_if_needed(log_path)
    offset = log_path.stat().st_size if log_path.is_file() else 0

    exe = str(executable_override) if executable_override is not None else sys.executable
    tail_args = list(extra_args or [])
    cmd = (
        [exe, serve_flag, *tail_args]
        if frozen
        else [exe, "-m", "app.launcher", serve_flag, *tail_args]
    )
    if role == "tunnel":
        print("[cdp-tunnel] 正在后台启动持久化 CDP 隧道（首次如弹窗请在 Chrome 点一次「允许」）...")
    else:
        print("[cdp-suite] 正在后台启动三合一能力中枢 (Gemini + BOSS + 淘宝 + Debug)...")

    proc = _popen_detached_background(
        cmd,
        runtime_dir=runtime_dir,
        log_path=log_path,
        extra_env=extra_env,
    )

    deadline = time.monotonic() + _BG_READY_TIMEOUT_SEC
    while time.monotonic() < deadline:
        if _is_tcp_listening(target_host, target_port):
            if require_cdp_connected:
                health = _fetch_health_json(target_host, target_port)
                if not health or not health.get("cdp_connected"):
                    time.sleep(0.3)
                    continue
            inst = _find_role_instance(marker_path, role)
            return inst or RunningInstance(
                pid=proc.pid,
                source="spawned",
                host=target_host,
                port=target_port,
                log_file=str(log_path),
            )
        exit_code = proc.poll()
        if exit_code is not None:
            detail = _read_new_log_tail(log_path, offset)
            remove_pid_marker(marker_path, expected_pid=proc.pid)
            msg = f"后台进程启动失败（{role}, 退出码 {exit_code}）。"
            if detail:
                msg = f"{msg}\n{detail}"
            raise RuntimeError(msg)
        time.sleep(0.25)

    timed_out_marker = _find_role_instance(marker_path, role)
    if timed_out_marker is not None and timed_out_marker.pid != proc.pid:
        terminate_process(timed_out_marker.pid, timeout=3.0)
    terminate_process(proc.pid, timeout=3.0)
    remove_pid_marker(marker_path)
    detail = _read_new_log_tail(log_path, offset)
    msg = f"等待后台进程就绪超时（{int(_BG_READY_TIMEOUT_SEC)}s）：{target_host}:{target_port}"
    if detail:
        msg = f"{msg}\n{detail}"
    raise TimeoutError(msg)


# 确保 19000 持久化 CDP 隧道在线（在线则直接复用、零 Chrome 弹窗；不在线则自动拉起独立影子后台隧道）
def _ensure_persistent_tunnel_running(
    settings_obj,
    runtime_dir: Path,
    tunnel_marker: Path,
    tunnel_log: Path,
    *,
    frozen: bool,
) -> RunningInstance | None:
    health = _fetch_health_json(settings_obj.host, settings_obj.port)
    if health and health.get("cdp_connected"):
        inst = _find_role_instance(tunnel_marker, "tunnel")
        print(
            f"[cdp-suite] 检测到持久化 CDP 隧道 ({settings_obj.tunnel_base_url}) 已在线，"
            "直接通过隧道通信复用（零二次 Chrome 弹窗）。"
        )
        if frozen and inst is not None and inst.exe_sha256:
            with suppress(OSError):
                if inst.exe_sha256 != _compute_file_sha256(Path(sys.executable).resolve()):
                    print(
                        "[cdp-suite] 提示：检测到新版主程序，当前继续复用已连接的 19000 底座；"
                        "如需升级底座请执行 --stop --all 后重启。"
                    )
        return inst

    if _is_tcp_listening(settings_obj.host, settings_obj.port):
        raise RuntimeError(
            f"端口 {settings_obj.host}:{settings_obj.port} 已被占用但非有效隧道底座健康端口，"
            "请检查或调整 CDP_TUNNEL_PORT 后重试。"
        )

    prepare_cdp_mode(settings_obj, runtime_dir)
    if frozen:
        shadow_exe = _prepare_tunnel_shadow_executable(runtime_dir, frozen=True)
        return _spawn_background_server(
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
    return _spawn_background_server(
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


# 运行 19000 持久化隧道进程主体
def _run_tunnel_server(
    settings_obj,
    runtime_dir: Path,
    marker_path: Path,
    log_path: Path,
    *,
    mode: str,
) -> int:
    import uvicorn

    from app.main import create_app

    existing = _find_role_instance(marker_path, "tunnel")
    if existing is not None:
        print(_format_existing_notice(existing, settings_obj, role="tunnel"))
        return 0

    if _is_tcp_listening(settings_obj.host, settings_obj.port):
        raise RuntimeError(
            f"端口 {settings_obj.host}:{settings_obj.port} 已被其他程序占用，"
            "请检查或修改 .env 中的 CDP_TUNNEL_PORT 后重试。"
        )

    exe_hash = (
        _compute_file_sha256(Path(sys.executable).resolve())
        if getattr(sys, "frozen", False)
        else None
    )
    write_pid_marker(
        marker_path,
        mode=mode,
        host=settings_obj.host,
        port=settings_obj.port,
        log_file=log_path,
        cdp_mode=settings_obj.cdp_mode,
        exe_sha256=exe_hash,
    )
    try:
        prepare_cdp_mode(settings_obj, runtime_dir)
        write_pid_marker(
            marker_path,
            mode=mode,
            host=settings_obj.host,
            port=settings_obj.port,
            log_file=log_path,
            cdp_mode=settings_obj.cdp_mode,
            exe_sha256=exe_hash,
        )
        _print_banner(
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
        remove_pid_marker(marker_path, expected_pid=os.getpid())


# 运行 19100 三合一能力中枢进程主体
def _run_suite_server(
    settings_obj,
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

    from app.suite_main import create_suite_app

    existing = _find_role_instance(suite_marker, "suite")
    if existing is not None:
        print(_format_existing_notice(existing, settings_obj, role="suite"))
        return 0

    if _is_tcp_listening(settings_obj.suite_host, settings_obj.suite_port):
        raise RuntimeError(
            f"端口 {settings_obj.suite_host}:{settings_obj.suite_port} 已被其他程序占用，"
            "请检查或修改 CDP_SUITE_PORT 后重试。"
        )

    _ensure_persistent_tunnel_running(
        settings_obj,
        runtime_dir,
        tunnel_marker,
        tunnel_log,
        frozen=frozen,
    )

    write_pid_marker(
        suite_marker,
        mode=mode,
        host=settings_obj.suite_host,
        port=settings_obj.suite_port,
        log_file=suite_log,
        cdp_mode=f"tunnel ({settings_obj.tunnel_base_url})",
    )
    try:
        _print_suite_banner(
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
        remove_pid_marker(suite_marker, expected_pid=os.getpid())


# 处理 --status 子命令：同时展示 19000 隧道与 19100 三合一中枢运行状态
def _handle_status(
    settings_obj,
    tunnel_marker: Path,
    tunnel_log: Path,
    suite_marker: Path | None = None,
    suite_log: Path | None = None,
) -> int:
    t_inst = _find_role_instance(tunnel_marker, "tunnel")
    s_inst = _find_role_instance(suite_marker, "suite") if suite_marker is not None else None

    if t_inst is None and s_inst is None:
        t_busy = _is_tcp_listening(settings_obj.host, settings_obj.port)
        if t_busy:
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
        health = _fetch_health_json(host, port)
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
            s_health = _fetch_health_json(s_host, s_port)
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


# 停止指定角色的全部实例并移除对应 PID 标记
def _stop_role_instances(marker_path: Path, role: str, label: str) -> list[int]:
    instances = _find_all_role_instances(marker_path, role)
    if not instances:
        remove_pid_marker(marker_path)
        return []

    stopped_pids: list[int] = []
    for inst in instances:
        if is_process_alive(inst.pid) and terminate_process(inst.pid, timeout=5.0):
            stopped_pids.append(inst.pid)
        if inst.ppid and inst.ppid not in stopped_pids and inst.source == "pid_file":
            wait_deadline = time.monotonic() + 1.5
            while time.monotonic() < wait_deadline and is_process_alive(inst.ppid):
                time.sleep(0.1)
            if is_process_alive(inst.ppid) and terminate_process(inst.ppid, timeout=2.0):
                stopped_pids.append(inst.ppid)
    remove_pid_marker(marker_path)
    if stopped_pids:
        print(f"[cdp-suite] 已停止 {label}（PID: {', '.join(map(str, stopped_pids))}）。")
    return stopped_pids


# 处理 --stop / --stop --all：先停 19100 并通过 HTTP 主动清全部业务页签，再按需停 19000
def _handle_stop(
    settings_obj,
    tunnel_marker: Path,
    suite_marker: Path,
    *,
    stop_all: bool = False,
) -> int:
    stopped_suite = _stop_role_instances(suite_marker, "suite", "三合一能力中枢 (19100)")
    _post_tabs_cleanup(
        settings_obj.host,
        settings_obj.port,
        namespaces=None if stop_all else ["gemini", "boss", "taobao"],
        api_token=getattr(settings_obj, "api_token", None),
    )
    _post_compat_cleanup(settings_obj.host, settings_obj.port)

    if stop_all:
        stopped_tunnel = _stop_role_instances(
            tunnel_marker, "tunnel", "持久化 CDP 隧道底座 (19000)"
        )
        if not stopped_suite and not stopped_tunnel:
            print("[cdp-suite] 当前未检测到正在运行的任何服务实例。")
        return 0

    if not stopped_suite:
        print("[cdp-suite] 当前未检测到运行中的三合一能力中枢（19100）。")
    if _find_role_instance(tunnel_marker, "tunnel") is not None or _is_tcp_listening(
        settings_obj.host, settings_obj.port
    ):
        print(
            "[cdp-suite] 持久化 CDP 隧道底座 (19000) 已保持常驻运行；"
            "下次双击将直接通过隧道复用（如需连底座一起停止请加 --all）。"
        )
    return 0


# 构建命令行参数解析器
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chrome-cdp-tunnel",
        description="Chrome CDP 三合一全能本地桥接套件（19000 隧道 + 19100 三合一中枢）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--foreground",
        action="store_true",
        help="在前台阻塞运行三合一中枢（自动复用或拉起 19000 持久化隧道）",
    )
    group.add_argument(
        "--serve",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--tunnel-serve",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--tunnel-only",
        action="store_true",
        help="仅启动或检查 19000 持久化 CDP 隧道底座（不拉起 19100 能力中枢）",
    )
    group.add_argument(
        "--status",
        action="store_true",
        help="同时查看 19000 隧道与 19100 三合一中枢运行状态",
    )
    group.add_argument(
        "--stop",
        action="store_true",
        help="停止 19100 三合一能力中枢（默认保留 19000 隧道常驻；加 --all 可连底座一起停止）",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="与 --stop 配合使用：同时停止 19000 持久化隧道（绝不关闭用户 Chrome）",
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="退出时不等待按键或短暂停留",
    )
    parser.add_argument(
        "--runtime-dir",
        default=None,
        help=argparse.SUPPRESS,
    )
    return parser


# CLI 主入口
def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    _configure_console_utf8()
    frozen = getattr(sys, "frozen", False)
    args = _build_parser().parse_args(argv)
    runtime_dir = (
        Path(args.runtime_dir).expanduser().resolve()
        if args.runtime_dir
        else _resolve_runtime_dir()
    )
    os.chdir(runtime_dir)
    interactive_frozen = frozen and not args.no_pause and _is_interactive_tty()

    try:
        from app.core.config import settings
        from app.core.win_shutdown import register_shutdown_hook

        tunnel_marker, tunnel_log = resolve_runtime_paths(
            settings.data_path, marker_name="bridge.pid", log_name="tunnel.log"
        )
        suite_marker, suite_log = resolve_runtime_paths(
            settings.data_path, marker_name="suite.pid", log_name="suite.log"
        )

        if args.status:
            return _handle_status(settings, tunnel_marker, tunnel_log, suite_marker, suite_log)

        if args.stop:
            return _handle_stop(settings, tunnel_marker, suite_marker, stop_all=args.all)

        if args.tunnel_serve:
            return _run_tunnel_server(
                settings, runtime_dir, tunnel_marker, tunnel_log, mode="tunnel-serve"
            )

        if args.tunnel_only:
            existing_t = _find_role_instance(tunnel_marker, "tunnel")
            if existing_t is not None:
                print(_format_existing_notice(existing_t, settings, role="tunnel"))
                return 0
            prepare_cdp_mode(settings, runtime_dir)
            shadow_exe = _prepare_tunnel_shadow_executable(runtime_dir, frozen=frozen)
            ready_t = _spawn_background_server(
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
            _print_banner(
                settings,
                runtime_dir,
                pid=ready_t.pid if ready_t else os.getpid(),
                background=True,
                log_path=tunnel_log,
            )
            return 0

        if args.serve:
            register_shutdown_hook(
                lambda: _post_tabs_cleanup(
                    settings.host,
                    settings.port,
                    namespaces=["gemini", "boss", "taobao"],
                    api_token=getattr(settings, "api_token", None),
                )
            )
            return _run_suite_server(
                settings,
                runtime_dir,
                suite_marker,
                suite_log,
                tunnel_marker,
                tunnel_log,
                mode="serve",
                frozen=frozen,
            )

        if args.foreground:
            register_shutdown_hook(
                lambda: _post_tabs_cleanup(
                    settings.host,
                    settings.port,
                    namespaces=["gemini", "boss", "taobao"],
                    api_token=getattr(settings, "api_token", None),
                )
            )
            return _run_suite_server(
                settings,
                runtime_dir,
                suite_marker,
                suite_log,
                tunnel_marker,
                tunnel_log,
                mode="foreground",
                frozen=frozen,
            )

        # 默认双击启动：先查 19100 中枢，再复用或拉起 19000 持久隧道，最后拉起 19100 中枢
        existing_suite = _find_role_instance(suite_marker, "suite")
        if existing_suite is not None:
            print(_format_existing_notice(existing_suite, settings, role="suite"))
            return 0

        if _is_tcp_listening(settings.suite_host, settings.suite_port):
            raise RuntimeError(
                f"端口 {settings.suite_host}:{settings.suite_port} 已被其他程序占用，"
                "请检查或修改 .env 中的 CDP_SUITE_PORT 后重试。"
            )

        _ensure_persistent_tunnel_running(
            settings,
            runtime_dir,
            tunnel_marker,
            tunnel_log,
            frozen=frozen,
        )

        ready_suite = _spawn_background_server(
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
        _print_suite_banner(
            settings,
            runtime_dir,
            pid=ready_suite.pid if ready_suite else os.getpid(),
            background=True,
            log_path=suite_log,
        )
        return 0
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


if __name__ == "__main__":
    raise SystemExit(main())
