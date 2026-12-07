# 覆盖问题 1、2、4 的离线单元测试：
# - #1 Windows 子进程无窗标志（无互斥 DETACHED_PROCESS + STARTUPINFO SW_HIDE + cli_service）
# - #2 退出清理自建页签与用户原页签隔离 + --stop 主动清理顺序
# - #4 19000 底座影子副本哈希复用、原子替换、runtime_dir 回溯与角色识别隔离

from __future__ import annotations

import asyncio
import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import launcher
from app.core.config import Settings
from app.core.instance_marker import (
    SHADOW_TUNNEL_EXE_NAME,
    RunningInstance,
    _frozen_candidate_paths,
    _matches_role,
)
from app.engine.tunnel_engine import TunnelEngine
from app.modules.taobao.cli_service import TaobaoCliService


# 验证 Windows 后台拉起子进程传了 CREATE_NO_WINDOW + SW_HIDE 且不包含互斥 DETACHED_PROCESS
def test_windows_background_flags_no_detached_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[dict] = []

    def _fake_popen(cmd, **kwargs):
        captured.append({"cmd": cmd, **kwargs})
        return SimpleNamespace(pid=4321, poll=lambda: None)

    monkeypatch.setattr(launcher.os, "name", "nt")
    monkeypatch.setattr(launcher.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(launcher.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(launcher.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, raising=False)
    monkeypatch.setattr(launcher.subprocess, "DETACHED_PROCESS", 0x00000008, raising=False)
    monkeypatch.setattr(launcher.subprocess, "STARTF_USESHOWWINDOW", 0x00000001, raising=False)
    monkeypatch.setattr(launcher.subprocess, "SW_HIDE", 0, raising=False)
    monkeypatch.setattr(
        launcher.subprocess,
        "STARTUPINFO",
        lambda: SimpleNamespace(dwFlags=0, wShowWindow=1),
        raising=False,
    )

    log_path = tmp_path / "logs" / "tunnel.log"
    log_path.parent.mkdir(parents=True)
    launcher._popen_detached_background(
        ["chrome-cdp-tunnel.exe", "--tunnel-serve"],
        runtime_dir=tmp_path,
        log_path=log_path,
    )

    assert len(captured) == 1
    flags = captured[0]["creationflags"]
    assert flags & 0x08000000  # CREATE_NO_WINDOW
    assert flags & 0x00000200  # CREATE_NEW_PROCESS_GROUP
    assert not (flags & 0x00000008)  # 严禁同时传入 DETACHED_PROCESS
    assert captured[0]["startupinfo"].wShowWindow == 0


# 验证淘宝 CLI 子进程在 Windows 下同样携带 CREATE_NO_WINDOW 与隐藏窗口设置
async def test_taobao_cli_windows_no_window_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli_dir = tmp_path / "taobao_cli"
    (cli_dir / "bin").mkdir(parents=True)
    (cli_dir / "bin" / "taobao.js").write_text("// stub", encoding="utf-8")

    captured: dict = {}

    class _FakeProc:
        returncode = 0

        async def communicate(self):
            return b'{"ok": true}', b""

    async def _fake_exec(*cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return _FakeProc()

    monkeypatch.setattr("app.modules.taobao.cli_service.os.name", "nt")
    monkeypatch.setattr("app.modules.taobao.cli_service.shutil.which", lambda _x: "node.exe")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001, raising=False)
    monkeypatch.setattr(subprocess, "SW_HIDE", 0, raising=False)
    monkeypatch.setattr(
        subprocess,
        "STARTUPINFO",
        lambda: SimpleNamespace(dwFlags=0, wShowWindow=1),
        raising=False,
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    svc = TaobaoCliService(
        cli_dir=cli_dir,
        runtime_dir=tmp_path / "runtime",
        node_bin="node.exe",
    )
    res = await svc.run_cli("health")
    assert res["ok"] is True
    assert captured["kwargs"]["creationflags"] & 0x08000000
    assert captured["kwargs"]["startupinfo"].wShowWindow == 0
    assert captured["kwargs"]["stdin"] == asyncio.subprocess.DEVNULL


# 验证 TunnelEngine.close_owned_tabs 仅关闭自建页签、绝不关闭用户原标签页且幂等
async def test_close_owned_tabs_preserves_user_tabs_and_is_idempotent() -> None:
    class _FakePage:
        def __init__(self, url: str) -> None:
            self.url = url
            self.closed = False
            self.close_calls = 0

        def is_closed(self) -> bool:
            return self.closed

        async def close(self) -> None:
            self.closed = True
            self.close_calls += 1

    user_page = _FakePage("https://example.com/user-tab")
    gem_page = _FakePage("https://gemini.google.com/app")
    boss_page = _FakePage("https://www.zhipin.com/")
    tb_page = _FakePage("https://www.taobao.com/")

    class _FakeCtx:
        def __init__(self) -> None:
            self.pages = [user_page, gem_page, boss_page, tb_page]

    ctx = _FakeCtx()

    engine = TunnelEngine(cfg=Settings(_env_file=None))
    engine._connected = True
    engine._browser = SimpleNamespace(is_connected=lambda: True, contexts=[ctx])

    from app.engine.namespaces import TabEntry

    engine.get_namespace("gemini").tabs["g1"] = TabEntry(
        session_key="g1",
        page=gem_page,
        origin="https://gemini.google.com",
        created_at=1.0,
        last_used_at=1.0,
    )
    engine.get_namespace("boss").tabs["b1"] = TabEntry(
        session_key="b1",
        page=boss_page,
        origin="https://www.zhipin.com",
        created_at=1.0,
        last_used_at=1.0,
    )
    engine.get_namespace("taobao").tabs["t1"] = TabEntry(
        session_key="t1",
        page=tb_page,
        origin="https://www.taobao.com",
        created_at=1.0,
        last_used_at=1.0,
    )

    res1 = await engine.close_owned_tabs(["gemini", "boss"])
    assert res1 == {"gemini": 1, "boss": 1}
    assert gem_page.closed is True and boss_page.closed is True
    assert tb_page.closed is False
    assert user_page.close_calls == 0

    # 幂等重复调用
    res_dup = await engine.close_owned_tabs(["gemini"])
    assert res_dup == {"gemini": 0}
    assert gem_page.close_calls == 1

    res2 = await engine.close_owned_tabs()
    assert res2["taobao"] == 1
    assert tb_page.closed is True
    assert user_page.close_calls == 0


# 验证 --stop 严格按「停 19100 -> POST /api/v1/tabs/cleanup -> (仅 --all 时) 停 19000」顺序执行
def test_handle_stop_calls_tabs_cleanup_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Settings(_env_file=None, data_dir=str(tmp_path / "data"))
    events: list[str] = []

    def _fake_find_all(marker_path: Path, role: str | None = None):
        if role == "suite":
            return [RunningInstance(pid=11, source="pid_file", port=19100)]
        return [RunningInstance(pid=22, source="pid_file", port=19000)]

    monkeypatch.setattr(launcher, "find_all_running_instances", _fake_find_all)
    monkeypatch.setattr(launcher, "is_process_alive", lambda _pid: True)
    monkeypatch.setattr(
        launcher,
        "terminate_process",
        lambda pid, timeout=5.0: events.append(f"kill:{pid}") or True,
    )
    monkeypatch.setattr(
        launcher,
        "_post_tabs_cleanup",
        lambda _h, _p, namespaces=None, api_token=None: events.append(f"cleanup:{namespaces}"),
    )
    monkeypatch.setattr(
        launcher,
        "_post_compat_cleanup",
        lambda _h, _p: events.append("compat_cleanup"),
    )
    monkeypatch.setattr(
        launcher,
        "find_existing_instance",
        lambda _m, **_k: RunningInstance(pid=22, source="pid_file"),
    )

    launcher._handle_stop(
        cfg,
        tmp_path / "data" / "bridge.pid",
        tmp_path / "data" / "suite.pid",
        stop_all=False,
    )
    assert events == [
        "kill:11",
        "cleanup:['gemini', 'boss', 'taobao']",
        "compat_cleanup",
    ]

    events.clear()
    launcher._handle_stop(
        cfg,
        tmp_path / "data" / "bridge.pid",
        tmp_path / "data" / "suite.pid",
        stop_all=True,
    )
    assert events == [
        "kill:11",
        "cleanup:None",
        "compat_cleanup",
        "kill:22",
    ]


# 验证底座影子副本的哈希比对、原子替换、runtime_dir 路径还原与角色识别隔离
def test_shadow_tunnel_copy_runtime_resolution_and_role_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_root = tmp_path / "suite_root"
    runtime_root.mkdir()
    main_exe = runtime_root / "chrome-cdp-tunnel.exe"
    main_exe.write_bytes(b"v1-binary-content")

    monkeypatch.setattr(launcher.sys, "executable", str(main_exe))
    shadow1 = launcher._prepare_tunnel_shadow_executable(runtime_root, frozen=True)
    assert shadow1 == runtime_root / "data" / "runtime" / SHADOW_TUNNEL_EXE_NAME
    assert shadow1.read_bytes() == b"v1-binary-content"

    # 哈希未变时不重新写入
    before_mtime = shadow1.stat().st_mtime_ns
    shadow2 = launcher._prepare_tunnel_shadow_executable(runtime_root, frozen=True)
    assert shadow2 == shadow1
    assert shadow2.stat().st_mtime_ns == before_mtime

    # 哈希变化时原子替换
    main_exe.write_bytes(b"v2-binary-content")
    shadow3 = launcher._prepare_tunnel_shadow_executable(runtime_root, frozen=True)
    assert hashlib.sha256(shadow3.read_bytes()).hexdigest() == hashlib.sha256(
        b"v2-binary-content"
    ).hexdigest()
    assert not shadow3.with_suffix(".exe.tmp").exists()

    # 验证从 data/runtime/cdp-tunnel-host.exe 启动时自动上溯两级到 runtime_root
    monkeypatch.setattr(launcher.sys, "frozen", True, raising=False)
    monkeypatch.setattr(launcher.sys, "executable", str(shadow3))
    monkeypatch.delenv("CDP_RUNTIME_DIR", raising=False)
    assert launcher._resolve_runtime_dir() == runtime_root.resolve()
    custom_dir = tmp_path / "custom"
    assert launcher._resolve_runtime_dir(str(custom_dir)) == custom_dir.resolve()

    # 验证 instance_marker 角色过滤：影子文件绝对只属于 tunnel，不被 suite 命中
    assert _matches_role(None, "tunnel", exe_name=SHADOW_TUNNEL_EXE_NAME) is True
    assert _matches_role("--serve", "suite", exe_name=SHADOW_TUNNEL_EXE_NAME) is False
    names, _ = _frozen_candidate_paths(main_exe)
    assert SHADOW_TUNNEL_EXE_NAME in names
