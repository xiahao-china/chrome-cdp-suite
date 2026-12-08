# 进程扫描与角色识别模块：区分开发态/冻结态与 tunnel/suite 角色，避免跨项目误杀。

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from app.core.process_win import (
    get_process_cmdline,
    get_process_exe,
    list_os_processes,
)

_PYTHON_EXE_NAMES = frozenset({"python.exe", "pythonw.exe", "python", "python3"})
SHADOW_TUNNEL_EXE_NAME = "cdp-tunnel-host.exe"
_SIBLING_SERVICES = ("gemini-web-bridge", "boss-zhipin-bridge", "taobao-script-search")


# 描述一个检测到的运行中服务实例元数据
@dataclass(slots=True)
class RunningInstance:
    pid: int
    source: str
    ppid: int | None = None
    exe: str | None = None
    cmdline: str | None = None
    host: str | None = None
    port: int | None = None
    log_file: str | None = None
    started_at: str | None = None
    mode: str | None = None
    cdp_mode: str | None = None
    exe_sha256: str | None = None


# 将路径解析并规范化为操作系统大小写一致的字符串
def norm_path(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


# 判断可执行路径或文件名是否为 Python 解释器
def is_python_exe(path_or_name: str | None) -> bool:
    if not path_or_name:
        return False
    name = re.split(r"[/\\]", path_or_name)[-1].lower()
    return name in _PYTHON_EXE_NAMES or name.startswith("python3.")


# 判断命令行是否属于 --status / --stop 等短命控制子命令
def _is_control_cli_cmdline(cmdline: str | None) -> bool:
    if not cmdline:
        return False
    tokens = cmdline.lower().split()
    return any(tok in {"--status", "--stop", "-h", "--help"} for tok in tokens)


# 判断开发态 Python 命令行是否匹配本隧道/中枢服务
def _is_matching_dev_cmdline(
    cmdline: str | None, *, service_hint: str = "chrome-cdp-tunnel"
) -> bool:
    if not cmdline:
        return False
    lower = cmdline.lower()
    if _is_control_cli_cmdline(lower):
        return False
    if any(skip in lower for skip in ("pytest", "unittest", "ruff")):
        return False
    if re.search(r"(^|\s)-c(\s|$)", lower):
        return False
    if any(sibling in lower for sibling in _SIBLING_SERVICES) and service_hint not in lower:
        return False
    return (
        "app.launcher" in lower
        or "app/launcher.py" in lower
        or "app\\launcher.py" in lower
        or "run_launcher.py" in lower
        or "app.tunnel.app:app" in lower
    )


# 校验进程命令行与可执行名是否匹配目标角色（tunnel / suite）
def _matches_role(cmdline: str | None, role: str | None, *, exe_name: str = "") -> bool:
    if role is None:
        return True
    tokens = (cmdline or "").lower().split()
    is_shadow = exe_name.lower() == SHADOW_TUNNEL_EXE_NAME
    is_tunnel = "--tunnel-serve" in tokens or is_shadow
    if role == "tunnel":
        return is_tunnel
    if role == "suite":
        return (not is_tunnel) and ("--serve" in tokens or "--foreground" in tokens)
    return True


# 收集打包态主程序与影子 exe 对应的候选路径与文件名集合
def _frozen_candidate_paths(current_exe: Path) -> tuple[set[str], set[str]]:
    resolved = current_exe.resolve()
    paths = {resolved}
    if resolved.name.lower() == SHADOW_TUNNEL_EXE_NAME:
        if len(resolved.parents) >= 3:
            paths.add((resolved.parents[2] / "chrome-cdp-tunnel.exe").resolve())
    else:
        paths.add((resolved.parent / "data" / "runtime" / SHADOW_TUNNEL_EXE_NAME).resolve())
    return {p.name.lower() for p in paths}, {norm_path(p) for p in paths}


# 通过枚举本机进程表扫描正在运行的本服务实例
def find_running_by_process_scan(
    *,
    frozen: bool,
    current_exe: Path,
    exclude_pids: set[int],
    role: str | None = None,
) -> list[RunningInstance]:
    allowed_names, allowed_norms = _frozen_candidate_paths(current_exe)
    matches: list[RunningInstance] = []

    for pid, ppid, exe_name in list_os_processes():
        if pid in exclude_pids:
            continue
        exe_lower = exe_name.lower()
        if frozen:
            if exe_lower not in allowed_names:
                continue
            actual_exe = get_process_exe(pid)
            if actual_exe and norm_path(actual_exe) not in allowed_norms:
                continue
            cmdline = get_process_cmdline(pid)
            if _is_control_cli_cmdline(cmdline) or not _matches_role(
                cmdline, role, exe_name=exe_name
            ):
                continue
            matches.append(
                RunningInstance(
                    pid=pid,
                    ppid=ppid,
                    exe=actual_exe or str(current_exe),
                    cmdline=cmdline,
                    source="process_scan",
                )
            )
        else:
            if not is_python_exe(exe_lower):
                continue
            cmdline = get_process_cmdline(pid)
            if not _is_matching_dev_cmdline(cmdline) or not _matches_role(
                cmdline, role, exe_name=exe_name
            ):
                continue
            actual_exe = get_process_exe(pid)
            matches.append(
                RunningInstance(
                    pid=pid,
                    ppid=ppid,
                    exe=actual_exe or exe_name,
                    cmdline=cmdline,
                    source="process_scan",
                )
            )

    return matches


# 收集当前进程及其父进程链 PID，防止查重或停机时误伤自身
def collect_self_process_chain(
    *,
    frozen: bool | None = None,
    current_exe: Path | None = None,
) -> set[int]:
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    exe_path = (current_exe or Path(sys.executable)).resolve()
    target_norm = norm_path(exe_path)
    target_name = exe_path.name.lower()

    chain: set[int] = {os.getpid(), os.getppid()}
    proc_map = {pid: (ppid, name) for pid, ppid, name in list_os_processes()}

    cur = os.getppid()
    for _ in range(8):
        info = proc_map.get(cur)
        if not info:
            break
        ppid, _ = info
        if ppid <= 0 or ppid in chain:
            break
        p_info = proc_map.get(ppid)
        if not p_info:
            break
        _, p_name = p_info
        if is_frozen:
            if p_name.lower() != target_name:
                break
            actual_exe = get_process_exe(ppid)
            if actual_exe and norm_path(actual_exe) != target_norm:
                break
        else:
            if not is_python_exe(p_name):
                break
            if not _is_matching_dev_cmdline(get_process_cmdline(ppid)):
                break
        chain.add(ppid)
        cur = ppid
    return chain
