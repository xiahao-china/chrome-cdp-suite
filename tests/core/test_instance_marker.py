# 无锁防重实例标记单测：验证 bridge.pid / tunnel.log 路径、PID 校验与跨项目进程隔离

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.core.instance_marker import (
    _is_matching_dev_cmdline,
    read_valid_pid_marker,
    remove_pid_marker,
    resolve_runtime_paths,
    write_pid_marker,
)


# 验证运行时标记与日志路径严格对齐 data/bridge.pid 与 data/tunnel.log
def test_runtime_paths(tmp_path: Path) -> None:
    marker, log_path = resolve_runtime_paths(tmp_path / "data")
    assert marker.name == "bridge.pid"
    assert log_path.name == "tunnel.log"


# 验证写入、读取有效标记与自动清理陈旧失效标记
def test_write_and_read_pid_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker, log_path = resolve_runtime_paths(tmp_path / "data")
    write_pid_marker(
        marker,
        mode="serve",
        host="127.0.0.1",
        port=19000,
        log_file=log_path,
        cdp_mode="active_port",
    )
    assert marker.is_file()
    raw = json.loads(marker.read_text(encoding="utf-8"))
    assert raw["service"] == "chrome-cdp-tunnel"
    assert raw["port"] == 19000

    # 排除当前 PID 时返回 None（避免自己误判自己为冲突实例）
    assert read_valid_pid_marker(marker, exclude_pids={os.getpid()}) is None
    # 不排除当前 PID 时可读回存活实例
    inst = read_valid_pid_marker(marker, exclude_pids=set())
    assert inst is not None
    assert inst.pid == os.getpid()
    assert inst.port == 19000

    # 若标记指向已死亡 PID，自动清理陈旧文件
    monkeypatch.setattr("app.core.instance_marker.is_process_alive", lambda _pid: False)
    assert read_valid_pid_marker(marker, exclude_pids=set()) is None
    assert not marker.exists()


# 验证 expected_pid 不匹配时不误删新实例标记
def test_remove_pid_marker_checks_expected_pid(tmp_path: Path) -> None:
    marker, log_path = resolve_runtime_paths(tmp_path / "data")
    write_pid_marker(marker, mode="serve", host="127.0.0.1", port=19000, log_file=log_path)
    remove_pid_marker(marker, expected_pid=os.getpid() + 999)
    assert marker.exists()
    remove_pid_marker(marker, expected_pid=os.getpid())
    assert not marker.exists()


# 验证开发态命令行匹配会显式排除 gemini-web-bridge / boss-zhipin-bridge 等同级业务桥接服务
def test_dev_cmdline_excludes_sibling_bridges() -> None:
    assert _is_matching_dev_cmdline("python.exe -m app.launcher --serve") is True
    assert (
        _is_matching_dev_cmdline(
            "D:/AI热插拔skill/chrome-cdp-tunnel/.venv/Scripts/python.exe -m app.launcher"
        )
        is True
    )
    assert (
        _is_matching_dev_cmdline(
            "D:/AI热插拔skill/gemini-web-bridge/.venv/Scripts/python.exe -m app.launcher"
        )
        is False
    )
    assert (
        _is_matching_dev_cmdline(
            "D:/AI热插拔skill/boss-zhipin-bridge/.venv/Scripts/python.exe -m app.launcher"
        )
        is False
    )
    assert _is_matching_dev_cmdline("python.exe -m app.launcher --status") is False
    assert _is_matching_dev_cmdline("python.exe -m pytest -v") is False
