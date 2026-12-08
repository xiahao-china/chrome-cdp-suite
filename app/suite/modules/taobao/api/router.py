# 淘宝能力模块路由：挂载于 /api/v1/taobao/*
# 全部基于独立监督窗口执行纯 DOM 操作，涵盖搜索、SKU 规格、详情、店铺搜索、订单、购物车与晒图。

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.security import verify_token
from app.suite.modules.taobao.api.schemas import (
    TaobaoCartAddRequest,
    TaobaoCartRemoveRequest,
    TaobaoDetailRequest,
    TaobaoOrdersRequest,
    TaobaoReviewPicturesRequest,
    TaobaoSearchRequest,
    TaobaoShopSearchRequest,
)

router = APIRouter(prefix="/taobao", tags=["Taobao"])


# 获取淘宝 DOM 服务实例，未初始化时返回 503
def _require_taobao_service(request: Request):
    svc = getattr(request.app.state, "taobao_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="淘宝模块服务尚未就绪")
    return svc


# 获取淘宝买家晒图媒体服务实例，未初始化时返回 503
def _require_taobao_media_service(request: Request):
    svc = getattr(request.app.state, "taobao_media_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="淘宝晒图服务尚未就绪")
    return svc


# 淘宝模块健康检查（免鉴权）：探测底层隧道连通性与登录态
@router.get("/health")
async def taobao_health(request: Request) -> dict[str, Any]:
    svc = getattr(request.app.state, "taobao_service", None)
    if svc is None:
        return {"ok": False, "detail": "淘宝模块未初始化"}
    return await svc.health()


# 全站关键词搜索商品列表（支持分页与排序方式）
@router.post("/search", dependencies=[Depends(verify_token)])
async def taobao_search(req: TaobaoSearchRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).search(
        keyword=req.keyword,
        limit=req.limit,
        page=req.page,
        sort=req.sort,
    )


# 获取指定商品（item_id）的全部 SKU 规格选项与价格映射
@router.get("/specs/{item_id}", dependencies=[Depends(verify_token)])
async def taobao_specs(item_id: str, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).specs(item_id)


# 获取商品详情信息（支持按 spec_id / labels 选定规格，以及附带抓取评论摘要）
@router.post("/detail", dependencies=[Depends(verify_token)])
async def taobao_detail(req: TaobaoDetailRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).detail(
        item_id=req.item_id,
        spec_id=req.spec_id,
        labels=req.labels,
        use_default=req.use_default,
        reviews=req.reviews,
    )


# 在指定店铺（shop_ref）内按关键词检索商品
@router.post("/shop-search", dependencies=[Depends(verify_token)])
async def taobao_shop_search(req: TaobaoShopSearchRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).shop_search(
        shop_ref=req.shop_ref,
        keyword=req.keyword,
        page=req.page,
        pages=req.pages,
    )


# 读取当前登录账号的已买到订单列表（支持分页与状态 Tab 筛选）
@router.post("/orders", dependencies=[Depends(verify_token)])
async def taobao_orders(req: TaobaoOrdersRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).orders(
        page=req.page,
        pages=req.pages,
        tab=req.tab,
    )


# 查看当前账号购物车商品列表
@router.get("/cart", dependencies=[Depends(verify_token)])
async def taobao_cart_list(request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).cart_list()


# 将指定商品及 SKU 加入购物车
@router.post("/cart/add", dependencies=[Depends(verify_token)])
async def taobao_cart_add(req: TaobaoCartAddRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).cart_add(
        item_id=req.item_id,
        sku_id=req.sku_id,
        quantity=req.quantity,
    )


# 从购物车中移出指定条目（cart_id）
@router.post("/cart/remove", dependencies=[Depends(verify_token)])
async def taobao_cart_remove(req: TaobaoCartRemoveRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).cart_remove(req.cart_id)


# 显式清除淘宝本地风控锁（用户在日常 Chrome 完成滑块/登录验证后调用）
@router.post("/risk-lock/clear", dependencies=[Depends(verify_token)])
async def taobao_clear_risk_lock(request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).clear_risk_lock()


# 抓取商品买家评价晒图（支持下载落盘、按尺寸/体积压缩与打包 ZIP）
@router.post("/reviews/pictures", dependencies=[Depends(verify_token)])
async def taobao_review_pictures(
    req: TaobaoReviewPicturesRequest, request: Request
) -> dict[str, Any]:
    return await _require_taobao_media_service(request).fetch_review_pictures(
        req.item_id,
        page=req.page,
        page_size=req.page_size,
        max_pages=req.max_pages,
        download=req.download,
        compress=req.compress,
        max_edge=req.max_edge,
        max_kb=req.max_kb,
        pack_zip=req.pack_zip,
        max_images=req.max_images,
    )
