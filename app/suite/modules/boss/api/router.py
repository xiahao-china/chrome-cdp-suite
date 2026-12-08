# BOSS 直聘模块路由（只读）：挂载于 /api/v1/boss/*

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.core.config import settings
from app.core.security import verify_token
from app.suite.modules.boss.api.schemas import (
    BossStatusResponse,
    JobDetailRequest,
    JobDetailResponse,
    JobSearchRequest,
    JobSearchResponse,
    RiskLockClearResponse,
)
from app.suite.modules.boss.risk.risk_lock import lock_status

router = APIRouter(prefix="/boss", tags=["BOSS"])


# 从 app.state 获取已初始化的 BOSS 服务实例，未就绪时返回 503
def _require_boss_service(request: Request):
    from fastapi import HTTPException

    svc = getattr(request.app.state, "boss_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="BOSS 模块服务尚未就绪")
    return svc


# 开放健康状态接口：返回 CDP 隧道、登录态摘要与风控锁状态
@router.get("/health", response_model=BossStatusResponse)
async def boss_health(request: Request) -> BossStatusResponse:
    svc = getattr(request.app.state, "boss_service", None)
    if svc is not None:
        return await svc.get_status()
    return BossStatusResponse(
        status="ok",
        cdp_connected=None,
        worker_ready=False,
        risk_lock=lock_status(settings.data_path),
    )


# 多维只读职位搜索
@router.post(
    "/jobs/search",
    response_model=JobSearchResponse,
    dependencies=[Depends(verify_token)],
)
async def boss_search_jobs(req: JobSearchRequest, request: Request) -> JobSearchResponse:
    svc = _require_boss_service(request)
    return await svc.search_jobs(req)


# 完整 JD 只读详情抓取
@router.post(
    "/jobs/detail",
    response_model=JobDetailResponse,
    dependencies=[Depends(verify_token)],
)
async def boss_get_job_detail(req: JobDetailRequest, request: Request) -> JobDetailResponse:
    svc = _require_boss_service(request)
    return await svc.get_job_detail(req)


# 显式清理本地风控锁（用户在日常 Chrome 完成安全验证后调用）
@router.post(
    "/risk-lock/clear",
    response_model=RiskLockClearResponse,
    dependencies=[Depends(verify_token)],
)
async def boss_clear_risk_lock(request: Request) -> RiskLockClearResponse:
    svc = _require_boss_service(request)
    return await svc.clear_risk_lock()
