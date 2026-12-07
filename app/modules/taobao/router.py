# 淘宝能力模块路由：挂载于 /api/v1/taobao/*

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app.core.security import verify_token
from app.modules.taobao.schemas import (
    TaobaoCartAddRequest,
    TaobaoCartRemoveRequest,
    TaobaoDetailRequest,
    TaobaoOrdersRequest,
    TaobaoReviewPicturesRequest,
    TaobaoSearchRequest,
    TaobaoShopSearchRequest,
)

router = APIRouter(prefix="/taobao", tags=["Taobao"])


def _require_taobao_service(request: Request):
    svc = getattr(request.app.state, "taobao_cli_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="淘宝模块服务尚未就绪")
    return svc


def _require_taobao_media_service(request: Request):
    svc = getattr(request.app.state, "taobao_media_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="淘宝晒图服务尚未就绪")
    return svc


@router.get("/health")
async def taobao_health(request: Request) -> dict[str, Any]:
    svc = getattr(request.app.state, "taobao_cli_service", None)
    if svc is None:
        return {"ok": False, "detail": "淘宝模块未初始化"}
    return await svc.health()


@router.post("/search", dependencies=[Depends(verify_token)])
async def taobao_search(req: TaobaoSearchRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).search(
        keyword=req.keyword,
        limit=req.limit,
        page=req.page,
        sort=req.sort,
    )


@router.get("/specs/{item_id}", dependencies=[Depends(verify_token)])
async def taobao_specs(item_id: str, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).specs(item_id)


@router.post("/detail", dependencies=[Depends(verify_token)])
async def taobao_detail(req: TaobaoDetailRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).detail(
        item_id=req.item_id,
        spec_id=req.spec_id,
        labels=req.labels,
        use_default=req.use_default,
        reviews=req.reviews,
    )


@router.post("/shop-search", dependencies=[Depends(verify_token)])
async def taobao_shop_search(req: TaobaoShopSearchRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).shop_search(
        shop_ref=req.shop_ref,
        keyword=req.keyword,
        page=req.page,
        pages=req.pages,
    )


@router.post("/orders", dependencies=[Depends(verify_token)])
async def taobao_orders(req: TaobaoOrdersRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).orders(
        page=req.page,
        pages=req.pages,
        tab=req.tab,
    )


@router.get("/cart", dependencies=[Depends(verify_token)])
async def taobao_cart_list(request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).cart_list()


@router.post("/cart/add", dependencies=[Depends(verify_token)])
async def taobao_cart_add(req: TaobaoCartAddRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).cart_add(
        item_id=req.item_id,
        sku_id=req.sku_id,
        quantity=req.quantity,
    )


@router.post("/cart/remove", dependencies=[Depends(verify_token)])
async def taobao_cart_remove(req: TaobaoCartRemoveRequest, request: Request) -> dict[str, Any]:
    return await _require_taobao_service(request).cart_remove(req.cart_id)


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
