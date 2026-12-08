# 淘宝买家晒图页面点击、浏览器读图、Pillow 缩略压缩与 ZIP 打包单测。

from __future__ import annotations

import base64
import io
import zipfile
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.core.config import settings
from app.suite.app import create_suite_app
from app.suite.client.tunnel_client import TunnelClient
from app.suite.modules.taobao.media.media_service import TaobaoMediaService, normalize_alicdn_url


# 验证淘宝买家晒图页面交互、Pillow 缩略压缩、ZIP 打包与 /api/v1/taobao/reviews/pictures
async def test_taobao_media_review_pictures_compress_and_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_buf = io.BytesIO()
    Image.new("RGB", (2400, 1600), color=(220, 80, 40)).save(raw_buf, format="PNG")
    big_img_bytes = raw_buf.getvalue()

    assert normalize_alicdn_url("//img.alicdn.com/foo/bar.jpg_120x120.jpg") == (
        "https://img.alicdn.com/foo/bar.jpg"
    )
    b64_img = base64.b64encode(big_img_bytes).decode("ascii")

    def _tunnel_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/page/interact":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://item.taobao.com/item.htm",
                    "results": [
                        {"step": 0, "type": "bring_to_front"},
                        {
                            "step": 1,
                            "type": "evaluate",
                            "result": {"hasLogin": False, "hasSlider": False},
                        },
                        {"step": 2, "type": "evaluate", "result": []},
                    ],
                    "captured_responses": [
                        {
                            "url": (
                                "https://h5api.m.taobao.com/h5/"
                                "mtop.taobao.rate.detaillist.get/4.0/"
                            ),
                            "status": 200,
                            "json": {
                                "data": {
                                    "rateList": [
                                        {
                                            "id": "r1",
                                            "userNick": "a**b",
                                            "skuValueStr": "120g单支",
                                            "feedback": "不含SLS很温和",
                                            "feedbackDate": "2026-12-01",
                                            "feedPicList": [
                                                {"thumbnail": "//img.alicdn.com/a.jpg_120x120.jpg"}
                                            ],
                                            "appendFeedPicList": [
                                                {"thumbnail": "//img.alicdn.com/b.jpg"}
                                            ],
                                        }
                                    ]
                                }
                            },
                        }
                    ],
                },
            )
        if request.url.path == "/api/v1/page/eval":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"ok": True, "b64": b64_img}},
            )
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(
        base_url="http://127.0.0.1:19000",
        transport=httpx.MockTransport(_tunnel_handler),
    )
    tunnel_client = TunnelClient("http://127.0.0.1:19000", http_client=mock_http)
    media_svc = TaobaoMediaService(
        tunnel_client=tunnel_client,
        runtime_dir=tmp_path / "taobao_runtime",
    )

    monkeypatch.setattr(settings, "api_token", None)

    app = create_suite_app(enable_services=False)
    app.state.taobao_media_service = media_svc

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19100") as client:
        resp = await client.post(
            "/api/v1/taobao/reviews/pictures",
            json={
                "item_id": "654796429352",
                "download": True,
                "compress": True,
                "max_edge": 1280,
                "max_kb": 150,
                "pack_zip": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["reviewCount"] == 1
        assert body["downloadedCount"] == 2
        zp = Path(body["zipPath"])
        assert zp.is_file()
        with zipfile.ZipFile(zp, "r") as zf:
            names = set(zf.namelist())
            assert "manifest.json" in names
            assert "review_1_1.jpg" in names
            with Image.open(io.BytesIO(zf.read("review_1_1.jpg"))) as compressed:
                assert max(compressed.size) <= 1280

    await mock_http.aclose()
