# 淘宝 HTTP 兼容路由（挂载于 /compat/taobao）：
# 让现有 taobao-script-search 零代码改动即可接入共享隧道底座，
# 只需设置 TAOBAO_CDP_URL=http://127.0.0.1:19000/compat/taobao。
# 注意：POST /compat/taobao/shutdown 只清理 taobao 命名空间自己的标签页，绝不关闭共享底座！

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.core.security import verify_token
from app.tunnel.api.deps import get_taobao_compat_service
from app.tunnel.schemas.taobao import TaobaoCookieRequest, TaobaoFetchRequest, TaobaoMtopRequest
from app.tunnel.services.taobao_compat_service import TaobaoCompatService

router = APIRouter(prefix="/compat/taobao", tags=["compat-taobao"])


# GET /compat/taobao/health（免鉴权探活，兼容原 cdp_daemon.py /health）
@router.get("/health")
async def taobao_health(
    svc: TaobaoCompatService = Depends(get_taobao_compat_service),  # noqa: B008
) -> JSONResponse:
    status, payload = await svc.handle_health()
    return JSONResponse(status_code=status, content=payload)


# POST /compat/taobao/mtop（在淘宝/天猫 Worker 页执行 window.lib.mtop.request）
@router.post("/mtop", dependencies=[Depends(verify_token)])
async def taobao_mtop(
    req: TaobaoMtopRequest,
    svc: TaobaoCompatService = Depends(get_taobao_compat_service),  # noqa: B008
) -> JSONResponse:
    status, payload = await svc.handle_mtop(req)
    return JSONResponse(status_code=status, content=payload)


# POST /compat/taobao/fetch（page 临时页与 xhr 同域 base64 双模式）
@router.post("/fetch", dependencies=[Depends(verify_token)])
async def taobao_fetch(
    req: TaobaoFetchRequest,
    svc: TaobaoCompatService = Depends(get_taobao_compat_service),  # noqa: B008
) -> JSONResponse:
    status, payload = await svc.handle_fetch(req)
    return JSONResponse(status_code=status, content=payload)


# POST /compat/taobao/cookie（读取淘宝/天猫常驻页 document.cookie）
@router.post("/cookie", dependencies=[Depends(verify_token)])
async def taobao_cookie(
    req: TaobaoCookieRequest,
    svc: TaobaoCompatService = Depends(get_taobao_compat_service),  # noqa: B008
) -> JSONResponse:
    status, payload = await svc.handle_cookie(req)
    return JSONResponse(status_code=status, content=payload)


# POST /compat/taobao/shutdown（只清理 taobao 命名空间标签页，共享隧道底座继续常驻运行）
@router.post("/shutdown", dependencies=[Depends(verify_token)])
async def taobao_shutdown(
    svc: TaobaoCompatService = Depends(get_taobao_compat_service),  # noqa: B008
) -> JSONResponse:
    status, payload = await svc.handle_shutdown()
    return JSONResponse(status_code=status, content=payload)
