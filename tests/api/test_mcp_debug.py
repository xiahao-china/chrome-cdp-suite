# 统一调试 MCP 入口单测：验证四个调试工具注册与执行、POST /mcp 无 307 重定向，以及 Bearer 防线

from __future__ import annotations

import json

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.tunnel.api.mcp import TOOL_NAMES
from app.tunnel.app import create_app


# 从 mcp 2.x call_tool 返回对象中提取结构化字典
def _extract_mcp_payload(res) -> dict:
    if hasattr(res, "structuredContent") and res.structuredContent is not None:
        return dict(res.structuredContent)
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
        return res[1]
    content = getattr(res, "content", res)
    if isinstance(content, list) and content:
        first = content[0]
        text = getattr(first, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"无法解析 MCP call_tool 返回结果: {res!r}")


# 验证 MCPServer 注册了全部 4 个统一调试工具并能正确调用
async def test_mcp_debug_tools_execution(fake_tunnel, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _, _ = fake_tunnel
    monkeypatch.setattr(settings, "api_token", None)

    app = create_app(enable_services=True, engine_override=engine, cold_start_sleep_s=0.0)
    async with app.router.lifespan_context(app):
        mcp_server = app.state.mcp
        tools = await mcp_server.list_tools()
        names = {t.name for t in tools}
        assert set(TOOL_NAMES).issubset(names)

        # 先在 gemini 建立一个标签页
        await engine.ensure_tab(namespace="gemini", session_key="mcp-demo")

        # 依次调用四个统一调试工具
        overview = _extract_mcp_payload(
            await mcp_server.call_tool("tunnel_debug_overview", {"error_limit": 10})
        )
        assert overview["cdp_connected"] is True
        assert "gemini" in overview["namespaces"]

        listed = _extract_mcp_payload(
            await mcp_server.call_tool("tunnel_list_tabs", {"namespace": "gemini"})
        )
        assert listed["count"] == 1
        assert listed["tabs"][0]["session_key"] == "mcp-demo"

        probed = _extract_mcp_payload(
            await mcp_server.call_tool(
                "tunnel_probe_origin",
                {"url": "https://example.com/", "namespace": "debug"},
            )
        )
        assert probed["ok"] is True
        assert probed["status"] == 200

        refreshed = _extract_mcp_payload(
            await mcp_server.call_tool(
                "tunnel_refresh_namespace",
                {"namespace": "gemini", "reset_breaker": False},
            )
        )
        assert refreshed["ok"] is True
        assert refreshed["closed_tabs"] == 1


# 验证 POST /mcp 直达处理器不触发 307 重定向，且在配置 API_TOKEN 时强制校验 Bearer
async def test_mcp_endpoint_auth_and_no_redirect(
    fake_tunnel, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, _ = fake_tunnel
    monkeypatch.setattr(settings, "api_token", "mcp-secret")

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0.1.0"},
        },
    }
    headers = {"Accept": "application/json, text/event-stream"}

    app = create_app(enable_services=True, engine_override=engine, cold_start_sleep_s=0.0)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19000") as client:
            r_unauth = await client.post("/mcp", json=payload, headers=headers)
            assert r_unauth.status_code == 401

            r_ok = await client.post(
                "/mcp",
                json=payload,
                headers={**headers, "Authorization": "Bearer mcp-secret"},
                follow_redirects=False,
            )
            assert r_ok.status_code == 200
            assert "location" not in r_ok.headers
