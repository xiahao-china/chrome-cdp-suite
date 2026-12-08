# 淘宝纯 Playwright 页面交互服务 Facade（零 MTOP SDK / 零 Node CLI 子进程 / 零裸 httpx）：
# 所有能力均在独立监督 Chrome 窗口的 `taobao` 命名空间标签页中通过真实点击、输入、
# 滚动与 DOM 读取完成，同时在交互期间被动监听页面自己触发的渲染响应作为结构化补充。

from __future__ import annotations

from contextlib import suppress
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.client.tunnel_client import TunnelClient, TunnelClientError
from app.modules.taobao.dom_item import _TB_EXTRACT_ITEM_DOM_JS, run_detail, run_specs
from app.modules.taobao.dom_search import (
    _TB_EXTRACT_SEARCH_DOM_JS,
    run_search,
    run_shop_search,
)
from app.modules.taobao.dom_trade import (
    _TB_EXTRACT_CART_DOM_JS,
    _TB_EXTRACT_ORDERS_DOM_JS,
    run_cart_add,
    run_cart_list,
    run_cart_remove,
    run_orders,
)
from app.modules.taobao.risk import (
    _TB_CHECK_RISK_JS,
    _check_tb_risk,
    _extract_sku_from_passive,
    _pick_captured_payloads,
)

__all__ = [
    "TaobaoDomService",
    "_TB_CHECK_RISK_JS",
    "_TB_EXTRACT_SEARCH_DOM_JS",
    "_TB_EXTRACT_ITEM_DOM_JS",
    "_TB_EXTRACT_ORDERS_DOM_JS",
    "_TB_EXTRACT_CART_DOM_JS",
    "_check_tb_risk",
    "_pick_captured_payloads",
    "_extract_sku_from_passive",
]

# 纯 Playwright 页面操作驱动的淘宝业务服务（替代 MTOP SDK / Node CLI）
class TaobaoDomService:
    NAMESPACE = "taobao"
    SESSION_KEY = "taobao:main"

    # 注入共享隧道客户端与运行时目录
    def __init__(
        self,
        *,
        tunnel_client: TunnelClient | None,
        runtime_dir: Path | None = None,
    ) -> None:
        self.tunnel_client = tunnel_client
        self.runtime_dir = (runtime_dir or (Path("data") / "taobao_runtime")).resolve()

    # 校验并返回已注入的 TunnelClient，未初始化时返回 503
    def _require_client(self) -> TunnelClient:
        if self.tunnel_client is None:
            raise HTTPException(
                status_code=503, detail="tunnel_client 未初始化，无法执行淘宝页面操作"
            )
        return self.tunnel_client

    # 统一封装对 taobao:main 页签的批量 DOM 交互与被动抓包调用
    async def _run_ui(
        self,
        actions: list[dict[str, Any]],
        *,
        url: str | None = "https://www.taobao.com/",
        capture_url_patterns: list[str] | None = None,
        timeout_ms: int = 45000,
        is_sensitive: bool = False,
    ) -> dict[str, Any]:
        client = self._require_client()
        try:
            return await client.interact(
                namespace=self.NAMESPACE,
                session_key=self.SESSION_KEY,
                url=url,
                actions=actions,
                timeout_ms=timeout_ms,
                capture_url_patterns=capture_url_patterns,
                bring_to_front=True,
                is_sensitive=is_sensitive,
                skip_pace=False,
            )
        except TunnelClientError as exc:
            raise HTTPException(status_code=502, detail=f"淘宝页面交互失败: {exc}") from exc

    # 检查淘宝模块与共享 CDP 隧道就绪度（零外网请求）
    async def health(self) -> dict[str, Any]:
        cdp_connected = False
        if self.tunnel_client is not None:
            with suppress(Exception):
                cdp_connected = await self.tunnel_client.is_alive()
        return {
            "ok": cdp_connected,
            "mode": "playwright_dom",
            "cdp_connected": cdp_connected,
            "namespace": self.NAMESPACE,
        }

    # 真实在淘宝首页输入关键词搜索、按需切换排序/翻页并读取商品卡片 DOM
    async def search(
        self,
        *,
        keyword: str,
        limit: int = 20,
        page: int = 1,
        sort: str = "default",
    ) -> dict[str, Any]:
        return await run_search(
            self._run_ui,
            keyword=keyword,
            limit=limit,
            page=page,
            sort=sort,
        )

    # 打开真实商品详情页并读取渲染出的 SKU 规格分组 DOM
    async def specs(self, item_id: str) -> dict[str, Any]:
        return await run_specs(self._run_ui, item_id)

    # 在真实商品详情页点击指定规格选项并读取更新后价格、库存、店铺信息与可选评论
    async def detail(
        self,
        *,
        item_id: str,
        spec_id: str | None = None,
        labels: list[str] | None = None,
        use_default: bool = True,
        reviews: bool = False,
    ) -> dict[str, Any]:
        return await run_detail(
            self._run_ui,
            item_id=item_id,
            spec_id=spec_id,
            labels=labels,
            use_default=use_default,
            reviews=reviews,
        )

    # 进入真实店铺页并在店内搜索框输入关键词查询商品
    async def shop_search(
        self,
        *,
        shop_ref: str,
        keyword: str,
        page: int = 1,
        pages: int = 1,
    ) -> dict[str, Any]:
        return await run_shop_search(
            self._run_ui,
            shop_ref=shop_ref,
            keyword=keyword,
            page=page,
            pages=pages,
        )

    # 打开真实「已买到的宝贝」页面并切换状态标签读取订单 DOM
    async def orders(self, *, page: int = 1, pages: int = 1, tab: str = "all") -> dict[str, Any]:
        return await run_orders(self._run_ui, page=page, pages=pages, tab=tab)

    # 打开真实购物车页面读取全部条目与价格 DOM
    async def cart_list(self) -> dict[str, Any]:
        return await run_cart_list(self._run_ui)

    # 打开商品页点选指定规格、数量并真实点击「加入购物车」按钮
    async def cart_add(
        self, *, item_id: str, sku_id: str | None = None, quantity: int = 1
    ) -> dict[str, Any]:
        return await run_cart_add(
            self._run_ui,
            self.detail,
            item_id=item_id,
            sku_id=sku_id,
            quantity=quantity,
        )

    # 打开真实购物车页面找到条目并真实点击「删除」与确认框
    async def cart_remove(self, cart_id: str) -> dict[str, Any]:
        return await run_cart_remove(self._run_ui, cart_id)
