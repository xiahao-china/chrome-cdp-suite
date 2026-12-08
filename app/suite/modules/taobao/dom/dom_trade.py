# 淘宝订单列表与购物车读写 Playwright 页面交互流程

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException

from app.core.assets import load_js
from app.suite.modules.taobao.dom.risk import _TB_CHECK_RISK_JS, _check_tb_risk

_TB_EXTRACT_ORDERS_DOM_JS = load_js("taobao/orders.js")
_TB_EXTRACT_CART_DOM_JS = load_js("taobao/cart.js")

RunUiFn = Callable[..., Awaitable[dict[str, Any]]]
DetailFn = Callable[..., Awaitable[dict[str, Any]]]

_ORDERS_URL = "https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm"
_CART_URL = "https://cart.taobao.com/cart.htm"

_ORDER_TAB_LABELS = {
    "waitPay": "待付款",
    "waitSend": "待发货",
    "waitConfirm": "待收货",
    "waitRate": "待评价",
}

_CLICK_TAB_JS = (
    "(lbl) => { const el = Array.from(document.querySelectorAll('a, span, div'))"
    ".find((n) => (n.textContent || '').trim() === lbl); "
    "if (el) { el.click(); return true; } return false; }"
)

_QTY_PLUS_JS = (
    '() => { const btn = document.querySelector(\'[class*="addBtn"], '
    '.tb-increase, a.J_Plus, button[aria-label*="加"]\');'
    " if (btn) { btn.click(); return true; } return false; }"
)

_ADD_BAG_JS = (
    "() => { "
    "const clean = (s) => String(s || '').replace(/\\s+/g, '').trim(); "
    "const isVis = (el) => { "
    "  if (!el) return false; "
    "  const r = el.getBoundingClientRect(); "
    "  const st = getComputedStyle(el); "
    "  return r.width > 10 && r.height > 10 "
    "    && st.display !== 'none' && st.visibility !== 'hidden'; "
    "}; "
    "const cands = Array.from(document.querySelectorAll("
    "  'button, a, [role=\"button\"], [class*=\"addCart\"], [class*=\"add-cart\"], "
    "   [class*=\"addBag\"], [class*=\"AddCart\"], div, span'"
    ")).filter((el) => /^(加入购物车|加购物车|加入购物袋)$/.test("
    "  clean(el.innerText || el.textContent)) && isVis(el)); "
    "cands.sort((a, b) => { "
    "  const ra = a.getBoundingClientRect(); const rb = b.getBoundingClientRect(); "
    "  return (ra.width * ra.height) - (rb.width * rb.height); "
    "}); "
    "const hit = cands[0]; if (!hit) return false; "
    "const btn = hit.closest("
    "  'button, a, [role=\"button\"], [class*=\"Btn\"], [class*=\"btn\"], "
    "   [class*=\"Button\"], [class*=\"button\"]'"
    ") || hit; "
    "btn.scrollIntoView({block:'center'}); btn.click(); return true; }"
)

_CONFIRM_DEL_JS = (
    "() => { const btns = Array.from(document.querySelectorAll('button, a')); "
    "const ok = btns.find((el) => /^(确定|确认|删除)$/.test((el.textContent || '').trim())); "
    "if (ok) { ok.click(); return true; } return false; }"
)

# 打开真实「已买到的宝贝」页面并切换状态标签读取订单 DOM
async def run_orders(
    run_ui: RunUiFn,
    *,
    page: int = 1,
    pages: int = 1,
    tab: str = "all",
) -> dict[str, Any]:
    _ = pages
    actions: list[dict[str, Any]] = [
        {"type": "bring_to_front"},
        {"type": "goto", "url": _ORDERS_URL, "wait_until": "domcontentloaded"},
        {"type": "sleep", "ms": 1300},
    ]
    if tab in _ORDER_TAB_LABELS:
        actions.extend(
            [
                {"type": "evaluate", "expression": _CLICK_TAB_JS, "arg": _ORDER_TAB_LABELS[tab]},
                {"type": "sleep", "ms": 1000},
            ]
        )
    actions.extend(
        [
            {"type": "mouse_wheel", "dy": 600},
            {"type": "sleep", "ms": 400},
            {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
            {"type": "evaluate", "expression": _TB_EXTRACT_ORDERS_DOM_JS},
        ]
    )
    res = await run_ui(
        actions,
        url=_ORDERS_URL,
        capture_url_patterns=["queryboughtlist"],
        timeout_ms=45000,
    )
    results = res.get("results") or []
    _check_tb_risk(results[-2].get("result") if len(results) >= 2 else None)
    dom_orders = results[-1].get("result") if results else {}
    return {
        "ok": True,
        "operation": "orders",
        "data": {
            "page": page,
            "tab": tab,
            "orders": (dom_orders or {}).get("orders") or [],
        },
    }

# 打开真实购物车页面读取全部条目与价格 DOM
async def run_cart_list(run_ui: RunUiFn) -> dict[str, Any]:
    res = await run_ui(
        [
            {"type": "bring_to_front"},
            {"type": "goto", "url": _CART_URL, "wait_until": "domcontentloaded"},
            {"type": "sleep", "ms": 1400},
            {"type": "mouse_wheel", "dy": 650},
            {"type": "sleep", "ms": 450},
            {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
            {"type": "evaluate", "expression": _TB_EXTRACT_CART_DOM_JS},
        ],
        url=_CART_URL,
        capture_url_patterns=["mtop.trade.query.bag"],
        timeout_ms=45000,
        is_sensitive=True,
    )
    results = res.get("results") or []
    _check_tb_risk(results[-2].get("result") if len(results) >= 2 else None)
    dom_cart = results[-1].get("result") if results else {}
    return {
        "ok": True,
        "operation": "cart-list",
        "data": {
            "itemCount": (dom_cart or {}).get("count", 0),
            "items": (dom_cart or {}).get("items") or [],
        },
    }

# 打开商品页点选指定规格、数量并真实点击「加入购物车」按钮
async def run_cart_add(
    run_ui: RunUiFn,
    detail_fn: DetailFn,
    *,
    item_id: str,
    sku_id: str | None = None,
    quantity: int = 1,
) -> dict[str, Any]:
    clean_id = item_id.strip()
    detail_res = await detail_fn(
        item_id=clean_id,
        labels=[sku_id] if sku_id else None,
        use_default=True,
    )
    actions: list[dict[str, Any]] = [{"type": "bring_to_front"}]
    if quantity > 1:
        for _ in range(min(quantity - 1, 20)):
            actions.extend(
                [
                    {"type": "evaluate", "expression": _QTY_PLUS_JS},
                    {"type": "sleep", "ms": 180},
                ]
            )
    actions.extend(
        [
            {"type": "evaluate", "expression": _ADD_BAG_JS},
            {"type": "sleep", "ms": 1300},
            {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
        ]
    )
    res = await run_ui(
        actions,
        url=None,
        capture_url_patterns=["mtop.trade.addBag"],
        timeout_ms=45000,
        is_sensitive=True,
    )
    results = res.get("results") or []
    _check_tb_risk(results[-1].get("result") if results else None)
    clicked = bool(results[-3].get("result")) if len(results) >= 3 else False
    if not clicked:
        raise HTTPException(status_code=422, detail="未在商品页找到可点击的「加入购物车」按钮")
    return {
        "ok": True,
        "operation": "cart-add",
        "data": {
            "itemId": clean_id,
            "skuId": sku_id,
            "quantity": quantity,
            "clicked": clicked,
            "title": detail_res.get("data", {}).get("title"),
        },
    }

# 打开真实购物车页面找到条目并真实点击「删除」与确认框
async def run_cart_remove(run_ui: RunUiFn, cart_id: str) -> dict[str, Any]:
    cid = str(cart_id or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="cart_id 不能为空")
    res = await run_ui(
        [
            {"type": "bring_to_front"},
            {"type": "goto", "url": _CART_URL, "wait_until": "domcontentloaded"},
            {"type": "sleep", "ms": 1400},
            {"type": "evaluate", "expression": _TB_EXTRACT_CART_DOM_JS},
            {"type": "click", "selector": f'[data-cdp-cart-del="{cid}"]'},
            {"type": "sleep", "ms": 700},
            {"type": "evaluate", "expression": _CONFIRM_DEL_JS},
            {"type": "sleep", "ms": 900},
            {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
        ],
        url=_CART_URL,
        timeout_ms=45000,
        is_sensitive=True,
    )
    results = res.get("results") or []
    _check_tb_risk(results[-1].get("result") if results else None)
    return {
        "ok": True,
        "operation": "cart-remove",
        "data": {"cartId": cid, "removed": True},
    }
