# -*- coding: utf-8 -*-
"""无锁进程实例标记模块：结合 PID 元数据校验与 Win32 进程枚举防止重复启动。

核心策略（不依赖文件锁/互斥锁）：
1. 标记文件（.runtime/cdp-daemon.pid）：记录 pid、ppid、create_time（GetProcessTimes）、
   exe、host/port、cdp_mode 与 log_file；通过存活与创建时间校验防范 PID 复用与死残留。
2. 系统进程枚举（Win32 CreateToolhelp32Snapshot + QueryFullProcessImageNameW +
   NtQueryInformationProcess 命令行）：即使标记文件缺失，也能发现运行中的同服务实例。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259
TH32CS_SNAPPROCESS = 0x00000002
MAX_PATH_BUF = 32768
PROCESS_COMMAND_LINE_INFORMATION = 60
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004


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


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ushort),
        ("MaximumLength", ctypes.c_ushort),
        ("Buffer", wintypes.LPWSTR),
    ]


def resolve_runtime_paths(project_root: str | Path) -> tuple[Path, Path]:
    """返回 (.runtime/cdp-daemon.pid, .runtime/cdp-daemon.log)。"""
    runtime_dir = Path(
        os.environ.get("TAOBAO_SEARCH_RUNTIME_DIR") or (Path(project_root).resolve() / ".runtime")
    ).resolve()
    return runtime_dir / "cdp-daemon.pid", runtime_dir / "cdp-daemon.log"


def _norm_path(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def is_process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def get_process_create_time(pid: int) -> int | None:
    if pid <= 0 or sys.platform != "win32":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if not kernel32.GetProcessTimes(
            handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)
        ):
            return None
        return (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


def get_process_exe(pid: int) -> str | None:
    if pid <= 0 or sys.platform != "win32":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(MAX_PATH_BUF)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        kernel32.CloseHandle(handle)


def get_process_cmdline(pid: int) -> str | None:
    if pid <= 0 or sys.platform != "win32":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        buf_size = 4096
        for _ in range(3):
            buf = ctypes.create_string_buffer(buf_size)
            ret_len = wintypes.ULONG()
            status = ntdll.NtQueryInformationProcess(
                handle,
                PROCESS_COMMAND_LINE_INFORMATION,
                buf,
                buf_size,
                ctypes.byref(ret_len),
            )
            status_u32 = status & 0xFFFFFFFF
            if status_u32 == 0:
                ustr = _UNICODE_STRING.from_buffer_copy(buf)
                if not ustr.Buffer or ustr.Length == 0:
                    return ""
                return ctypes.wstring_at(ustr.Buffer, ustr.Length // 2)
            if status_u32 == STATUS_INFO_LENGTH_MISMATCH and ret_len.value > buf_size:
                buf_size = ret_len.value + 64
                continue
            return None
        return None
    finally:
        kernel32.CloseHandle(handle)


def list_os_processes() -> list[tuple[int, int, str]]:
    if sys.platform != "win32":
        return []
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (-1, 0, ctypes.c_void_p(-1).value):
        return []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return []
        result: list[tuple[int, int, str]] = []
        while True:
            result.append(
                (int(entry.th32ProcessID), int(entry.th32ParentProcessID), entry.szExeFile)
            )
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
        return result
    finally:
        kernel32.CloseHandle(snap)


def terminate_process(pid: int, timeout: float = 5.0) -> bool:
    if pid <= 0 or not is_process_alive(pid):
        return True
    if sys.platform != "win32":
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return not is_process_alive(pid)
    else:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, pid)
        if not handle:
            return not is_process_alive(pid)
        try:
            kernel32.TerminateProcess(handle, 1)
            kernel32.WaitForSingleObject(handle, int(max(timeout, 0.1) * 1000))
        finally:
            kernel32.CloseHandle(handle)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_process_alive(pid):
            return True
        time.sleep(0.1)
    return not is_process_alive(pid)


def write_pid_marker(
    marker_path: Path,
    *,
    mode: str,
    host: str,
    port: int,
    log_file: Path,
    cdp_mode: str | None = None,
) -> None:
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    payload = {
        "pid": pid,
        "ppid": os.getppid(),
        "create_time": get_process_create_time(pid),
        "exe": get_process_exe(pid) or str(Path(sys.executable).resolve()),
        "mode": mode,
        "cdp_mode": cdp_mode,
        "host": host,
        "port": port,
        "log_file": str(log_file.resolve()),
        "started_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    }
    tmp_path = marker_path.with_suffix(".pid.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(marker_path)


def remove_pid_marker(marker_path: Path, *, expected_pid: int | None = None) -> None:
    if not marker_path.is_file():
        return
    if expected_pid is not None:
        try:
            data = json.loads(marker_path.read_text(encoding="utf-8"))
            if int(data.get("pid", -1)) != expected_pid:
                return
        except Exception:
            pass
    try:
        marker_path.unlink(missing_ok=True)
    except OSError:
        pass


def read_valid_pid_marker(
    marker_path: Path,
    *,
    exclude_pids: set[int] | None = None,
) -> RunningInstance | None:
    if not marker_path.is_file():
        return None
    try:
        data = json.loads(marker_path.read_text(encoding="utf-8"))
        pid = int(data["pid"])
    except Exception:
        remove_pid_marker(marker_path)
        return None

    excluded = exclude_pids if exclude_pids is not None else {os.getpid()}
    if pid in excluded:
        return None

    if not is_process_alive(pid):
        remove_pid_marker(marker_path)
        return None

    recorded_ct = data.get("create_time")
    if recorded_ct is not None:
        actual_ct = get_process_create_time(pid)
        if actual_ct is not None and int(recorded_ct) != actual_ct:
            remove_pid_marker(marker_path)
            return None

    recorded_exe = data.get("exe")
    if recorded_exe:
        actual_exe = get_process_exe(pid)
        if actual_exe is not None and _norm_path(actual_exe) != _norm_path(recorded_exe):
            remove_pid_marker(marker_path)
            return None

    return RunningInstance(
        pid=pid,
        source="pid_file",
        ppid=int(data["ppid"]) if data.get("ppid") is not None else None,
        exe=recorded_exe,
        host=data.get("host"),
        port=int(data["port"]) if data.get("port") is not None else None,
        log_file=data.get("log_file"),
        started_at=data.get("started_at"),
        mode=data.get("mode"),
        cdp_mode=data.get("cdp_mode"),
    )


def _is_control_cli_cmdline(cmdline: str | None) -> bool:
    if not cmdline:
        return False
    tokens = cmdline.lower().split()
    return any(tok in {"--status", "--stop", "-h", "--help"} for tok in tokens)


def _is_matching_daemon_cmdline(cmdline: str | None) -> bool:
    if not cmdline:
        return False
    lower = cmdline.lower()
    if _is_control_cli_cmdline(lower):
        return False
    if any(skip in lower for skip in ("pytest", "unittest", "ruff", "py_compile")):
        return False
    if re.search(r"(^|\s)-c(\s|$)", lower):
        return False
    return (
        "cdp_daemon.py" in lower
        or "tools.cdp_daemon" in lower
    )


def find_running_by_process_scan(*, exclude_pids: set[int]) -> list[RunningInstance]:
    matches: list[RunningInstance] = []
    for pid, ppid, exe_name in list_os_processes():
        if pid in exclude_pids:
            continue
        if exe_name.lower() not in {"python.exe", "pythonw.exe", "python"}:
            continue
        cmdline = get_process_cmdline(pid)
        if not _is_matching_daemon_cmdline(cmdline):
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
    # 若同时命中父子 shim 链（如 Windows venv shim -> 真实 python.exe），优先返回真实子 worker 进程
    parent_pids = {item.ppid for item in matches if item.ppid is not None}
    matches.sort(key=lambda item: (item.pid in parent_pids, item.pid))
    return matches


def collect_self_process_chain() -> set[int]:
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
        if p_name.lower() not in {"python.exe", "pythonw.exe", "python"}:
            break
        if not _is_matching_daemon_cmdline(get_process_cmdline(ppid)):
            break
        chain.add(ppid)
        cur = ppid
    return chain


def find_existing_instance(
    marker_path: Path,
    *,
    exclude_pids: set[int] | None = None,
) -> RunningInstance | None:
    excluded = exclude_pids if exclude_pids is not None else collect_self_process_chain()
    by_marker = read_valid_pid_marker(marker_path, exclude_pids=excluded)
    if by_marker is not None:
        return by_marker
    scanned = find_running_by_process_scan(exclude_pids=excluded)
    return scanned[0] if scanned else None


def find_all_running_instances(
    marker_path: Path,
    *,
    exclude_pids: set[int] | None = None,
) -> list[RunningInstance]:
    excluded = exclude_pids if exclude_pids is not None else collect_self_process_chain()
    results: list[RunningInstance] = []
    seen: set[int] = set()

    by_marker = read_valid_pid_marker(marker_path, exclude_pids=excluded)
    if by_marker is not None:
        results.append(by_marker)
        seen.add(by_marker.pid)

    for item in find_running_by_process_scan(exclude_pids=excluded):
        if item.pid not in seen:
            results.append(item)
            seen.add(item.pid)
    return results
