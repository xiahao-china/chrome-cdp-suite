# 页面执行原语路由：POST /api/v1/page/eval | /fetch | /cookies | /interact

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from app.core.security import verify_token
from app.tunnel.api.deps import get_tunnel_service
from app.tunnel.schemas.tunnel import (
    PageCookiesRequest,
    PageEvalRequest,
    PageFetchRequest,
    PageInteractRequest,
)
from app.tunnel.services.tunnel_service import TunnelService

router = APIRouter(prefix="/page", dependencies=[Depends(verify_token)])


# 在指定命名空间与页签上下文执行 JS 表达式/异步函数并返回 JSON
@router.post("/eval")
async def page_eval(
    req: PageEvalRequest,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.eval_on_page(req)


# 在指定命名空间执行同域 xhr fetch 或临时 page 导航
@router.post("/fetch")
async def page_fetch(
    req: PageFetchRequest,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.fetch_on_page(req)


# 读取指定域名 Cookie（默认脱敏仅返回存在性与哈希摘要）
@router.post("/cookies")
async def page_cookies(
    req: PageCookiesRequest,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.get_cookies(req)


# 执行批量高层页面交互（定位、填写、上传附件与 ScopedCdpDownloadSession 双保险下载）
@router.post("/interact")
async def page_interact(
    req: PageInteractRequest,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.interact_on_page(req)
