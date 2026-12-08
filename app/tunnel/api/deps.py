# FastAPI 依赖注入：从 app.state 获取已初始化的隧道服务与淘宝兼容服务

from __future__ import annotations

from fastapi import HTTPException, Request

from app.tunnel.services.taobao_compat_service import TaobaoCompatService
from app.tunnel.services.tunnel_service import TunnelService


# 获取通用隧道与调试业务服务；未初始化时返回 503
def get_tunnel_service(request: Request) -> TunnelService:
    svc = getattr(request.app.state, "tunnel_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="TunnelService 尚未初始化")
    return svc


# 获取淘宝 HTTP 兼容服务；未初始化时返回 503
def get_taobao_compat_service(request: Request) -> TaobaoCompatService:
    svc = getattr(request.app.state, "taobao_compat_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="TaobaoCompatService 尚未初始化")
    return svc
