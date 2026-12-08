# 淘宝纯 Playwright DOM 服务操作单测。

from __future__ import annotations

import json
from pathlib import Path

import httpx

from app.suite.client.tunnel_client import TunnelClient
from app.suite.modules.taobao.dom.dom_service import TaobaoDomService


# 验证淘宝纯 Playwright DOM 服务执行搜词、SKU点击与加购
async def test_taobao_dom_service_ui_operations(tmp_path: Path) -> None:
    calls: list[list[dict]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/page/interact"
        payload = json.loads(request.content.decode("utf-8"))
        calls.append(payload["actions"])
        actions = payload["actions"]

        if any(a.get("type") == "fill" for a in actions):
            prefix = [{"step": i} for i in range(len(actions) - 2)]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://s.taobao.com/search?q=牙膏",
                    "results": [
                        *prefix,
                        {
                            "step": len(actions) - 2,
                            "result": {"hasLogin": False, "hasSlider": False},
                        },
                        {
                            "step": len(actions) - 1,
                            "result": {
                                "items": [
                                    {
                                        "itemId": "654796429352",
                                        "title": "两面针牙龈护理牙膏",
                                        "price": "25.9",
                                        "shopName": "两面针旗舰店",
                                    }
                                ]
                            },
                        },
                    ],
                },
            )
        if any(a.get("type") == "click" for a in actions):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://item.taobao.com/item.htm?id=654796429352",
                    "results": [
                        {"step": 0},
                        {"step": 1},
                        {"step": 2},
                        {"step": 3, "result": {"hasLogin": False, "hasSlider": False}},
                        {
                            "step": 4,
                            "result": {
                                "href": "https://item.taobao.com/item.htm?id=654796429352",
                                "isTmall": True,
                                "title": "两面针牙龈护理牙膏",
                                "priceText": "25.9",
                                "stockText": "库存 99",
                                "shopName": "两面针旗舰店",
                                "groups": [
                                    {
                                        "groupIndex": 0,
                                        "name": "净含量",
                                        "values": [
                                            {"marker": "0_0", "label": "120g*2", "selected": True}
                                        ],
                                    }
                                ],
                            },
                        },
                    ],
                },
            )
        if len(actions) == 4 and any(
            "加入购物车" in str(a.get("expression") or "") for a in actions
        ):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://item.taobao.com/item.htm?id=654796429352",
                    "results": [
                        {"step": 0},
                        {"step": 1, "result": True},
                        {"step": 2},
                        {"step": 3, "result": {"hasLogin": False, "hasSlider": False}},
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "url": "https://item.taobao.com/item.htm?id=654796429352",
                "results": [
                    {"step": 0},
                    {"step": 1},
                    {"step": 2},
                    {"step": 3},
                    {"step": 4},
                    {
                        "step": 5,
                        "result": {
                            "href": "https://item.taobao.com/item.htm?id=654796429352",
                            "isTmall": True,
                            "title": "两面针牙龈护理牙膏",
                            "priceText": "25.9",
                            "groups": [
                                {
                                    "groupIndex": 0,
                                    "name": "净含量",
                                    "values": [
                                        {
                                            "marker": "0_0",
                                            "label": "120g*2",
                                            "selected": False,
                                            "disabled": False,
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                ],
            },
        )

    mock_http = httpx.AsyncClient(
        base_url="http://127.0.0.1:19000",
        transport=httpx.MockTransport(_handler),
    )
    tc = TunnelClient("http://127.0.0.1:19000", http_client=mock_http)
    svc = TaobaoDomService(tunnel_client=tc, runtime_dir=tmp_path / "tb")

    s_res = await svc.search(keyword="牙膏", limit=5)
    assert s_res["data"]["items"][0]["itemId"] == "654796429352"
    assert any(a["type"] == "fill" and a["text"] == "牙膏" for a in calls[0])

    c_res = await svc.cart_add(item_id="654796429352", sku_id="120g*2", quantity=1)
    assert c_res["data"]["clicked"] is True
    assert any(a.get("type") == "click" for call in calls for a in call)
    await mock_http.aclose()


# 验证加购脚本兼容 div/span 按钮且 MCP 工具层将 HTTPException 透传为 ToolError
async def test_taobao_add_bag_selector_and_mcp_tool_error() -> None:
    import pytest
    from fastapi import HTTPException
    from mcp.server.mcpserver.exceptions import ToolError

    from app.suite.mcp.server import call_http_tool
    from app.suite.modules.taobao.dom.dom_trade import _ADD_BAG_JS

    assert "div, span" in _ADD_BAG_JS
    assert "加入购物车" in _ADD_BAG_JS

    async def _fail():
        raise HTTPException(status_code=422, detail="未找到加购按钮")

    with pytest.raises(ToolError, match="HTTP 422: 未找到加购按钮"):
        await call_http_tool(_fail())


# 验证淘宝搜索权重传递、滑块触发持久化风控锁及显式解锁流程
async def test_taobao_search_weight_and_persistent_risk_lock(tmp_path: Path) -> None:
    import pytest
    from fastapi import HTTPException

    seen_payloads: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(payload)
        actions = payload["actions"]
        prefix = [{"step": i} for i in range(len(actions) - 2)]
        # 第一次正常返回；第二次返回滑块触发风控锁
        is_slider = len(seen_payloads) >= 2
        return httpx.Response(
            200,
            json={
                "ok": True,
                "url": "https://s.taobao.com/search",
                "results": [
                    *prefix,
                    {
                        "step": len(actions) - 2,
                        "result": {"hasLogin": False, "hasSlider": is_slider},
                    },
                    {"step": len(actions) - 1, "result": {"items": []}},
                ],
            },
        )

    mock_http = httpx.AsyncClient(
        base_url="http://127.0.0.1:19000",
        transport=httpx.MockTransport(_handler),
    )
    tc = TunnelClient("http://127.0.0.1:19000", http_client=mock_http)
    svc = TaobaoDomService(tunnel_client=tc, runtime_dir=tmp_path / "tb_lock")

    # 1. 带排序 + 第 2 页搜索应上报 request_weight = 3
    await svc.search(keyword="培根", page=2, sort="sales")
    assert seen_payloads[0]["request_weight"] == 3

    # 2. 第二次命中滑块抛 423 并落盘风控锁
    with pytest.raises(HTTPException) as exc_info:
        await svc.search(keyword="火腿")
    assert exc_info.value.status_code == 423
    assert (tmp_path / "tb_lock" / "taobao_risk_lock.json").is_file()

    # 3. 锁定期间后续请求直接拦截，不再向 19000 发任何请求
    calls_before = len(seen_payloads)
    with pytest.raises(HTTPException) as exc_info2:
        await svc.search(keyword="椒盐")
    assert exc_info2.value.status_code == 423
    assert len(seen_payloads) == calls_before

    # 4. 显式解锁后恢复健康状态
    cleared = await svc.clear_risk_lock()
    assert cleared["cleared"] is True
    assert cleared["risk_lock"]["locked"] is False
    await mock_http.aclose()
