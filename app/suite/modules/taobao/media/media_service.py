# 淘宝买家晒图纯 Playwright 页面交互服务：
# 通过真实打开商品页 -> 点击评价区 -> 点「有图」筛选 -> 翻页收集买家晒图与评论，
# 并在浏览器上下文读取图片字节（零裸 httpx 请求）、使用 Pillow 缩略压缩及可选 ZIP 打包。

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.core.assets import load_js
from app.suite.client.tunnel_client import TunnelClient, TunnelClientError
from app.suite.modules.taobao.dom.risk import (
    _TB_CHECK_RISK_JS,
    _check_tb_risk,
    _pick_captured_payloads,
)
from app.suite.modules.taobao.media.media_download import (
    _BROWSER_READ_IMAGE_B64_JS,
    compress_image_bytes,
    download_and_pack_review_images,
    extract_reviews_from_passive,
    normalize_alicdn_url,
)

_TB_EXTRACT_REVIEWS_DOM_JS = load_js("taobao/reviews.js")
_extract_reviews_from_passive = extract_reviews_from_passive

_CLICK_REVIEW_TAB_JS = (
    "() => { const els = Array.from("
    "document.querySelectorAll('[role=\"tab\"], a, button, span'));"
    " const tab = els.find((el) => "
    "/评价|累计评价|宝贝评价/.test((el.textContent || '').trim()));"
    " if (tab) { tab.click(); return true; } return false; }"
)

_CLICK_HAS_PIC_JS = (
    "() => { const els = Array.from("
    "document.querySelectorAll('a, button, span, div')); "
    "const pic = els.find((el) => "
    "/^(有图|图\\/视频|晒图)/.test((el.textContent || '').trim())); "
    "if (pic) { pic.click(); return true; } return false; }"
)

_CLICK_NEXT_PAGE_JS = (
    "() => { const els = Array.from("
    "document.querySelectorAll('button, a, span'));"
    " const next = els.find((el) => "
    "(el.textContent || '').trim() === '下一页');"
    " if (next) { next.click(); return true; } return false; }"
)

__all__ = [
    "TaobaoMediaService",
    "normalize_alicdn_url",
    "compress_image_bytes",
    "_extract_reviews_from_passive",
    "_TB_EXTRACT_REVIEWS_DOM_JS",
    "_BROWSER_READ_IMAGE_B64_JS",
]

# 淘宝买家晒图抓取与可选压缩打包服务（全流程 Playwright 页面点击与浏览器内读取）
class TaobaoMediaService:
    NAMESPACE = "taobao"
    SESSION_KEY = "taobao:main"

    # 注入共享隧道客户端与落盘目录
    def __init__(
        self,
        *,
        tunnel_client: TunnelClient | None,
        runtime_dir: Path | None = None,
    ) -> None:
        self.tunnel_client = tunnel_client
        self.runtime_dir = (runtime_dir or (Path("data") / "taobao_runtime")).resolve()

    # 通过 Playwright UI 点击评价 -> 有图 -> 翻页收集买家晒图，并可选在浏览器上下文读取压缩打包
    async def fetch_review_pictures(
        self,
        item_id: str,
        *,
        page: int = 1,
        page_size: int = 20,
        max_pages: int = 1,
        download: bool = False,
        compress: bool = True,
        max_edge: int = 1280,
        max_kb: int = 150,
        pack_zip: bool = False,
        max_images: int = 30,
    ) -> dict[str, Any]:
        _ = (page, page_size)
        if self.tunnel_client is None:
            raise HTTPException(status_code=503, detail="tunnel_client 未初始化，无法抓取晒图")

        clean_id = str(item_id or "").strip()
        if not clean_id:
            raise HTTPException(status_code=400, detail="item_id 不能为空")

        item_url = f"https://item.taobao.com/item.htm?id={clean_id}"
        actions: list[dict[str, Any]] = [
            {"type": "bring_to_front"},
            {"type": "goto", "url": item_url, "wait_until": "domcontentloaded"},
            {"type": "sleep", "ms": 1200},
            {"type": "evaluate", "expression": _CLICK_REVIEW_TAB_JS},
            {"type": "sleep", "ms": 1100},
            {"type": "evaluate", "expression": _CLICK_HAS_PIC_JS},
            {"type": "sleep", "ms": 1100},
            {"type": "mouse_wheel", "dy": 550},
            {"type": "sleep", "ms": 400},
        ]

        for _ in range(max(0, max_pages - 1)):
            actions.extend(
                [
                    {"type": "mouse_wheel", "dy": 650},
                    {"type": "evaluate", "expression": _CLICK_NEXT_PAGE_JS},
                    {"type": "sleep", "ms": 1100},
                ]
            )

        actions.extend(
            [
                {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
                {"type": "evaluate", "expression": _TB_EXTRACT_REVIEWS_DOM_JS},
            ]
        )

        try:
            res = await self.tunnel_client.interact(
                namespace=self.NAMESPACE,
                session_key=self.SESSION_KEY,
                url=item_url,
                actions=actions,
                capture_url_patterns=["mtop.taobao.rate.detaillist.get"],
                bring_to_front=True,
                timeout_ms=60000,
            )
        except TunnelClientError as exc:
            raise HTTPException(status_code=502, detail=f"浏览器抓取淘宝晒图失败: {exc}") from exc

        results = res.get("results") or []
        _check_tb_risk(results[-2].get("result") if len(results) >= 2 else None)

        reviews = extract_reviews_from_passive(
            _pick_captured_payloads(res, "mtop.taobao.rate.detaillist.get")
        )
        if not reviews:
            dom_reviews = results[-1].get("result") if results else []
            if isinstance(dom_reviews, list):
                for rv in dom_reviews:
                    if not isinstance(rv, dict):
                        continue
                    pics = [
                        normalize_alicdn_url(u)
                        for u in (rv.get("pictures") or [])
                        if normalize_alicdn_url(u)
                    ]
                    rv_copy = dict(rv)
                    rv_copy["pictures"] = pics
                    rv_copy["local_files"] = []
                    reviews.append(rv_copy)

        image_tasks: list[tuple[int, int, str]] = []
        for rv_idx, rv in enumerate(reviews):
            for p_idx, url in enumerate(rv.get("pictures") or [], start=1):
                if len(image_tasks) < max_images:
                    image_tasks.append((rv_idx, p_idx, url))

        downloaded_files: list[str] = []
        warnings: list[str] = []
        zip_path: str | None = None

        if (download or pack_zip) and image_tasks:
            downloaded_files, warnings, zip_path = await download_and_pack_review_images(
                tunnel_client=self.tunnel_client,
                namespace=self.NAMESPACE,
                session_key=self.SESSION_KEY,
                runtime_dir=self.runtime_dir,
                clean_id=clean_id,
                reviews=reviews,
                image_tasks=image_tasks,
                compress=compress,
                max_edge=max_edge,
                max_kb=max_kb,
                pack_zip=pack_zip,
            )

        return {
            "ok": True,
            "operation": "review-pictures",
            "data": {
                "itemId": clean_id,
                "reviewCount": len(reviews),
                "totalPictureUrls": sum(len(rv["pictures"]) for rv in reviews),
                "downloadedCount": len(downloaded_files),
                "zipPath": zip_path,
                "reviews": reviews,
                "warnings": warnings,
            },
        }
