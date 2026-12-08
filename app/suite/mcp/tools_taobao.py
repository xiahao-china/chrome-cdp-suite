# 淘宝商品查询、购物车与买家晒图 MCP 工具注册。

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from app.suite.mcp.server import SuiteMcpServices, call_http_tool, require_svc


# 向 MCPServer 注册淘宝健康、搜索、SKU、详情、订单、购物车与晒图 10 个工具
def register_taobao_tools(server: MCPServer, svc: SuiteMcpServices) -> None:
    @server.tool()
    async def taobao_health() -> dict[str, Any]:
        """查看淘宝 DOM 服务与共享 CDP 隧道就绪状态。"""
        return await require_svc(svc.taobao, "taobao_service").health()

    @server.tool()
    async def taobao_search(
        keyword: str, limit: int = 20, page: int = 1, sort: str = "default"
    ) -> dict[str, Any]:
        """在独立监督 Chrome 窗口内真实输入关键词搜索淘宝商品。"""
        tb = require_svc(svc.taobao, "taobao_service")
        return await call_http_tool(
            tb.search(keyword=keyword, limit=limit, page=page, sort=sort)
        )

    @server.tool()
    async def taobao_specs(item_id: str) -> dict[str, Any]:
        """查看淘宝商品 SKU 规格分组与选项。"""
        tb = require_svc(svc.taobao, "taobao_service")
        return await call_http_tool(tb.specs(item_id))

    @server.tool()
    async def taobao_detail(
        item_id: str,
        spec_id: str | None = None,
        labels: list[str] | None = None,
        use_default: bool = True,
        reviews: bool = False,
    ) -> dict[str, Any]:
        """在商品页点选指定规格并读取真实价格、库存、店铺 DSR 与可选评价。"""
        tb = require_svc(svc.taobao, "taobao_service")
        return await call_http_tool(
            tb.detail(
                item_id=item_id,
                spec_id=spec_id,
                labels=labels,
                use_default=use_default,
                reviews=reviews,
            )
        )

    @server.tool()
    async def taobao_shop_search(
        shop_ref: str, keyword: str, page: int = 1, pages: int = 1
    ) -> dict[str, Any]:
        """在指定淘宝店铺内搜索商品。"""
        tb = require_svc(svc.taobao, "taobao_service")
        return await call_http_tool(
            tb.shop_search(shop_ref=shop_ref, keyword=keyword, page=page, pages=pages)
        )

    @server.tool()
    async def taobao_orders(page: int = 1, pages: int = 1, tab: str = "all") -> dict[str, Any]:
        """查询已买到的宝贝订单记录（Chrome 已登录淘宝态）。"""
        tb = require_svc(svc.taobao, "taobao_service")
        return await call_http_tool(tb.orders(page=page, pages=pages, tab=tab))

    @server.tool()
    async def taobao_cart_list() -> dict[str, Any]:
        """查看当前淘宝购物车内容（只读）。"""
        tb = require_svc(svc.taobao, "taobao_service")
        return await call_http_tool(tb.cart_list())

    @server.tool()
    async def taobao_cart_add(
        item_id: str, sku_id: str | None = None, quantity: int = 1
    ) -> dict[str, Any]:
        """打开商品页点选规格并点击「加入购物车」。"""
        tb = require_svc(svc.taobao, "taobao_service")
        return await call_http_tool(
            tb.cart_add(item_id=item_id, sku_id=sku_id, quantity=quantity)
        )

    @server.tool()
    async def taobao_cart_remove(cart_id: str) -> dict[str, Any]:
        """在购物车页点击删除指定 cartId 条目（不可逆写操作）。"""
        tb = require_svc(svc.taobao, "taobao_service")
        return await call_http_tool(tb.cart_remove(cart_id))

    @server.tool()
    async def taobao_clear_risk_lock() -> dict[str, Any]:
        """显式清除淘宝本地风控锁（仅在用户在日常 Chrome 完成滑块/登录验证并确认恢复后调用）。"""
        tb = require_svc(svc.taobao, "taobao_service")
        return await call_http_tool(tb.clear_risk_lock())

    @server.tool()
    async def taobao_review_pictures(
        item_id: str,
        page: int = 1,
        page_size: int = 20,
        max_pages: int = 1,
        download: bool = False,
        compress: bool = True,
        max_edge: int = 1280,
        max_kb: int = 150,
        pack_zip: bool = False,
        max_images: int = 30,
    ) -> dict[str, Any]:
        """点击「评价 → 有图」抓取买家晒图链接，支持浏览器内读图压缩与 ZIP 打包喂给 Gemini。"""
        media_svc = require_svc(svc.taobao_media, "taobao_media_service")
        return await call_http_tool(
            media_svc.fetch_review_pictures(
                item_id=item_id,
                page=page,
                page_size=page_size,
                max_pages=max_pages,
                download=download,
                compress=compress,
                max_edge=max_edge,
                max_kb=max_kb,
                pack_zip=pack_zip,
                max_images=max_images,
            )
        )
