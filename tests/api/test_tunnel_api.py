# 通用隧道原语 REST API 单测：
# 覆盖 /api/v1/health、/api/v1/tabs/*、/api/v1/page/{eval,fetch,cookies,interact} 与 /api/v1/debug

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.tunnel.app import create_app
from tests.conftest import FakeDownload


# 覆盖健康检查、标签页管理、JS 执行、双模式 fetch 与脱敏 Cookie 查询
async def test_tunnel_primitives_end_to_end(
    fake_tunnel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, browser = fake_tunnel
    monkeypatch.setattr(settings, "api_token", None)
    monkeypatch.setattr(settings, "download_dir", str(tmp_path / "downloads"))

    ctx = browser.contexts[0]
    ctx.cookies_store = [
        {
            "name": "__zp_stoken__",
            "value": "secret-token-value",
            "domain": ".zhipin.com",
            "path": "/",
        }
    ]

    def _configure_page(page):
        def _eval(expr: str, arg):
            if "fetch(url" in expr:
                b64 = base64.b64encode(b'{"code":0,"zpData":{}}').decode("ascii")
                return {
                    "ok": True,
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "bodyB64": b64,
                    "finalUrl": arg["url"],
                }
            return {"echo": arg, "url": page.url}

        page.eval_handler = _eval
        page._html = "<html><body><h1>Temporary</h1></body></html>"
        page._title = "Demo Title"

    ctx.page_factory_hook = _configure_page

    app = create_app(enable_services=True, engine_override=engine, cold_start_sleep_s=0.0)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19000") as client:
            # 1. 健康探活
            h = (await client.get("/api/v1/health")).json()
            assert h["status"] == "ok"
            assert h["engine"] == "patchright"
            assert h["cdp_connected"] is True

            # 2. 确保标签页 + 执行 eval
            tab = (
                await client.post(
                    "/api/v1/tabs/ensure",
                    json={"namespace": "gemini", "session_key": "chat-1"},
                )
            ).json()
            assert tab["created"] is True
            assert tab["namespace"] == "gemini"

            ev = (
                await client.post(
                    "/api/v1/page/eval",
                    json={
                        "namespace": "gemini",
                        "session_key": "chat-1",
                        "expression": "(x) => x",
                        "arg": {"hello": "world"},
                    },
                )
            ).json()
            assert ev["ok"] is True
            assert ev["result"]["echo"] == {"hello": "world"}

            # 3. xhr fetch 与 page 临时页 fetch
            fx = (
                await client.post(
                    "/api/v1/page/fetch",
                    json={
                        "namespace": "boss",
                        "session_key": "default",
                        "url": "https://www.zhipin.com/wapi/test",
                        "mode": "xhr",
                    },
                )
            ).json()
            assert fx["ok"] is True
            assert fx["already_decoded"] is False
            assert base64.b64decode(fx["body_b64"]) == b'{"code":0,"zpData":{}}'

            fp = (
                await client.post(
                    "/api/v1/page/fetch",
                    json={
                        "namespace": "custom",
                        "url": "https://example.com/page",
                        "mode": "page",
                    },
                )
            ).json()
            assert fp["ok"] is True
            assert fp["already_decoded"] is True
            assert "Temporary" in fp["body_text"]

            # 4. Cookie 默认脱敏，不返回明文 value
            ck = (
                await client.post(
                    "/api/v1/page/cookies",
                    json={
                        "namespace": "boss",
                        "urls": ["https://www.zhipin.com"],
                        "names": ["__zp_stoken__"],
                    },
                )
            ).json()
            assert ck["count"] == 1
            assert ck["cookies"][0]["present"] is True
            assert "value" not in ck["cookies"][0]
            assert len(ck["cookies"][0]["sha256_prefix"]) == 8

            # 5. 统一调试接口
            dbg = (await client.get("/api/v1/debug")).json()
            assert dbg["cdp_connected"] is True
            assert "gemini" in dbg["namespaces"]
            assert "boss" in dbg["namespaces"]


# 验证 Gemini 场景高层交互：附件上传、双保险下载落盘与路径穿越拦截
async def test_gemini_interact_upload_and_download(
    fake_tunnel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, browser = fake_tunnel
    monkeypatch.setattr(settings, "api_token", None)
    dl_root = tmp_path / "downloads"
    monkeypatch.setattr(settings, "download_dir", str(dl_root))

    upload_file = tmp_path / "sample.txt"
    upload_file.write_text("upload-payload", encoding="utf-8")

    ctx = browser.contexts[0]

    def _hook(page):
        page.next_download = FakeDownload(
            suggested_filename="result.txt",
            content=b"downloaded-from-gemini",
        )

    ctx.page_factory_hook = _hook

    app = create_app(enable_services=True, engine_override=engine, cold_start_sleep_s=0.0)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19000") as client:
            resp = await client.post(
                "/api/v1/page/interact",
                json={
                    "namespace": "gemini",
                    "session_key": "dl-thread",
                    "actions": [
                        {
                            "type": "upload_files",
                            "selector": "input[type='file']",
                            "files": [str(upload_file)],
                        },
                        {
                            "type": "fill",
                            "selector": "rich-textarea .ql-editor",
                            "text": "请生成文件",
                        },
                        {
                            "type": "download_click",
                            "selector": "button.download",
                            "save_as": "sub/result.txt",
                        },
                    ],
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["results"][0]["uploaded_count"] == 1
            assert data["results"][2]["size_bytes"] == len(b"downloaded-from-gemini")
            assert (dl_root / "sub" / "result.txt").read_bytes() == b"downloaded-from-gemini"

            # 路径穿越必须被 400 拦截
            bad = await client.post(
                "/api/v1/page/interact",
                json={
                    "namespace": "gemini",
                    "session_key": "dl-thread",
                    "actions": [
                        {
                            "type": "download_click",
                            "selector": "button.download",
                            "save_as": "../../evil.txt",
                        }
                    ],
                },
            )
            assert bad.status_code == 400


# 验证扩展交互原语：wait_for_function、count、locator_chain（has_text/nth）与全局按键
async def test_interact_extended_locator_and_wait_primitives(
    fake_tunnel, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, browser = fake_tunnel
    monkeypatch.setattr(settings, "api_token", None)

    recorded: list[tuple[Any, ...]] = []

    class _ChainLoc:
        def __init__(self, path: list[tuple[Any, ...]]) -> None:
            self._path = path

        def locator(self, selector: str, **kwargs: Any) -> _ChainLoc:
            return _ChainLoc([*self._path, ("locator", selector, kwargs)])

        def nth(self, idx: int) -> _ChainLoc:
            return _ChainLoc([*self._path, ("nth", idx)])

        @property
        def first(self) -> _ChainLoc:
            return _ChainLoc([*self._path, ("first",)])

        @property
        def last(self) -> _ChainLoc:
            return _ChainLoc([*self._path, ("last",)])

        async def count(self) -> int:
            recorded.append(("count", self._path))
            return 3

        async def wait_for(self, **kwargs: Any) -> None:
            recorded.append(("wait_for", self._path, kwargs))

        async def click(self, timeout: int | None = None) -> None:
            recorded.append(("click", self._path))

    class _Keyboard:
        async def press(self, key: str) -> None:
            recorded.append(("keyboard.press", key))

    def _hook(page) -> None:
        page.keyboard = _Keyboard()

        async def _wait_for_function(expr: str, arg: Any = None, timeout: int = 30000):
            recorded.append(("wait_for_function", expr, arg))
            return True

        page.wait_for_function = _wait_for_function
        page.locator = lambda sel, **kw: _ChainLoc([("locator", sel, kw)])

    browser.contexts[0].page_factory_hook = _hook

    app = create_app(enable_services=True, engine_override=engine, cold_start_sleep_s=0.0)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19000") as client:
            resp = await client.post(
                "/api/v1/page/interact",
                json={
                    "namespace": "gemini",
                    "session_key": "chain-thread",
                    "actions": [
                        {"type": "wait_for_function", "expression": "() => true", "arg": 7},
                        {
                            "type": "count",
                            "locator_chain": [{"selector": ".card", "has_text": "Neon"}],
                        },
                        {
                            "type": "wait_for_selector",
                            "locator_chain": [
                                {"selector": ".card", "nth": -1},
                                {"selector": "button.dl"},
                            ],
                            "state": "visible",
                        },
                        {
                            "type": "click",
                            "locator_chain": [
                                {"selector": ".card", "nth": 1},
                                {"selector": "button", "has_text": "下载", "nth": 0},
                            ],
                        },
                        {"type": "press", "key": "Escape"},
                    ],
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["results"][1]["count"] == 3
            assert any(item[0] == "wait_for_function" for item in recorded)
            assert ("keyboard.press", "Escape") in recorded
