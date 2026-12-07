# 淘宝买家晒图抓取、缩略压缩与打包服务（复用 19000 /compat/taobao/mtop 上下文）。

from __future__ import annotations

import asyncio
import io
import json
import re
import zipfile
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException

from app.client.tunnel_client import TunnelClient, TunnelClientError

_THUMB_SUFFIX_RE = re.compile(r"_\d+x\d+(?:q\d+)?\.[a-zA-Z0-9]+$")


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


# 淘宝买家晒图抓取与可选压缩打包服务
class TaobaoMediaService:
    # 注入共享隧道客户端与落盘目录
    def __init__(
        self,
        *,
        tunnel_client: TunnelClient | None,
        runtime_dir: Path | None = None,
    ) -> None:
        self.tunnel_client = tunnel_client
        self.runtime_dir = (runtime_dir or (Path("data") / "taobao_runtime")).resolve()

    # 拉取指定商品带图买家评价、可选下载缩略并打包为 ZIP（可直接喂给 Gemini）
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
        if self.tunnel_client is None:
            raise HTTPException(status_code=503, detail="tunnel_client 未初始化，无法抓取晒图")

        clean_id = str(item_id or "").strip()
        if not clean_id:
            raise HTTPException(status_code=400, detail="item_id 不能为空")

        reviews: list[dict[str, Any]] = []
        image_tasks: list[tuple[int, int, str]] = []

        for offset in range(max_pages):
            cur_page = page + offset
            try:
                resp = await self.tunnel_client._request(
                    "POST",
                    "/compat/taobao/mtop",
                    json_body={
                        "api": "mtop.taobao.rate.detaillist.get",
                        "v": "4.0",
                        "data": {
                            "auctionNumId": clean_id,
                            "currentPage": str(cur_page),
                            "pageSize": str(page_size),
                            "orderType": "picture",
                        },
                        "referer": f"https://item.taobao.com/item.htm?id={clean_id}",
                    },
                )
            except TunnelClientError as exc:
                raise HTTPException(status_code=502, detail=f"抓取淘宝晒图失败: {exc}") from exc

            data_node = resp.get("data") if isinstance(resp, dict) else {}
            rate_list = (data_node or {}).get("rateList") or []
            if not rate_list:
                break

            for rv in rate_list:
                pic_urls: list[str] = []
                for field in ("feedPicList", "appendFeedPicList"):
                    for pic in rv.get(field) or []:
                        raw = pic.get("thumbnail") or pic.get("url") or ""
                        norm = normalize_alicdn_url(raw)
                        if norm and norm not in pic_urls:
                            pic_urls.append(norm)
                            if len(image_tasks) < max_images:
                                image_tasks.append((len(reviews), len(pic_urls), norm))

                reviews.append(
                    {
                        "rate_id": str(rv.get("id") or ""),
                        "user_nick": rv.get("userNick") or "",
                        "sku_info": rv.get("skuValueStr") or "",
                        "feedback": rv.get("feedback") or "",
                        "feedback_date": rv.get("feedbackDate") or "",
                        "pictures": pic_urls,
                        "local_files": [],
                    }
                )

        downloaded_files: list[str] = []
        warnings: list[str] = []
        zip_path: str | None = None

        if (download or pack_zip) and image_tasks:
            out_dir = self.runtime_dir / "review_pictures" / clean_id
            out_dir.mkdir(parents=True, exist_ok=True)
            sem = asyncio.Semaphore(4)

            async def _fetch_one(client: httpx.AsyncClient, rv_idx: int, p_idx: int, url: str):
                async with sem:
                    try:
                        r = await client.get(
                            url,
                            headers={"Referer": f"https://item.taobao.com/item.htm?id={clean_id}"},
                        )
                        if r.status_code != 200 or not r.content:
                            return None
                        raw_bytes = r.content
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
                        return rv_idx, str(fp)
                    except Exception as exc:
                        warnings.append(f"下载晒图失败 {url[:60]}: {exc}")
                        return None

            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as dl_client:
                done = await asyncio.gather(
                    *(_fetch_one(dl_client, r_i, p_i, u) for r_i, p_i, u in image_tasks)
                )
            for item in done:
                if item is not None:
                    r_i, fpath = item
                    reviews[r_i]["local_files"].append(fpath)
                    downloaded_files.append(fpath)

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
                "totalPictureUrls": sum(len(r["pictures"]) for r in reviews),
                "downloadedCount": len(downloaded_files),
                "zipPath": zip_path,
                "reviews": reviews,
                "warnings": warnings,
            },
        }
