# 三合一能力中枢（19100）集成测试：
# 覆盖：
# - 21 个统一 MCP 工具注册与路由挂载（Gemini / BOSS / 淘宝 / 调试）
# - 聚合健康检查 /api/v1/health 与三业务路由 /api/v1/{gemini,boss,taobao}/*
# - 双进程启停边界：默认 --stop 只停 19100 能力中枢，保留 19000 持久隧道常驻

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app import launcher
from app.client.tunnel_client import TunnelClient
from app.core.config import Settings, settings
from app.core.instance_marker import RunningInstance
from app.modules.taobao.cli_service import TaobaoCliService
from app.suite_main import create_suite_app
from app.suite_mcp import SUITE_TOOL_NAMES


# 验证三合一中枢完整装配 Gemini / BOSS / 淘宝 / Debug 服务与全部 21 个 MCP 工具
async def test_suite_hub_lifespan_routes_and_21_mcp_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "api_token", None)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "gemini_db_path", str(tmp_path / "data" / "gemini.db"))

    tunnel_calls: list[tuple[str, str]] = []

    def _tunnel_handler(request: httpx.Request) -> httpx.Response:
        tunnel_calls.append((request.method, request.url.path))
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        if request.url.path == "/api/v1/health":
            return httpx.Response(200, json={"status": "ok", "cdp_connected": True})
        if request.url.path == "/compat/taobao/health":
            return httpx.Response(200, json={"ok": True, "ws_connected": True})
        if request.url.path == "/api/v1/debug":
            return httpx.Response(
                200,
                json={"service": "chrome-cdp-tunnel", "cdp_connected": True, "namespaces": {}},
            )
        if request.url.path == "/api/v1/tabs/ensure":
            return httpx.Response(
                200,
                json={
                    "namespace": body.get("namespace"),
                    "session_key": body.get("session_key"),
                    "url": body.get("url") or "https://www.zhipin.com/",
                },
            )
        if request.url.path == "/api/v1/page/cookies":
            return httpx.Response(
                200,
                json={
                    "cookies": [
                        {"name": "wt2", "value": "ok"},
                        {"name": "__zp_stoken__", "value": "tok"},
                    ]
                },
            )
        if request.url.path == "/api/v1/page/interact":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://www.zhipin.com/web/geek/jobs",
                    "results": [{"step": 0, "type": "bring_to_front"}],
                    "captured_responses": [
                        {
                            "url": "https://www.zhipin.com/wapi/zpgeek/search/joblist.json",
                            "status": 200,
                            "json": {
                                "code": 0,
                                "zpData": {"jobList": [], "totalCount": 0, "hasMore": False},
                            },
                        }
                    ],
                },
            )
        if request.url.path == "/api/v1/page/eval":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://www.zhipin.com/",
                    "result": {
                        "code": 0,
                        "zpData": {"jobList": [], "totalCount": 0, "hasMore": False},
                    },
                },
            )
        if request.url.path == "/api/v1/tabs/refresh":
            return httpx.Response(200, json={"ok": True, "closed_tabs": 1})
        return httpx.Response(200, json={"ok": True})

    mock_http = httpx.AsyncClient(
        base_url="http://127.0.0.1:19000",
        transport=httpx.MockTransport(_tunnel_handler),
    )
    tunnel_client = TunnelClient("http://127.0.0.1:19000", http_client=mock_http)

    cli_dir = tmp_path / "taobao_cli"
    (cli_dir / "bin").mkdir(parents=True)
    (cli_dir / "bin" / "taobao.js").write_text("// stub", encoding="utf-8")

    class _StubTaobaoCliService(TaobaoCliService):
        async def run_cli(self, *args: str, timeout_s: float | None = None) -> dict[str, Any]:
            return {"ok": True, "operation": args[0], "data": {"args": list(args)}}

    taobao_svc = _StubTaobaoCliService(
        tunnel_url="http://127.0.0.1:19000",
        tunnel_client=tunnel_client,
        cli_dir=cli_dir,
        runtime_dir=tmp_path / "data" / "taobao_runtime",
        node_bin="node",
    )

    app = create_suite_app(
        enable_services=True,
        tunnel_client_override=tunnel_client,
        taobao_cli_service_override=taobao_svc,
    )
    async with app.router.lifespan_context(app):
        tools = await app.state.mcp.list_tools()
        assert {t.name for t in tools} == set(SUITE_TOOL_NAMES)
        assert len(SUITE_TOOL_NAMES) == 22

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19100") as client:
            h = (await client.get("/api/v1/health")).json()
            assert h["service"] == "chrome-cdp-suite"
            assert h["cdp_connected"] is True
            assert h["capabilities"]["gemini"]["ready"] is True
            assert h["capabilities"]["boss"]["logged_in"] is True
            assert h["capabilities"]["taobao"]["ok"] is True

            dbg = (await client.get("/api/v1/debug")).json()
            assert dbg["service"] == "chrome-cdp-tunnel"

            tb = (
                await client.post("/api/v1/taobao/search", json={"keyword": "电阻", "limit": 5})
            ).json()
            assert tb["ok"] is True and tb["operation"] == "search"

            boss_res = (
                await client.post("/api/v1/boss/jobs/search", json={"keyword": "Python"})
            ).json()
            assert boss_res["total"] == 0

            sess = (await client.get("/api/v1/gemini/sessions")).json()
            assert sess["ok"] is True

    # 关闭中枢时清理了 gemini / boss 命名空间页签，但绝不调用 19000 关闭接口
    assert ("POST", "/api/v1/tabs/refresh") in tunnel_calls
    assert all("/shutdown" not in path for _, path in tunnel_calls)
    await mock_http.aclose()


# 验证默认 --stop 只停止 19100 中枢而保留 19000 隧道；--stop --all 才连底座一起停止
def test_dual_process_stop_preserves_tunnel_unless_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Settings(_env_file=None, data_dir=str(tmp_path / "data"))
    tunnel_marker = tmp_path / "data" / "bridge.pid"
    suite_marker = tmp_path / "data" / "suite.pid"

    killed: list[int] = []
    cleaned: list[tuple[str, int]] = []

    def _fake_find_all(marker_path: Path, role: str | None = None):
        if marker_path == suite_marker:
            return [RunningInstance(pid=3001, source="pid_file", host="127.0.0.1", port=19100)]
        return [RunningInstance(pid=2001, source="pid_file", host="127.0.0.1", port=19000)]

    monkeypatch.setattr(launcher, "find_all_running_instances", _fake_find_all)
    monkeypatch.setattr(
        launcher,
        "find_existing_instance",
        lambda _m, **_k: RunningInstance(pid=2001, source="pid_file"),
    )
    monkeypatch.setattr(launcher, "is_process_alive", lambda pid: pid not in killed)
    monkeypatch.setattr(
        launcher,
        "terminate_process",
        lambda pid, timeout=5.0: killed.append(pid) or True,
    )
    monkeypatch.setattr(launcher, "_post_compat_cleanup", lambda h, p: cleaned.append((h, p)))

    rc1 = launcher._handle_stop(cfg, tunnel_marker, suite_marker, stop_all=False)
    assert rc1 == 0
    assert killed == [3001]
    assert cleaned == [("127.0.0.1", 19000)]

    killed.clear()
    rc2 = launcher._handle_stop(cfg, tunnel_marker, suite_marker, stop_all=True)
    assert rc2 == 0
    assert killed == [3001, 2001]


# 验证启动器在 19000 已在线时直接复用、零二次拉起隧道
def test_ensure_persistent_tunnel_reuses_live_tunnel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = Settings(_env_file=None, data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(
        launcher,
        "_fetch_health_json",
        lambda _h, _p: {"status": "ok", "cdp_connected": True},
    )
    monkeypatch.setattr(
        launcher,
        "find_existing_instance",
        lambda _m, **_k: RunningInstance(pid=8888, source="pid_file", host="127.0.0.1", port=19000),
    )
    monkeypatch.setattr(
        launcher,
        "_spawn_background_server",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("19000 在线时不应重复拉起隧道")
        ),
    )
    inst = launcher._ensure_persistent_tunnel_running(
        cfg,
        tmp_path,
        tmp_path / "data" / "bridge.pid",
        tmp_path / "data" / "tunnel.log",
        frozen=False,
    )
    assert inst is not None and inst.pid == 8888
    assert "零二次 Chrome 弹窗" in capsys.readouterr().out


# 验证 Gemini 会话历史读取与关闭在 REST 路由与 MCP 工具中解包一致
async def test_gemini_session_history_and_close_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from app.modules.gemini.schemas import SessionActionResponse, SessionInfo

    monkeypatch.setattr(settings, "api_token", None)
    monkeypatch.setattr(settings, "data_dir", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "gemini_db_path", str(tmp_path / "data" / "gemini.db"))

    app = create_suite_app(enable_services=False)
    sample_info = SessionInfo(
        thread_id="t-1",
        url="https://gemini.google.com/app/t-1",
        topic="demo",
        reused=False,
    )
    stub_sess_svc = SimpleNamespace(
        create=lambda _req: _async_return(sample_info),
        attach=lambda _req: _async_return(sample_info),
        list_sessions=lambda **_k: _async_return({"sessions": [], "web_conversations": []}),
        get_history=lambda tid: _async_return(
            {
                "thread_id": tid,
                "url": "https://gemini.google.com/app/t-1",
                "topic": "demo",
                "turns": [{"index": 0, "role": "user", "text": "hi", "code_blocks": []}],
            }
        ),
        close=lambda tid: _async_return(
            SessionActionResponse(action="close", ok=True, thread_id=tid)
        ),
        cleanup_idle=lambda _m: _async_return(
            SessionActionResponse(action="cleanup", ok=True, cleaned=0)
        ),
    )
    app.state.gemini_session_service = stub_sess_svc
    app.state.mcp_services.gemini_session = stub_sess_svc

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19100") as client:
        hist = await client.get("/api/v1/gemini/sessions/t-1/history")
        assert hist.status_code == 200
        hdata = hist.json()
        assert hdata["turns"][0]["text"] == "hi"
        assert hdata["url"] == "https://gemini.google.com/app/t-1"

        closed = await client.delete("/api/v1/gemini/sessions/t-1")
        assert closed.status_code == 200
        assert closed.json()["ok"] is True

    def _payload(res: Any) -> dict[str, Any]:
        if hasattr(res, "structuredContent") and res.structuredContent is not None:
            return dict(res.structuredContent)
        if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
            return res[1]
        return json.loads(res.content[0].text)

    res_create = _payload(
        await app.state.mcp.call_tool("gemini_manage_session", {"action": "create"})
    )
    res_hist = _payload(
        await app.state.mcp.call_tool(
            "gemini_manage_session", {"action": "history", "thread_id": "t-1"}
        )
    )
    res_close = _payload(
        await app.state.mcp.call_tool(
            "gemini_manage_session", {"action": "close", "thread_id": "t-1"}
        )
    )
    assert res_create["thread_id"] == "t-1"
    assert res_hist["turns"][0]["text"] == "hi"
    assert res_close["ok"] is True


async def _async_return(value: Any) -> Any:
    return value
