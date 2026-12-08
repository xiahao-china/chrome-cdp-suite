# 无锁进程实例标记模块：结合 PID 元数据校验与系统进程枚举防止重复启动
# （纯 Win32 原语委托 app.core.process_win，进程扫描委托 app.core.process_scan）。

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.core.process_scan import (
    SHADOW_TUNNEL_EXE_NAME,
    RunningInstance,
    _frozen_candidate_paths,
    _is_matching_dev_cmdline,
    _matches_role,
    collect_self_process_chain,
    find_running_by_process_scan,
    is_python_exe,
    norm_path,
)
from app.core.process_win import (
    get_process_cmdline,
    get_process_create_time,
    get_process_exe,
    is_process_alive,
    list_os_processes,
    terminate_process,
)


# 解析指定角色的 PID 标记文件路径与日志文件路径
def resolve_runtime_paths(
    data_dir: str | Path,
    *,
    marker_name: str = "bridge.pid",
    log_name: str = "tunnel.log",
) -> tuple[Path, Path]:
    base = Path(data_dir).resolve()
    return base / marker_name, base / log_name


# 原子写入当前运行进程的 PID 标记 JSON 文件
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


# 删除 PID 标记文件（指定 expected_pid 时仅在匹配时删除）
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


# 读取并校验 PID 标记文件，过滤已退出或属于自身的进程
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
        if actual_exe is not None:
            same_path = norm_path(actual_exe) == norm_path(recorded_exe)
            both_python = is_python_exe(actual_exe) and is_python_exe(recorded_exe)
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


# 查找当前正在运行的单个指定角色实例（优先 PID 文件，兜底进程扫描）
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


# 查找当前所有存活的指定角色实例列表（用于停机全清）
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


__all__ = [
    "SHADOW_TUNNEL_EXE_NAME",
    "RunningInstance",
    "_frozen_candidate_paths",
    "_is_matching_dev_cmdline",
    "_matches_role",
    "collect_self_process_chain",
    "find_all_running_instances",
    "find_existing_instance",
    "find_running_by_process_scan",
    "get_process_cmdline",
    "get_process_create_time",
    "get_process_exe",
    "is_process_alive",
    "list_os_processes",
    "read_valid_pid_marker",
    "remove_pid_marker",
    "resolve_runtime_paths",
    "terminate_process",
    "write_pid_marker",
]
