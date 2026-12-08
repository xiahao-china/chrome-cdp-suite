# 淘宝 HTTP 兼容层（/compat/taobao/*）的 Pydantic 请求模型，
# 与 taobao-script-search/src/core/cdp-transport.ts 协议字段 100% 对齐。

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


# POST /compat/taobao/mtop 请求体
class TaobaoMtopRequest(BaseModel):
    api: str = ""
    v: str = "1.0"
    data: dict[str, Any] | str = Field(default_factory=dict)
    method: str = "GET"
    needLogin: bool = False
    timeoutMs: int = Field(default=15000, ge=1000, le=120000)
    extraParams: dict[str, Any] = Field(default_factory=dict)
    domain: str = ""
    referer: str = ""


# POST /compat/taobao/fetch 请求体
class TaobaoFetchRequest(BaseModel):
    url: str = ""
    mode: Literal["page", "xhr"] = "page"
    method: str = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    timeoutMs: int = Field(default=20000, ge=1000, le=120000)


# POST /compat/taobao/cookie 请求体
class TaobaoCookieRequest(BaseModel):
    domain: str = "taobao"
