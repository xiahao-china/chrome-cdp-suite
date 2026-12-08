# 淘宝买家晒图 URL 还原、Pillow 缩略压缩、被动响应抽取与浏览器下载/ZIP 打包辅助

from __future__ import annotations

import base64
import io
import json
import re
import zipfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.core.assets import load_js
from app.suite.client.tunnel_client import TunnelClient

_THUMB_SUFFIX_RE = re.compile(r"_\d+x\d+(?:q\d+)?\.[a-zA-Z0-9]+$")
_BROWSER_READ_IMAGE_B64_JS = load_js("taobao/read_image_b64.js")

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
def extract_reviews_from_passive(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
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

# 通过浏览器上下文下载晒图、按需压缩并可选打包 ZIP
async def download_and_pack_review_images(
    *,
    tunnel_client: TunnelClient,
    namespace: str,
    session_key: str,
    runtime_dir: Path,
    clean_id: str,
    reviews: list[dict[str, Any]],
    image_tasks: list[tuple[int, int, str]],
    compress: bool,
    max_edge: int,
    max_kb: int,
    pack_zip: bool,
) -> tuple[list[str], list[str], str | None]:
    downloaded_files: list[str] = []
    warnings: list[str] = []
    zip_path: str | None = None

    out_dir = runtime_dir / "review_pictures" / clean_id
    out_dir.mkdir(parents=True, exist_ok=True)

    for rv_idx, p_idx, url in image_tasks:
        try:
            eval_res = await tunnel_client.eval(
                namespace=namespace,
                session_key=session_key,
                expression=_BROWSER_READ_IMAGE_B64_JS,
                arg=url,
                timeout_ms=20000,
                skip_pace=True,
            )
            payload = eval_res.get("result") if isinstance(eval_res, dict) else None
            if not isinstance(payload, dict) or not payload.get("ok") or not payload.get("b64"):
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

    return downloaded_files, warnings, zip_path
