# 启动器单测：验证防重退出、--status、--stop 与 active_port/endpoint 自动切换逻辑

from __future__ import annotations

from pathlib import Path

import pytest

from app import launcher
from app.core.config import Settings
from app.core.instance_marker import RunningInstance


# 验证检测到已有隧道底座实例时，再次启动直接提示并退出码 0（不重复拉起）
def test_launcher_dedup_when_already_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = Settings(_env_file=None, data_dir=str(tmp_path / "data"))
    monkeypatch.setattr("app.core.config.settings", cfg)
    monkeypatch.setattr(launcher, "_resolve_runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(
        launcher,
        "find_existing_instance",
        lambda _p: RunningInstance(pid=12345, source="pid_file", host="127.0.0.1", port=19000),
    )

    spawned = False

    def _fail_spawn(*_a, **_kw):
        nonlocal spawned
        spawned = True

    monkeypatch.setattr(launcher, "_spawn_background_server", _fail_spawn)
    code = launcher.main(["--no-pause"])
    out = capsys.readouterr().out
    assert code == 0
    assert spawned is False
    assert "已在运行" in out
    assert "12345" in out


# 验证 --status 输出运行中状态与健康摘要
def test_launcher_status_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = Settings(_env_file=None, data_dir=str(tmp_path / "data"))
    monkeypatch.setattr("app.core.config.settings", cfg)
    monkeypatch.setattr(launcher, "_resolve_runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(
        launcher,
        "find_existing_instance",
        lambda _p: RunningInstance(pid=22222, source="pid_file", host="127.0.0.1", port=19000),
    )
    monkeypatch.setattr(
        launcher,
        "_fetch_health_json",
        lambda _h, _p: {"cdp_connected": True, "cdp_mode": "active_port", "uptime_s": 42},
    )

    code = launcher.main(["--status"])
    out = capsys.readouterr().out
    assert code == 0
    assert "22222" in out
    assert "connected=True" in out


# 验证 active_port 不可用且未显式锁定时自动回退 endpoint 模式
def test_prepare_cdp_mode_auto_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Settings(_env_file=None, cdp_mode="active_port", cdp_endpoint="http://127.0.0.1:9222")
    monkeypatch.delenv("CDP_MODE", raising=False)
    monkeypatch.delenv("CDP_TUNNEL_CDP_MODE", raising=False)
    monkeypatch.setattr(launcher, "_active_port_available", lambda _d: None)
    monkeypatch.setattr(launcher, "_is_http_cdp_ready", lambda _e: True)

    launcher.prepare_cdp_mode(cfg, tmp_path)
    assert cfg.cdp_mode == "endpoint"
