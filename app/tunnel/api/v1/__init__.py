# 聚合 /api/v1 下全部通用隧道原语与调试路由

from __future__ import annotations

from fastapi import APIRouter

from app.tunnel.api.v1 import debug, health, page, tabs

api_router = APIRouter()
api_router.include_router(health.router, tags=["health"])
api_router.include_router(tabs.router, tags=["tabs"])
api_router.include_router(page.router, tags=["page"])
api_router.include_router(debug.router, tags=["debug"])
