# 淘宝能力模块 Pydantic 请求模型定义

from __future__ import annotations

from pydantic import BaseModel, Field


# 商品搜索请求
class TaobaoSearchRequest(BaseModel):
    keyword: str = Field(min_length=1, max_length=120)
    limit: int = Field(default=20, ge=1, le=60)
    page: int = Field(default=1, ge=1, le=50)
    sort: str = Field(default="default")


# SKU 详情核价请求
class TaobaoDetailRequest(BaseModel):
    item_id: str = Field(min_length=1)
    spec_id: str | None = None
    labels: list[str] | None = None
    use_default: bool = True
    reviews: bool = False


# 店内搜索请求
class TaobaoShopSearchRequest(BaseModel):
    shop_ref: str = Field(min_length=1)
    keyword: str = Field(min_length=1, max_length=120)
    page: int = Field(default=1, ge=1, le=20)
    pages: int = Field(default=1, ge=1, le=5)


# 订单列表请求
class TaobaoOrdersRequest(BaseModel):
    page: int = Field(default=1, ge=1, le=50)
    pages: int = Field(default=1, ge=1, le=5)
    tab: str = Field(default="all")


# 加购请求（显式写操作）
class TaobaoCartAddRequest(BaseModel):
    item_id: str = Field(min_length=1)
    sku_id: str | None = None
    quantity: int = Field(default=1, ge=1, le=99)


# 删购请求（显式写操作）
class TaobaoCartRemoveRequest(BaseModel):
    cart_id: str = Field(min_length=1)
