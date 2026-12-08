# 淘宝商品规格与详情页核价 Playwright 页面交互流程

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from app.core.assets import load_js
from app.suite.modules.taobao.dom.risk import (
    _TB_CHECK_RISK_JS,
    _check_tb_risk,
    _extract_sku_from_passive,
    _pick_captured_payloads,
)

_TB_EXTRACT_ITEM_DOM_JS = load_js("taobao/item_sku.js")

RunUiFn = Callable[..., Awaitable[dict[str, Any]]]

_ITEM_WAIT_JS = (
    '() => Boolean(document.querySelector(\'h1, [class*="mainTitle"], '
    '[class*="skuItem"], #nc_1_n1z, .baxia-dialog\'))'
)

_REVIEW_TAB_JS = (
    "() => { const els = Array.from("
    "document.querySelectorAll('[role=\"tab\"], a, button, span')); "
    "const tab = els.find((el) => "
    "/评价|累计评价|宝贝评价/.test((el.textContent || '').trim())); "
    "if (tab) { tab.click(); return true; } return false; }"
)

# 打开真实商品详情页并读取渲染出的 SKU 规格分组 DOM
async def run_specs(run_ui: RunUiFn, item_id: str) -> dict[str, Any]:
    clean_id = item_id.strip()
    item_url = f"https://item.taobao.com/item.htm?id={clean_id}"
    res = await run_ui(
        [
            {"type": "bring_to_front"},
            {"type": "goto", "url": item_url, "wait_until": "domcontentloaded"},
            {"type": "sleep", "ms": 1200},
            {
                "type": "wait_for_function",
                "expression": _ITEM_WAIT_JS,
                "timeout_ms": 18000,
            },
            {"type": "mouse_wheel", "dy": 320},
            {"type": "sleep", "ms": 400},
            {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
            {"type": "evaluate", "expression": _TB_EXTRACT_ITEM_DOM_JS},
        ],
        url=item_url,
        capture_url_patterns=["mtop.taobao.pcdetail.data.get", "mtop.taobao.detail.getdetail"],
        timeout_ms=45000,
    )
    results = res.get("results") or []
    _check_tb_risk(results[-2].get("result") if len(results) >= 2 else None)
    dom_item = results[-1].get("result") if len(results) >= 1 else {}
    passive = _extract_sku_from_passive(_pick_captured_payloads(res, "detail"))
    return {
        "ok": True,
        "operation": "specs",
        "data": {
            "itemId": clean_id,
            "title": (dom_item or {}).get("title"),
            "priceText": (dom_item or {}).get("priceText"),
            "groups": (dom_item or {}).get("groups") or [],
            "passiveSku": passive,
        },
    }

# 在真实商品详情页点击指定规格选项并读取更新后价格、库存、店铺信息与可选评论
async def run_detail(
    run_ui: RunUiFn,
    *,
    item_id: str,
    spec_id: str | None = None,
    labels: list[str] | None = None,
    use_default: bool = True,
    reviews: bool = False,
) -> dict[str, Any]:
    clean_id = item_id.strip()
    item_url = f"https://item.taobao.com/item.htm?id={clean_id}"
    actions: list[dict[str, Any]] = [
        {"type": "bring_to_front"},
        {"type": "goto", "url": item_url, "wait_until": "domcontentloaded"},
        {"type": "sleep", "ms": 1200},
        {
            "type": "wait_for_function",
            "expression": _ITEM_WAIT_JS,
            "timeout_ms": 18000,
        },
        {"type": "mouse_wheel", "dy": 280},
        {"type": "sleep", "ms": 350},
        {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
        {"type": "evaluate", "expression": _TB_EXTRACT_ITEM_DOM_JS},
    ]

    first_res = await run_ui(
        actions,
        url=item_url,
        capture_url_patterns=["mtop.taobao.pcdetail.data.get", "mtop.taobao.detail.getdetail"],
        timeout_ms=45000,
    )
    first_results = first_res.get("results") or []
    _check_tb_risk(first_results[-2].get("result") if len(first_results) >= 2 else None)
    item_dom = first_results[-1].get("result") if first_results else {}

    wanted_labels = [str(x).strip() for x in (labels or []) if str(x).strip()]
    if not wanted_labels and spec_id:
        wanted_labels = [spec_id.strip()]
    if not wanted_labels and use_default:
        for grp in (item_dom or {}).get("groups") or []:
            vals = [v for v in (grp.get("values") or []) if not v.get("disabled")]
            if vals and not any(v.get("selected") for v in vals):
                wanted_labels.append(vals[0]["label"])

    follow_actions: list[dict[str, Any]] = [{"type": "bring_to_front"}]
    for target_lbl in wanted_labels:
        # 定位并依次点选匹配的规格按钮
        for grp in (item_dom or {}).get("groups") or []:
            hit = next(
                (
                    v
                    for v in grp.get("values") or []
                    if v.get("label") == target_lbl or target_lbl in str(v.get("label") or "")
                ),
                None,
            )
            if hit and hit.get("marker"):
                follow_actions.extend(
                    [
                        {
                            "type": "click",
                            "selector": f'[data-cdp-sku-opt="{hit["marker"]}"]',
                            "force": True,
                        },
                        {"type": "sleep", "ms": 500},
                    ]
                )
                break

    if reviews:
        follow_actions.extend(
            [
                {"type": "evaluate", "expression": _REVIEW_TAB_JS},
                {"type": "sleep", "ms": 1100},
                {"type": "mouse_wheel", "dy": 500},
                {"type": "sleep", "ms": 400},
            ]
        )

    if len(follow_actions) > 1:
        follow_actions.extend(
            [
                {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
                {"type": "evaluate", "expression": _TB_EXTRACT_ITEM_DOM_JS},
            ]
        )
        res2 = await run_ui(
            follow_actions,
            url=None,
            capture_url_patterns=[
                "mtop.taobao.pcdetail.data.get",
                "mtop.taobao.rate.detaillist.get",
            ],
            timeout_ms=45000,
        )
        res2_list = res2.get("results") or []
        _check_tb_risk(res2_list[-2].get("result") if len(res2_list) >= 2 else None)
        item_dom = res2_list[-1].get("result") if res2_list else item_dom
        passive = _extract_sku_from_passive(_pick_captured_payloads(res2, "detail"))
    else:
        passive = _extract_sku_from_passive(_pick_captured_payloads(first_res, "detail"))

    return {
        "ok": True,
        "operation": "detail",
        "data": {
            "itemId": clean_id,
            "url": (item_dom or {}).get("href") or item_url,
            "isTmall": bool((item_dom or {}).get("isTmall")),
            "title": (item_dom or {}).get("title"),
            "priceText": (item_dom or {}).get("priceText"),
            "stockText": (item_dom or {}).get("stockText"),
            "shopName": (item_dom or {}).get("shopName"),
            "dsr": (item_dom or {}).get("dsr") or [],
            "groups": (item_dom or {}).get("groups") or [],
            "reviews": (item_dom or {}).get("reviews") or [] if reviews else [],
            "passiveSku": passive,
        },
    }
