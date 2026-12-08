# 标签页管理原语路由：POST /api/v1/tabs/ensure | /release | /refresh

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from app.core.security import verify_token
from app.tunnel.api.deps import get_tunnel_service
from app.tunnel.schemas.tunnel import (
    TabCleanupRequest,
    TabEnsureRequest,
    TabRefreshRequest,
    TabReleaseRequest,
)
from app.tunnel.services.tunnel_service import TunnelService

router = APIRouter(prefix="/tabs", dependencies=[Depends(verify_token)])


# 按 namespace + session_key 确保自建标签页存在并就绪
@router.post("/ensure")
async def ensure_tab(
    req: TabEnsureRequest,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.ensure_tab(req)


# 释放指定命名空间与会话的标签页（支持回收进空闲池或直接关闭）
@router.post("/release")
async def release_tab(
    req: TabReleaseRequest,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.release_tab(req)


# 强制刷新指定标签页或清空整个命名空间的全部自建标签页
@router.post("/refresh")
async def refresh_tab(
    req: TabRefreshRequest,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.refresh_tab(req)


# 清理指定或全部命名空间下的自建标签页（供退出钩子与 --stop 兜底）
@router.post("/cleanup")
async def cleanup_tabs(
    req: TabCleanupRequest | None = None,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.cleanup_tabs(req or TabCleanupRequest())
