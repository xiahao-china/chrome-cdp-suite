# TunnelClient 轻量化异步 SDK 单测：覆盖复用在线底座、未启动自动拉起与原语调用

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.suite.client.tunnel_client import TunnelClient, TunnelClientError
from app.tunnel.app import create_app


# 验证 TunnelClient 通过本地 HTTP 复用在线底座并调用核心原语
async def test_tunnel_client_reuses_running_tunnel(
    fake_tunnel, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, _ = fake_tunnel
    monkeypatch.setattr(settings, "api_token", "sdk-token")

    app = create_app(enable_services=True, engine_override=engine, cold_start_sleep_s=0.0)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19000") as raw:
            client = TunnelClient(
                base_url="http://127.0.0.1:19000",
                token="sdk-token",
                http_client=raw,
            )
            assert await client.is_alive() is True
            status = await client.ensure_running()
            assert status["cdp_connected"] is True

            tab = await client.ensure_tab(namespace="gemini", session_key="sdk-1")
            assert tab["session_key"] == "sdk-1"

            ev = await client.eval(
                namespace="gemini",
                session_key="sdk-1",
                expression="() => 1",
            )
            assert ev["ok"] is True

            dbg = await client.debug_overview()
            assert dbg["service"] == "chrome-cdp-tunnel"


# 验证底座未运行时，auto_start=True 会自动拉起并等待 /api/v1/health 就绪
async def test_tunnel_client_auto_starts_when_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = {"n": 0}
    spawned_cmds: list[list[str]] = []

    class _DummyProc:
        pid = 99999

    def _fake_popen(cmd, **_kwargs):
        spawned_cmds.append(list(cmd))
        return _DummyProc()

    monkeypatch.setattr("app.suite.client.tunnel_client.subprocess.Popen", _fake_popen)

    client = TunnelClient(
        base_url="http://127.0.0.1:19000",
        auto_start=True,
        tunnel_command=["chrome-cdp-tunnel.exe", "--no-pause"],
        startup_timeout_s=5.0,
    )

    async def _fake_health():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise TunnelClientError("offline")
        return {"status": "ok", "cdp_connected": True}

    monkeypatch.setattr(client, "health", _fake_health)
    res = await client.ensure_running()
    assert res["cdp_connected"] is True
    assert spawned_cmds == [["chrome-cdp-tunnel.exe", "--no-pause"]]
    await client.aclose()
