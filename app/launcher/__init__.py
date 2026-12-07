# 三合一统一启动与双进程生命周期管理子包 Facade（聚合重导出全部公共及测试 monkeypatch 目标）。

from __future__ import annotations

import os
import subprocess
import sys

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
from app.launcher.banner import _format_existing_notice, _print_banner, _print_suite_banner
from app.launcher.cli import _build_parser
from app.launcher.health import (
    _NO_PROXY_OPENER,
    _active_port_available,
    _connect_host,
    _fetch_health_json,
    _is_http_cdp_ready,
    _is_tcp_listening,
    _post_compat_cleanup,
    _post_tabs_cleanup,
    prepare_cdp_mode,
)
from app.launcher.orchestrator import _ensure_persistent_tunnel_running, main
from app.launcher.process import (
    _BG_READY_TIMEOUT_SEC,
    _MAX_LOG_BYTES,
    _find_all_role_instances,
    _find_role_instance,
    _handle_stop,
    _popen_detached_background,
    _read_new_log_tail,
    _rotate_log_if_needed,
    _spawn_background_server,
    _stop_role_instances,
)
from app.launcher.servers import _handle_status, _run_suite_server, _run_tunnel_server
from app.launcher.shadow import (
    _compute_file_sha256,
    _configure_console_utf8,
    _has_explicit_cdp_mode,
    _is_interactive_tty,
    _prepare_tunnel_shadow_executable,
    _resolve_runtime_dir,
)

__all__ = [
    "SHADOW_TUNNEL_EXE_NAME",
    "RunningInstance",
    "_BG_READY_TIMEOUT_SEC",
    "_MAX_LOG_BYTES",
    "_NO_PROXY_OPENER",
    "_active_port_available",
    "_build_parser",
    "_compute_file_sha256",
    "_configure_console_utf8",
    "_connect_host",
    "_ensure_persistent_tunnel_running",
    "_fetch_health_json",
    "_find_all_role_instances",
    "_find_role_instance",
    "_format_existing_notice",
    "_handle_status",
    "_handle_stop",
    "_has_explicit_cdp_mode",
    "_is_http_cdp_ready",
    "_is_interactive_tty",
    "_is_tcp_listening",
    "_popen_detached_background",
    "_post_compat_cleanup",
    "_post_tabs_cleanup",
    "_prepare_tunnel_shadow_executable",
    "_print_banner",
    "_print_suite_banner",
    "_read_new_log_tail",
    "_resolve_runtime_dir",
    "_rotate_log_if_needed",
    "_run_suite_server",
    "_run_tunnel_server",
    "_spawn_background_server",
    "_stop_role_instances",
    "find_all_running_instances",
    "find_existing_instance",
    "is_process_alive",
    "main",
    "os",
    "prepare_cdp_mode",
    "remove_pid_marker",
    "resolve_runtime_paths",
    "subprocess",
    "sys",
    "terminate_process",
    "write_pid_marker",
]
