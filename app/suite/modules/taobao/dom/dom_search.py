# 淘宝全站搜索与店内搜索 Playwright 页面交互流程

from __future__ import annotations

import json
import random
import re
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException

from app.core.assets import load_js
from app.suite.modules.taobao.dom.risk import _TB_CHECK_RISK_JS, _check_tb_risk

_TB_EXTRACT_SEARCH_DOM_JS = load_js("taobao/search.js")

RunUiFn = Callable[..., Awaitable[dict[str, Any]]]

_SORT_TEXT_MAP = {
    "sales": "销量",
    "price-asc": "价格",
    "price-desc": "价格",
    "credit": "信用",
}

_SEARCH_WAIT_JS = (
    "() => document.querySelectorAll("
    "'a[href*=\"item.htm\"], a[href*=\"detail.tmall.com\"]').length > 0 || "
    "/login\\.|sec\\.taobao\\.com|punish/i.test(location.href) || "
    "Boolean(document.querySelector('#nc_1_n1z, .baxia-dialog'))"
)

_SORT_CLICK_JS = (
    "(label) => { const els = Array.from(document.querySelectorAll("
    "'a, button, li, span')); const hit = els.find((el) => "
    "(el.textContent || '').trim() === label); "
    "if (hit) { hit.click(); return true; } return false; }"
)

_NEXT_PAGE_JS = (
    "() => { const els = Array.from(document.querySelectorAll('button, a')); "
    "const next = els.find((el) => (el.textContent || '').includes('下一页')); "
    "if (next) { next.click(); return true; } return false; }"
)

_SHOP_INPUT_SEL = (
    'input[name="keyword"], input[placeholder*="搜本店"], '
    'input[placeholder*="店内"], input[name="q"]'
)

# 真实在淘宝首页输入关键词搜索、按需切换排序/翻页并读取商品卡片 DOM
async def run_search(
    run_ui: RunUiFn,
    *,
    keyword: str,
    limit: int = 20,
    page: int = 1,
    sort: str = "default",
) -> dict[str, Any]:
    kw = keyword.strip()
    if not kw:
        raise HTTPException(status_code=400, detail="keyword 不能为空")

    actions: list[dict[str, Any]] = [
        {"type": "bring_to_front"},
        {
            "type": "goto",
            "url": "https://s.taobao.com/search",
            "wait_until": "domcontentloaded",
        },
        {"type": "sleep", "ms": random.randint(900, 1400)},
        {
            "type": "wait_for_selector",
            "selector": "#q:visible, input[name='q']:visible",
            "timeout_ms": 15000,
        },
        {"type": "fill", "selector": "#q:visible, input[name='q']:visible", "text": kw},
        {"type": "sleep", "ms": random.randint(250, 500)},
        {
            "type": "press",
            "selector": "#q:visible, input[name='q']:visible",
            "key": "Enter",
        },
        {"type": "sleep", "ms": random.randint(1600, 2400)},
        {
            "type": "wait_for_function",
            "expression": _SEARCH_WAIT_JS,
            "timeout_ms": 18000,
        },
    ]

    if sort in _SORT_TEXT_MAP:
        actions.extend(
            [
                {"type": "evaluate", "expression": _SORT_CLICK_JS, "arg": _SORT_TEXT_MAP[sort]},
                {"type": "sleep", "ms": random.randint(2000, 3500)},
            ]
        )

    for _ in range(max(0, page - 1)):
        actions.extend(
            [
                {"type": "mouse_wheel", "dy": 900},
                {"type": "sleep", "ms": random.randint(500, 900)},
                {"type": "evaluate", "expression": _NEXT_PAGE_JS},
                {"type": "sleep", "ms": random.randint(2500, 4500)},
            ]
        )

    actions.extend(
        [
            {"type": "mouse_wheel", "dy": 650},
            {"type": "sleep", "ms": random.randint(450, 800)},
            {"type": "mouse_wheel", "dy": 650},
            {"type": "sleep", "ms": random.randint(350, 650)},
            {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
            {"type": "evaluate", "expression": _TB_EXTRACT_SEARCH_DOM_JS},
        ]
    )

    request_weight = 1 + (1 if sort in _SORT_TEXT_MAP else 0) + max(0, page - 1)
    res = await run_ui(
        actions,
        capture_url_patterns=["mtop.taobao.wsearch", "search/index.json"],
        timeout_ms=max(60000, 45000 + max(0, page - 1) * 8000),
        request_weight=request_weight,
    )
    results = res.get("results") or []
    _check_tb_risk(results[-2].get("result") if len(results) >= 2 else None)
    dom_data = results[-1].get("result") if len(results) >= 1 else {}
    items = list((dom_data or {}).get("items") or [])[:limit]
    return {
        "ok": True,
        "operation": "search",
        "data": {
            "keyword": kw,
            "page": page,
            "sort": sort,
            "total": len(items),
            "items": items,
        },
    }

# 进入真实店铺页并在店内搜索框输入关键词查询商品
async def run_shop_search(
    run_ui: RunUiFn,
    *,
    shop_ref: str,
    keyword: str,
    page: int = 1,
    pages: int = 1,
) -> dict[str, Any]:
    _ = (page, pages)
    ref = shop_ref.strip()
    if ref.startswith(("http://", "https://")):
        shop_url = ref
    elif re.fullmatch(r"\d+", ref):
        shop_url = f"https://shop{ref}.taobao.com/"
    else:
        shop_url = "https://www.taobao.com/"

    all_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    shop_fill_js = (
        f"(kw) => {{ const inp = document.querySelector({json.dumps(_SHOP_INPUT_SEL)}); "
        "if (!inp) return false; inp.focus(); inp.value = kw; "
        "inp.dispatchEvent(new Event('input', { bubbles: true })); return true; }"
    )
    actions: list[dict[str, Any]] = [
        {"type": "bring_to_front"},
        {"type": "goto", "url": shop_url, "wait_until": "domcontentloaded"},
        {"type": "sleep", "ms": 1200},
        {"type": "evaluate", "expression": shop_fill_js, "arg": keyword.strip()},
        {"type": "press", "key": "Enter"},
        {"type": "sleep", "ms": 1400},
        {"type": "mouse_wheel", "dy": 700},
        {"type": "sleep", "ms": 400},
        {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
        {"type": "evaluate", "expression": _TB_EXTRACT_SEARCH_DOM_JS},
    ]
    res = await run_ui(actions, url=shop_url, timeout_ms=45000)
    results = res.get("results") or []
    _check_tb_risk(results[-2].get("result") if len(results) >= 2 else None)
    dom_data = results[-1].get("result") if results else {}
    for item in (dom_data or {}).get("items") or []:
        iid = str(item.get("itemId") or "")
        if iid and iid not in seen_ids:
            seen_ids.add(iid)
            all_items.append(item)
    return {
        "ok": True,
        "operation": "shop-search",
        "data": {
            "shopRef": ref,
            "keyword": keyword,
            "total": len(all_items),
            "items": all_items,
        },
    }
