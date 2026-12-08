# Win32 底层进程查询、命令行读取与安全终止工具（Windows Toolhelp32 + NT 内核查询）。

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import signal
import sys
import time

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259
TH32CS_SNAPPROCESS = 0x00000002
MAX_PATH_BUF = 32768
PROCESS_COMMAND_LINE_INFORMATION = 60
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004


# Win32 FILETIME 结构体，用于读取进程创建时间
class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


# Win32 PROCESSENTRY32W 结构体，用于进程快照枚举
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


# Win32 UNICODE_STRING 结构体，用于解析 PEB 命令行
class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ushort),
        ("MaximumLength", ctypes.c_ushort),
        ("Buffer", wintypes.LPWSTR),
    ]


# 检查指定 PID 的进程是否仍在运行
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


# 枚举系统当前存活进程，返回 (pid, ppid, exe_name) 列表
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
