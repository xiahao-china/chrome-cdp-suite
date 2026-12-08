# 健康探活接口：GET /api/v1/health（免 Bearer 鉴权，供客户端启动探测与 --status 使用）

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from app.tunnel.api.deps import get_tunnel_service
from app.tunnel.services.tunnel_service import TunnelService

router = APIRouter()


# 快速返回底座在线状态、CDP 连通性与各命名空间摘要
@router.get("/health")
async def health(svc: TunnelService = Depends(get_tunnel_service)) -> dict[str, Any]:  # noqa: B008
    return svc.get_health()
