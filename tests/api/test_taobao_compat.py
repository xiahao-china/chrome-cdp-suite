# 淘宝 HTTP 兼容路由（/compat/taobao/*）单测：
# 验证 /health、/mtop（GET 重试/POST 禁重试）、/fetch（page/xhr + alicdn omitCreds）、
# /cookie，以及 /shutdown 只清理 taobao 命名空间标签页、绝不杀共享底座也不碰其他命名空间

from __future__ import annotations

import base64

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.tunnel.app import create_app


# 验证淘宝兼容层完整协议与 /shutdown 不误杀共享底座
async def test_taobao_compat_routes_and_safe_shutdown(
    fake_tunnel, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, browser = fake_tunnel
    monkeypatch.setattr(settings, "api_token", None)

    ctx = browser.contexts[0]
    mtop_calls = {"get_fail_once": 0, "post_calls": 0}
    captured_fetch_args: list[dict] = []

    def _hook(page):
        def _eval(expr: str, arg):
            if "hasBaxia" in expr:
                return {
                    "hasMtop": True,
                    "hasToken": True,
                    "hasBaxia": True,
                    "loggedIn": True,
                    "cookie": "_m_h5_tk=abc; _tb_token_=tb123; unb=100",
                    "url": page.url,
                    "webdriver": False,
                }
            if "document.cookie" in expr:
                return "_m_h5_tk=abc; _tb_token_=tb123"
            if "window.lib.mtop.request" in expr:
                if arg["api"] == "mtop.taobao.flaky.get":
                    mtop_calls["get_fail_once"] += 1
                    if mtop_calls["get_fail_once"] == 1:
                        raise RuntimeError("target crashed")
                    return {
                        "ok": True,
                        "error_type": None,
                        "ret": ["SUCCESS::调用成功"],
                        "data": {"retried": True},
                        "error_message": None,
                    }
                if arg["api"] == "mtop.taobao.addbag.post":
                    mtop_calls["post_calls"] += 1
                    raise RuntimeError("post crashed")
                return {
                    "ok": True,
                    "error_type": None,
                    "ret": ["SUCCESS::调用成功"],
                    "data": {"items": [1, 2]},
                    "error_message": None,
                }
            if "fetch(url" in expr:
                captured_fetch_args.append(dict(arg))
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {"content-type": "font/woff"},
                    "bodyB64": base64.b64encode(b"wOFF-binary").decode("ascii"),
                    "finalUrl": arg["url"],
                }
            return {}

        page.eval_handler = _eval
        page._html = "<html><body>淘宝店铺页</body></html>"

    ctx.page_factory_hook = _hook

    app = create_app(enable_services=True, engine_override=engine, cold_start_sleep_s=0.0)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19000") as client:
            # 先在 gemini 命名空间建一个标签页，验证淘宝 /shutdown 绝不误伤它
            await client.post(
                "/api/v1/tabs/ensure",
                json={"namespace": "gemini", "session_key": "keep-me"},
            )

            # 1. /compat/taobao/mtop 正常调用
            r1 = (
                await client.post(
                    "/compat/taobao/mtop",
                    json={"api": "mtop.taobao.search", "v": "1.0", "data": {"q": "键盘"}},
                )
            ).json()
            assert r1["ok"] is True
            assert r1["data"] == {"items": [1, 2]}
            assert r1["domain"] == "taobao"

            # 2. GET 崩溃自动重建重试 1 次成功
            r_retry = (
                await client.post(
                    "/compat/taobao/mtop",
                    json={"api": "mtop.taobao.flaky.get", "method": "GET"},
                )
            ).json()
            assert r_retry["ok"] is True
            assert r_retry["data"] == {"retried": True}
            assert mtop_calls["get_fail_once"] == 2

            # 3. POST 崩溃绝不重试（防止重复加购）
            r_post = (
                await client.post(
                    "/compat/taobao/mtop",
                    json={"api": "mtop.taobao.addbag.post", "method": "POST"},
                )
            ).json()
            assert r_post["ok"] is False
            assert mtop_calls["post_calls"] == 1

            # 4. /compat/taobao/fetch: page 模式与 xhr (alicdn) 模式
            r_page = (
                await client.post(
                    "/compat/taobao/fetch",
                    json={"url": "https://shop123.taobao.com/", "mode": "page"},
                )
            ).json()
            assert r_page["ok"] is True
            assert r_page["alreadyDecoded"] is True
            assert "淘宝店铺页" in r_page["bodyText"]

            r_xhr = (
                await client.post(
                    "/compat/taobao/fetch",
                    json={
                        "url": "https://g.alicdn.com/font/price.woff",
                        "mode": "xhr",
                        "headers": {"X-TB-Fetch-Mode": "xhr", "Accept": "*/*"},
                    },
                )
            ).json()
            assert r_xhr["ok"] is True
            assert r_xhr["alreadyDecoded"] is False
            assert base64.b64decode(r_xhr["bodyB64"]) == b"wOFF-binary"
            assert captured_fetch_args[-1]["omitCreds"] is True
            assert "X-TB-Fetch-Mode" not in captured_fetch_args[-1]["headers"]

            # 5. /compat/taobao/cookie
            r_ck = (await client.post("/compat/taobao/cookie", json={"domain": "taobao"})).json()
            assert r_ck["ok"] is True
            assert "_tb_token_=tb123" in r_ck["cookie"]

            # 6. /compat/taobao/health
            r_h = (await client.get("/compat/taobao/health")).json()
            assert r_h["ok"] is True
            assert r_h["shared_tunnel"] is True
            assert r_h["ws_connected"] is True

            # 7. /compat/taobao/shutdown 只清理 taobao 命名空间标签页，底座与 gemini 保持存活
            r_sd = (await client.post("/compat/taobao/shutdown")).json()
            assert r_sd["ok"] is True
            assert r_sd["tunnel_alive"] is True
            assert r_sd["closed_tabs"] >= 1
            assert engine.connected is True
            assert len(engine.get_namespace("taobao").tabs) == 0
            assert len(engine.get_namespace("gemini").tabs) == 1


# 验证 Patchright 隔离上下文场景下，淘宝 /mtop 与 /health 必须传 isolated_context=False 访问主世界
async def test_taobao_compat_uses_main_world_isolated_context_false(
    fake_tunnel, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, browser = fake_tunnel
    monkeypatch.setattr(settings, "api_token", None)
    seen_isolated_flags: list[tuple[str, bool]] = []

    def _hook(page):
        async def _patchright_eval(expr: str, arg=None, *, isolated_context: bool = True):
            tag = "ready" if "hasBaxia" in expr else ("mtop" if "lib.mtop" in expr else "other")
            seen_isolated_flags.append((tag, isolated_context))
            if isolated_context and tag in ("ready", "mtop"):
                # 模拟 Patchright 默认隔离世界看不到 window.lib.mtop
                return {"hasMtop": False, "hasToken": True, "hasBaxia": False}
            if tag == "ready":
                return {
                    "hasMtop": True,
                    "hasToken": True,
                    "hasBaxia": True,
                    "loggedIn": True,
                    "url": page.url,
                }
            if tag == "mtop":
                return {
                    "ok": True,
                    "error_type": None,
                    "ret": ["SUCCESS::调用成功"],
                    "data": {"mainWorld": True},
                    "error_message": None,
                }
            return {}

        page.evaluate = _patchright_eval

    browser.contexts[0].page_factory_hook = _hook
    app = create_app(enable_services=True, engine_override=engine, cold_start_sleep_s=0.0)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19000") as client:
            res = (
                await client.post(
                    "/compat/taobao/mtop",
                    json={"api": "mtop.taobao.pcdetail.data.get", "v": "1.0", "data": {}},
                )
            ).json()
            assert res["ok"] is True
            assert res["data"] == {"mainWorld": True}
            health = (await client.get("/compat/taobao/health")).json()
            assert health["pages"]["taobao"]["hasMtop"] is True
            assert ("ready", False) in seen_isolated_flags
            assert ("mtop", False) in seen_isolated_flags
            assert all(flag is False for _, flag in seen_isolated_flags)
