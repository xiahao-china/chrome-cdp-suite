# 统一调试与诊断路由：GET /api/v1/debug | /api/v1/debug/tabs | POST /reset-breaker | /probe

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from app.core.security import verify_token
from app.tunnel.api.deps import get_tunnel_service
from app.tunnel.schemas.tunnel import ProbeOriginRequest, ResetBreakerRequest
from app.tunnel.services.tunnel_service import TunnelService

router = APIRouter(prefix="/debug", dependencies=[Depends(verify_token)])


# 返回完整调试诊断全景（CDP 连接、各命名空间页签/冷却倒计时/熔断器、最近错误日志）
@router.get("")
async def debug_overview(
    error_limit: int = Query(default=30, ge=1, le=200),
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return svc.get_debug_overview(error_limit=error_limit)


# 列出所有或指定命名空间的自建标签页摘要
@router.get("/tabs")
async def debug_list_tabs(
    namespace: str | None = Query(default=None),
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return svc.list_tabs(namespace=namespace)


# 显式复位指定命名空间的防踢循环熔断器
@router.post("/reset-breaker")
async def debug_reset_breaker(
    req: ResetBreakerRequest,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.reset_breaker(req.namespace)


# 临时探测指定 origin 的连通性与页面标题
@router.post("/probe")
async def debug_probe_origin(
    req: ProbeOriginRequest,
    svc: TunnelService = Depends(get_tunnel_service),  # noqa: B008
) -> dict[str, Any]:
    return await svc.probe_origin(url=req.url, namespace=req.namespace)
