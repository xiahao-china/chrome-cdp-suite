# 后台子进程拉起、日志轮转与角色停止编排模块：
# 负责跨平台无黑框后台进程创建、端口就绪轮询、超时清理与 --stop / --stop --all 停机流程。

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from app.core.instance_marker import RunningInstance

# 后台日志轮转阈值（5 MiB）与等待服务端口就绪的最大超时秒数（预留 Chrome 首次授权弹窗等待）
_MAX_LOG_BYTES = 5 * 1024 * 1024
_BG_READY_TIMEOUT_SEC = 195.0


# 兼容单参 monkeypatch 的按角色查重包装函数（优先按 role 精确过滤 tunnel / suite）
def _find_role_instance(marker_path: Path, role: str) -> RunningInstance | None:
    import app.launcher as _pkg

    try:
        return _pkg.find_existing_instance(marker_path, role=role)
    except TypeError:
        return _pkg.find_existing_instance(marker_path)


# 兼容单参 monkeypatch 的按角色全量扫描包装函数（用于停止所有同名残留实例）
def _find_all_role_instances(marker_path: Path, role: str) -> list[RunningInstance]:
    import app.launcher as _pkg

    try:
        return _pkg.find_all_running_instances(marker_path, role=role)
    except TypeError:
        return _pkg.find_all_running_instances(marker_path)


# 当后台日志超过单文件上限（5 MiB）时滚动备份为 .log.1，防止日志无限膨胀
def _rotate_log_if_needed(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.is_file() and log_path.stat().st_size > _MAX_LOG_BYTES:
        backup = log_path.with_suffix(".log.1")
        try:
            backup.unlink(missing_ok=True)
            log_path.replace(backup)
        except OSError:
            pass


# 读取自指定字节偏移之后新增的日志尾部内容，用于在后台启动失败或超时时展示报错原因
def _read_new_log_tail(log_path: Path, offset: int, max_chars: int = 1200) -> str:
    if not log_path.is_file():
        return ""
    try:
        with log_path.open("rb") as fp:
            fp.seek(max(offset, 0))
            chunk = fp.read()
        text = chunk.decode("utf-8", errors="replace").strip()
        return text[-max_chars:] if len(text) > max_chars else text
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

    base_kwargs: dict[str, Any] = {
        "cwd": str(runtime_dir),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # Windows：组合无窗口 + 独立进程组 + 脱离 Job 对象，防止父控制台关闭时误杀后台守护进程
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
                # 部分受限 Job 环境不允许 BREAKAWAY，降级为无窗口 + 独立进程组重试
                return subprocess.Popen(
                    cmd,
                    stdout=log_fp,
                    stderr=subprocess.STDOUT,
                    creationflags=no_win | new_grp,
                    **base_kwargs,
                )
    # POSIX（macOS / Linux）：通过 start_new_session=True 脱离当前会话
    with log_path.open("ab") as log_fp:
        return subprocess.Popen(
            cmd,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            **base_kwargs,
        )


# 通用无窗口后台服务拉起函数（供 19000 隧道底座与 19100 三合一中枢共用）：
# 拉起子进程后持续轮询端口监听（以及可选的 cdp_connected 状态），失败或超时自动清理并回显日志
def _spawn_background_server(
    settings_obj: Any,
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
    import app.launcher as _pkg

    target_host = host or settings_obj.host
    target_port = port or settings_obj.port
    _rotate_log_if_needed(log_path)
    # 记录启动前的日志偏移量，便于出错时仅提取本次启动产生的新日志
    offset = log_path.stat().st_size if log_path.is_file() else 0

    exe = str(executable_override) if executable_override is not None else sys.executable
    tail_args = list(extra_args or [])
    # 打包态直接运行 exe + serve_flag；开发态通过 python -m app.launcher + serve_flag 启动
    cmd = (
        [exe, serve_flag, *tail_args]
        if frozen
        else [exe, "-m", "app.launcher", serve_flag, *tail_args]
    )
    if role == "tunnel":
        print("[cdp-tunnel] 正在后台启动持久化 CDP 隧道（首次如弹窗请在 Chrome 点一次「允许」）...")
    else:
        print("[cdp-suite] 正在后台启动三合一能力中枢 (Gemini + BOSS + 淘宝 + Debug)...")

    proc = _pkg._popen_detached_background(
        cmd, runtime_dir=runtime_dir, log_path=log_path, extra_env=extra_env
    )

    # 轮询等待目标端口就绪；若子进程提前异常退出则立即抛出并附带尾部日志
    deadline = time.monotonic() + _BG_READY_TIMEOUT_SEC
    while time.monotonic() < deadline:
        if _pkg._is_tcp_listening(target_host, target_port):
            if require_cdp_connected:
                health = _pkg._fetch_health_json(target_host, target_port)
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
            _pkg.remove_pid_marker(marker_path, expected_pid=proc.pid)
            msg = f"后台进程启动失败（{role}, 退出码 {exit_code}）。"
            raise RuntimeError(f"{msg}\n{detail}" if detail else msg)
        time.sleep(0.25)

    # 等待超时：强停残留子进程并清理 PID 标记
    timed_out_marker = _find_role_instance(marker_path, role)
    if timed_out_marker is not None and timed_out_marker.pid != proc.pid:
        _pkg.terminate_process(timed_out_marker.pid, timeout=3.0)
    _pkg.terminate_process(proc.pid, timeout=3.0)
    _pkg.remove_pid_marker(marker_path)
    detail = _read_new_log_tail(log_path, offset)
    msg = f"等待后台进程就绪超时（{int(_BG_READY_TIMEOUT_SEC)}s）：{target_host}:{target_port}"
    raise TimeoutError(f"{msg}\n{detail}" if detail else msg)


# 停止指定角色的全部实例并移除对应 PID 标记（兼容 Windows venv shim 父子双进程清理）
def _stop_role_instances(marker_path: Path, role: str, label: str) -> list[int]:
    import app.launcher as _pkg

    instances = _find_all_role_instances(marker_path, role)
    if not instances:
        _pkg.remove_pid_marker(marker_path)
        return []

    stopped_pids: list[int] = []
    for inst in instances:
        if _pkg.is_process_alive(inst.pid) and _pkg.terminate_process(inst.pid, timeout=5.0):
            stopped_pids.append(inst.pid)
        # 若记录了 venv shim / PyInstaller 引导父进程 ppid，稍等其自然退出，未退则兜底终止
        if inst.ppid and inst.ppid not in stopped_pids and inst.source == "pid_file":
            wait_deadline = time.monotonic() + 1.5
            while time.monotonic() < wait_deadline and _pkg.is_process_alive(inst.ppid):
                time.sleep(0.1)
            if _pkg.is_process_alive(inst.ppid) and _pkg.terminate_process(inst.ppid, timeout=2.0):
                stopped_pids.append(inst.ppid)
    _pkg.remove_pid_marker(marker_path)
    if stopped_pids:
        print(f"[cdp-suite] 已停止 {label}（PID: {', '.join(map(str, stopped_pids))}）。")
    return stopped_pids


# 处理 --stop / --stop --all：
# 1. 先停 19100 业务中枢，并通过 HTTP 主动清理三大业务自建标签页
# 2. 若传 --all 则连同 19000 底座一并停止；否则保留 19000 常驻以便下次零弹窗秒连
def _handle_stop(
    settings_obj: Any,
    tunnel_marker: Path,
    suite_marker: Path,
    *,
    stop_all: bool = False,
) -> int:
    import app.launcher as _pkg

    stopped_suite = _stop_role_instances(suite_marker, "suite", "三合一能力中枢 (19100)")
    _pkg._post_tabs_cleanup(
        settings_obj.host,
        settings_obj.port,
        namespaces=None if stop_all else ["gemini", "boss", "taobao"],
        api_token=getattr(settings_obj, "api_token", None),
    )
    _pkg._post_compat_cleanup(settings_obj.host, settings_obj.port)

    if stop_all:
        stopped_tunnel = _stop_role_instances(
            tunnel_marker, "tunnel", "持久化 CDP 隧道底座 (19000)"
        )
        if not stopped_suite and not stopped_tunnel:
            print("[cdp-suite] 当前未检测到正在运行的任何服务实例。")
        return 0

    if not stopped_suite:
        print("[cdp-suite] 当前未检测到运行中的三合一能力中枢（19100）。")
    if _find_role_instance(tunnel_marker, "tunnel") is not None or _pkg._is_tcp_listening(
        settings_obj.host, settings_obj.port
    ):
        print(
            "[cdp-suite] 持久化 CDP 隧道底座 (19000) 已保持常驻运行；"
            "下次双击将直接通过隧道复用（如需连底座一起停止请加 --all）。"
        )
    return 0
