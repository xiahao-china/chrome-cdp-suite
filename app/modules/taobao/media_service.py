# 淘宝买家晒图纯 Playwright 页面交互服务：
# 通过真实打开商品页 -> 点击评价区 -> 点「有图」筛选 -> 翻页收集买家晒图与评论，
# 并在浏览器上下文读取图片字节（零裸 httpx 请求）、使用 Pillow 缩略压缩及可选 ZIP 打包。

from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.client.tunnel_client import TunnelClient, TunnelClientError
from app.modules.taobao.dom_service import (
    _TB_CHECK_RISK_JS,
    _check_tb_risk,
    _pick_captured_payloads,
)

_THUMB_SUFFIX_RE = re.compile(r"_\d+x\d+(?:q\d+)?\.[a-zA-Z0-9]+$")

_TB_EXTRACT_REVIEWS_DOM_JS = r"""
() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const cardSel = [
        '[class*="Comment--"]',
        '[class*="rate-grid"] tr',
        '[class*="ReviewItem"]',
        '[class*="commentItem"]',
    ].join(', ');
    const cards = Array.from(document.querySelectorAll(cardSel));
    const reviews = [];
    for (const card of cards) {
        const text = clean(card.innerText || card.textContent || '');
        if (!text || text.length < 3) continue;
        const imgs = Array.from(card.querySelectorAll('img'))
            .map((img) => img.getAttribute('src') || img.getAttribute('data-src') || '')
            .filter((u) => /alicdn\.com/i.test(u) && !/avatar|default|tps-\d+-\d+/i.test(u));
        const userEl = card.querySelector('[class*="userName"], [class*="nick"]');
        const skuEl = card.querySelector('[class*="meta"], [class*="sku"]');
        const contentSel = '[class*="content"], [class*="feedback"], .tm-rate-fulltxt';
        const contentEl = card.querySelector(contentSel);
        reviews.push({
            rate_id: card.getAttribute('data-id') || '',
            user_nick: userEl ? clean(userEl.textContent) : '',
            sku_info: skuEl ? clean(skuEl.textContent) : '',
            feedback: contentEl ? clean(contentEl.textContent) : text.slice(0, 300),
            feedback_date: '',
            pictures: imgs,
            local_files: [],
        });
    }
    return reviews;
}
"""

_BROWSER_READ_IMAGE_B64_JS = r"""
async (url) => {
    try {
        const resp = await fetch(url, { credentials: 'omit' });
        if (!resp.ok) return { ok: false, status: resp.status };
        const blob = await resp.blob();
        const dataUrl = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onloadend = () => resolve(String(reader.result || ''));
            reader.onerror = reject;
            reader.readAsDataURL(blob);
        });
        const idx = dataUrl.indexOf(',');
        return idx >= 0
            ? { ok: true, b64: dataUrl.slice(idx + 1) }
            : { ok: false, error: 'invalid data url' };
    } catch (err) {
        return { ok: false, error: String(err && err.message ? err.message : err) };
    }
}
"""


# 还原阿里系 CDN 高清图链接（补全 https: 并剔除末尾缩略尺寸后缀）
def normalize_alicdn_url(raw_url: str) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    return _THUMB_SUFFIX_RE.sub("", url)


# 使用 Pillow 将单张图片按长边与目标体积自适应缩略为 JPEG（支持 WebP/PNG/JPG）
def compress_image_bytes(
    raw_bytes: bytes,
    *,
    max_edge: int = 1280,
    max_kb: int = 150,
) -> tuple[bytes, str]:
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return raw_bytes, ".jpg"

    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", img.size, (255, 255, 255))
            if "A" in img.getbands():
                bg.paste(img, mask=img.getchannel("A"))
            else:
                bg.paste(img)
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")

        if max(img.size) > max_edge:
            img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)

        target_bytes = max(20, max_kb) * 1024
        best = b""
        for quality in (85, 75, 65, 55, 45):
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            best = buf.getvalue()
            if len(best) <= target_bytes:
                break
        return best, ".jpg"


# 从被动捕获的 rate 响应中抽取标准买家评价与高清晒图列表
def _extract_reviews_from_passive(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reviews: list[dict[str, Any]] = []
    seen_rate_ids: set[str] = set()
    for payload in payloads:
        data_node = payload.get("data") if isinstance(payload, dict) else {}
        rate_list = (data_node or {}).get("rateList") or []
        if not isinstance(rate_list, list):
            continue
        for rv in rate_list:
            if not isinstance(rv, dict):
                continue
            rid = str(rv.get("id") or "")
            if rid and rid in seen_rate_ids:
                continue
            if rid:
                seen_rate_ids.add(rid)
            pic_urls: list[str] = []
            for field in ("feedPicList", "appendFeedPicList"):
                for pic in rv.get(field) or []:
                    if not isinstance(pic, dict):
                        continue
                    raw = pic.get("thumbnail") or pic.get("url") or ""
                    norm = normalize_alicdn_url(raw)
                    if norm and norm not in pic_urls:
                        pic_urls.append(norm)
            reviews.append(
                {
                    "rate_id": rid,
                    "user_nick": rv.get("userNick") or "",
                    "sku_info": rv.get("skuValueStr") or "",
                    "feedback": rv.get("feedback") or "",
                    "feedback_date": rv.get("feedbackDate") or "",
                    "pictures": pic_urls,
                    "local_files": [],
                }
            )
    return reviews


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
            {
                "type": "evaluate",
                "expression": (
                    "() => { const els = Array.from("
                    "document.querySelectorAll('[role=\"tab\"], a, button, span'));"
                    " const tab = els.find((el) => "
                    "/评价|累计评价|宝贝评价/.test((el.textContent || '').trim()));"
                    " if (tab) { tab.click(); return true; } return false; }"
                ),
            },
            {"type": "sleep", "ms": 1100},
            {
                "type": "evaluate",
                "expression": (
                    "() => { const els = Array.from("
                    "document.querySelectorAll('a, button, span, div')); "
                    "const pic = els.find((el) => "
                    "/^(有图|图\\/视频|晒图)/.test((el.textContent || '').trim())); "
                    "if (pic) { pic.click(); return true; } return false; }"
                ),
            },
            {"type": "sleep", "ms": 1100},
            {"type": "mouse_wheel", "dy": 550},
            {"type": "sleep", "ms": 400},
        ]

        for _ in range(max(0, max_pages - 1)):
            actions.extend(
                [
                    {"type": "mouse_wheel", "dy": 650},
                    {
                        "type": "evaluate",
                        "expression": (
                            "() => { const els = Array.from("
                            "document.querySelectorAll('button, a, span'));"
                            " const next = els.find((el) => "
                            "(el.textContent || '').trim() === '下一页');"
                            " if (next) { next.click(); return true; } return false; }"
                        ),
                    },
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

        reviews = _extract_reviews_from_passive(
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
            out_dir = self.runtime_dir / "review_pictures" / clean_id
            out_dir.mkdir(parents=True, exist_ok=True)
            for rv_idx, p_idx, url in image_tasks:
                try:
                    eval_res = await self.tunnel_client.eval(
                        namespace=self.NAMESPACE,
                        session_key=self.SESSION_KEY,
                        expression=_BROWSER_READ_IMAGE_B64_JS,
                        arg=url,
                        timeout_ms=20000,
                        skip_pace=True,
                    )
                    payload = eval_res.get("result") if isinstance(eval_res, dict) else None
                    if (
                        not isinstance(payload, dict)
                        or not payload.get("ok")
                        or not payload.get("b64")
                    ):
                        err = (
                            payload.get("error") or payload.get("status")
                            if isinstance(payload, dict)
                            else "empty"
                        )
                        warnings.append(f"下载晒图跳过 {url[:60]}: {err}")
                        continue
                    raw_bytes = base64.b64decode(str(payload["b64"]))
                    if compress:
                        try:
                            out_bytes, ext = compress_image_bytes(
                                raw_bytes, max_edge=max_edge, max_kb=max_kb
                            )
                        except Exception:
                            out_bytes, ext = raw_bytes, ".jpg"
                    else:
                        out_bytes, ext = raw_bytes, ".jpg"
                    fp = out_dir / f"review_{rv_idx + 1}_{p_idx}{ext}"
                    fp.write_bytes(out_bytes)
                    reviews[rv_idx]["local_files"].append(str(fp))
                    downloaded_files.append(str(fp))
                except Exception as exc:
                    warnings.append(f"下载晒图失败 {url[:60]}: {exc}")

            if pack_zip:
                manifest = {
                    "item_id": clean_id,
                    "review_count": len(reviews),
                    "image_count": len(downloaded_files),
                    "reviews": reviews,
                }
                manifest_path = out_dir / "manifest.json"
                manifest_path.write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                zp = out_dir / "review_pictures.zip"
                with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.write(manifest_path, arcname="manifest.json")
                    for fpath in downloaded_files:
                        p = Path(fpath)
                        if p.is_file():
                            with suppress(OSError):
                                zf.write(p, arcname=p.name)
                zip_path = str(zp)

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
