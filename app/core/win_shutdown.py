# Windows 控制台关闭钩子与 atexit 幂等清理封装。
# 用于在窗口被关闭（CTRL_CLOSE_EVENT）、注销/关机或正常退出前，
# 同步触发自建标签页清理，避免强关终端时将托管标签页遗留在用户 Chrome 中。

from __future__ import annotations

import atexit
import ctypes
import ctypes.wintypes as wintypes
import sys
import threading
from collections.abc import Callable
from contextlib import suppress

_CTRL_C_EVENT = 0
_CTRL_BREAK_EVENT = 1
_CTRL_CLOSE_EVENT = 2
_CTRL_LOGOFF_EVENT = 5
_CTRL_SHUTDOWN_EVENT = 6

# 模块级强引用保存 ctypes 回调，防止被 Python GC 回收导致关闭控制台时崩溃
_CONSOLE_HANDLER_REF: object | None = None
_LOCK = threading.Lock()
_CALLBACKS: list[Callable[[], None]] = []
_ATEIXT_REGISTERED = False


# 执行全部已注册的幂等退出清理回调
def run_shutdown_callbacks() -> None:
    with _LOCK:
        callbacks = list(_CALLBACKS)
    for cb in callbacks:
        with suppress(Exception):
            cb()


# 注册退出清理回调（同时绑定 atexit 与 Windows SetConsoleCtrlHandler）
def register_shutdown_hook(callback: Callable[[], None]) -> None:
    global _CONSOLE_HANDLER_REF, _ATEIXT_REGISTERED

    with _LOCK:
        if callback not in _CALLBACKS:
            _CALLBACKS.append(callback)
        if not _ATEIXT_REGISTERED:
            atexit.register(run_shutdown_callbacks)
            _ATEIXT_REGISTERED = True

        if sys.platform == "win32" and _CONSOLE_HANDLER_REF is None:
            handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            # Win32 控制台退出/关机事件回调函数，触发已注册的清理钩子
            @handler_type
            def _ctrl_handler(ctrl_type: int) -> bool:
                if ctrl_type in (
                    _CTRL_C_EVENT,
                    _CTRL_BREAK_EVENT,
                    _CTRL_CLOSE_EVENT,
                    _CTRL_LOGOFF_EVENT,
                    _CTRL_SHUTDOWN_EVENT,
                ):
                    run_shutdown_callbacks()
                # 返回 False 交给系统继续默认退出流程
                return False

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            if kernel32.SetConsoleCtrlHandler(_ctrl_handler, True):
                _CONSOLE_HANDLER_REF = _ctrl_handler
