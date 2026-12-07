# 无锁进程实例标记模块：结合 PID 元数据校验与系统进程枚举防止重复启动。
# 核心策略（不依赖文件锁/互斥锁）：
# 1. 标记文件（data/bridge.pid）与日志路径（data/tunnel.log）：记录 pid、ppid、进程创建时间、
#    可执行路径、监听 host/port 与日志路径；通过存活与创建时间校验防范 PID 复用
# 2. 系统进程枚举（Win32 CreateToolhelp32Snapshot + QueryFullProcessImageNameW +
#    NtQueryInformationProcess 命令行）：即使标记文件缺失，也能发现正在运行的同服务进程
# 3. Windows venv shim 识别：自动识别 `.venv\Scripts\python.exe` 与基础 `python.exe` 父子链，
#    并显式排除 gemini-web-bridge / boss-zhipin-bridge 同级服务，避免跨项目误判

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
from datetime import UTC, datetime
from pathlib import Path

# Win32 进程查询、终止与快照相关常量
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259
TH32CS_SNAPPROCESS = 0x00000002
MAX_PATH_BUF = 32768
PROCESS_COMMAND_LINE_INFORMATION = 60
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004

# 开发态 Python 可执行文件名集合
_PYTHON_EXE_NAMES = frozenset({"python.exe", "pythonw.exe", "python", "python3"})
# 冻结态 19000 底座影子副本可执行文件名
SHADOW_TUNNEL_EXE_NAME = "cdp-tunnel-host.exe"
# 同级热插拔客户端项目名集合（扫描开发态进程时显式排除，避免与本底座串台）
_SIBLING_SERVICES = ("gemini-web-bridge", "boss-zhipin-bridge", "taobao-script-search")


# 已发现的运行中隧道底座实例元数据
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


# Win32 FILETIME 结构体（64 位时间戳，高低 32 位拆分）
class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


# Win32 Toolhelp32 进程快照条目结构体（宽字符版本）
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


# Win32 NT 内核 UNICODE_STRING 结构体（用于解析命令行缓冲区）
class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ushort),
        ("MaximumLength", ctypes.c_ushort),
        ("Buffer", wintypes.LPWSTR),
    ]


# 根据数据目录推导运行时标记文件路径与后台日志路径
def resolve_runtime_paths(
    data_dir: str | Path,
    *,
    marker_name: str = "bridge.pid",
    log_name: str = "tunnel.log",
) -> tuple[Path, Path]:
    base = Path(data_dir).resolve()
    return base / marker_name, base / log_name


# 规范化路径大小写与符号链接，便于跨格式路径比较
def _norm_path(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


# 判断可执行路径是否属于 Python 解释器（兼容 Windows venv shim 与基础解释器）
def _is_python_exe(path_or_name: str | None) -> bool:
    if not path_or_name:
        return False
    name = re.split(r"[/\\]", path_or_name)[-1].lower()
    return name in _PYTHON_EXE_NAMES or name.startswith("python3.")


# 检查指定 PID 的进程是否仍在运行（Windows 使用 GetExitCodeProcess 判 STILL_ACTIVE）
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


# 获取 Windows 进程创建时间（FILETIME 64 位整数），用于识别 PID 复用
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


# 获取 Windows 进程完整可执行文件路径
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


# 通过 NtQueryInformationProcess 读取 Windows 进程完整命令行字符串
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


# 枚举系统当前存活进程，返回 (pid, ppid, exe_name) 列表（仅 Windows 实现）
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


# 结束指定进程并轮询等待其完全退出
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


# 原子写入当前进程的运行标记文件（先写临时文件再 replace）
def write_pid_marker(
    marker_path: Path,
    *,
    mode: str,
    host: str,
    port: int,
    log_file: Path,
    cdp_mode: str | None = None,
    exe_sha256: str | None = None,
) -> None:
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    payload = {
        "service": "chrome-cdp-tunnel",
        "pid": pid,
        "ppid": os.getppid(),
        "create_time": get_process_create_time(pid),
        "exe": str(Path(sys.executable).resolve()),
        "exe_sha256": exe_sha256,
        "mode": mode,
        "cdp_mode": cdp_mode,
        "host": host,
        "port": port,
        "log_file": str(log_file.resolve()),
        "started_at": datetime.now(UTC).astimezone().isoformat(timespec="seconds"),
    }
    tmp_path = marker_path.with_suffix(".pid.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(marker_path)


# 删除运行标记文件；指定 expected_pid 时仅在 PID 匹配时删除，避免误删新实例标记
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


# 校验标记文件有效性；若进程已死或 PID 已被复用，自动清理陈旧标记并返回 None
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

    # 比对进程创建时间，排除系统复用相同 PID 的无关进程
    recorded_ct = data.get("create_time")
    if recorded_ct is not None:
        actual_ct = get_process_create_time(pid)
        if actual_ct is not None and int(recorded_ct) != actual_ct:
            remove_pid_marker(marker_path)
            return None

    # 比对可执行路径；兼容 Windows venv shim（.venv\Scripts\python.exe 与基础 python.exe）
    recorded_exe = data.get("exe")
    if recorded_exe:
        actual_exe = get_process_exe(pid)
        if actual_exe is not None:
            same_path = _norm_path(actual_exe) == _norm_path(recorded_exe)
            both_python = _is_python_exe(actual_exe) and _is_python_exe(recorded_exe)
            if not same_path and not both_python:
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
        exe_sha256=data.get("exe_sha256"),
    )


# 判断命令行是否属于短生命周期的控制子命令（--status / --stop / --help）
def _is_control_cli_cmdline(cmdline: str | None) -> bool:
    if not cmdline:
        return False
    tokens = cmdline.lower().split()
    return any(tok in {"--status", "--stop", "-h", "--help"} for tok in tokens)


# 判断开发态 Python 进程命令行是否正在运行本隧道底座（排除测试、lint 与同级业务桥接服务）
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
        or "app.main:app" in lower
    )


# 按角色（tunnel / suite）过滤同一可执行文件衍生的不同后台进程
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


# 计算冻结态允许匹配的程序路径（包含主程序与 data/runtime/cdp-tunnel-host.exe 影子副本）
def _frozen_candidate_paths(current_exe: Path) -> tuple[set[str], set[str]]:
    resolved = current_exe.resolve()
    paths = {resolved}
    if resolved.name.lower() == SHADOW_TUNNEL_EXE_NAME:
        if len(resolved.parents) >= 3:
            paths.add((resolved.parents[2] / "chrome-cdp-tunnel.exe").resolve())
    else:
        paths.add((resolved.parent / "data" / "runtime" / SHADOW_TUNNEL_EXE_NAME).resolve())
    return {p.name.lower() for p in paths}, {_norm_path(p) for p in paths}


# 通过操作系统进程表扫描仍在运行的相同服务进程（兼容 frozen exe 与 Windows venv shim）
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
            if actual_exe and _norm_path(actual_exe) not in allowed_norms:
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
            if not _is_python_exe(exe_lower):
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


# 收集当前调用链上的自身与同程序祖先 PID（兼容 PyInstaller --onefile 与 Windows venv shim）
def collect_self_process_chain(
    *,
    frozen: bool | None = None,
    current_exe: Path | None = None,
) -> set[int]:
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    exe_path = (current_exe or Path(sys.executable)).resolve()
    target_norm = _norm_path(exe_path)
    target_name = exe_path.name.lower()

    chain: set[int] = {os.getpid(), os.getppid()}
    proc_map = {pid: (ppid, name) for pid, ppid, name in list_os_processes()}

    # 沿父进程链向上追溯最多 8 层，排除 PyInstaller 解压壳与 Windows venv shim 父进程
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
            if actual_exe and _norm_path(actual_exe) != target_norm:
                break
        else:
            if not _is_python_exe(p_name):
                break
            if not _is_matching_dev_cmdline(get_process_cmdline(ppid)):
                break
        chain.add(ppid)
        cur = ppid
    return chain


# 联合检查标记文件与系统进程表，返回正在运行的既有实例（无则返回 None）
def find_existing_instance(
    marker_path: Path,
    *,
    frozen: bool | None = None,
    current_exe: Path | None = None,
    exclude_pids: set[int] | None = None,
    role: str | None = None,
) -> RunningInstance | None:
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    exe_path = (current_exe or Path(sys.executable)).resolve()
    excluded = (
        exclude_pids
        if exclude_pids is not None
        else collect_self_process_chain(frozen=is_frozen, current_exe=exe_path)
    )

    by_marker = read_valid_pid_marker(marker_path, exclude_pids=excluded)
    if by_marker is not None:
        return by_marker

    scanned = find_running_by_process_scan(
        frozen=is_frozen,
        current_exe=exe_path,
        exclude_pids=excluded,
        role=role,
    )
    return scanned[0] if scanned else None


# 汇总标记文件与进程扫描结果并按 PID 去重，返回全部活跃实例（供 --stop 彻底清理）
def find_all_running_instances(
    marker_path: Path,
    *,
    frozen: bool | None = None,
    current_exe: Path | None = None,
    exclude_pids: set[int] | None = None,
    role: str | None = None,
) -> list[RunningInstance]:
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    exe_path = (current_exe or Path(sys.executable)).resolve()
    excluded = (
        exclude_pids
        if exclude_pids is not None
        else collect_self_process_chain(frozen=is_frozen, current_exe=exe_path)
    )

    results: list[RunningInstance] = []
    seen_pids: set[int] = set()

    by_marker = read_valid_pid_marker(marker_path, exclude_pids=excluded)
    if by_marker is not None:
        results.append(by_marker)
        seen_pids.add(by_marker.pid)

    for item in find_running_by_process_scan(
        frozen=is_frozen,
        current_exe=exe_path,
        exclude_pids=excluded,
        role=role,
    ):
        if item.pid not in seen_pids:
            results.append(item)
            seen_pids.add(item.pid)
    return results
