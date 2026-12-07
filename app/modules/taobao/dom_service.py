# 淘宝纯 Playwright 页面交互服务（零 MTOP SDK / 零 Node CLI 子进程 / 零裸 httpx）：
# 所有能力均在独立监督 Chrome 窗口的 `taobao` 命名空间标签页中通过真实点击、输入、
# 滚动与 DOM 读取完成，同时在交互期间被动监听页面自己触发的渲染响应作为结构化补充。

from __future__ import annotations

import json
import re
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import HTTPException

from app.client.tunnel_client import TunnelClient, TunnelClientError

_TB_CHECK_RISK_JS = r"""
() => {
    const href = location.href || '';
    const title = document.title || '';
    const hasLogin = /login\.(taobao|tmall)\.com/i.test(href);
    const sliderSel = [
        '#nc_1_n1z', '.baxia-dialog', '#baxia-dialog-content', '.nc-container', '.sufei-dialog'
    ].join(', ');
    const hasSlider = Boolean(
        /sec\.taobao\.com|punish|deny\.html/i.test(href) || document.querySelector(sliderSel)
    );
    return { href, title, hasLogin, hasSlider };
}
"""

_TB_EXTRACT_SEARCH_DOM_JS = r"""
() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const rootSel = '[class*="Content--content"], [class*="contentInner"], #mainsrp-itemlist';
    const root = document.querySelector(rootSel) || document;
    const linkSel = 'a[href*="item.htm"], a[href*="detail.tmall.com"]';
    const links = Array.from(root.querySelectorAll(linkSel));
    const seen = new Set();
    const items = [];
    for (const a of links) {
        const href = a.getAttribute('href') || '';
        if (href.includes('xxc=home_recommend')) continue;
        const m = /[?&]id=(\d+)/.exec(href);
        if (!m) continue;
        const itemId = m[1];
        if (seen.has(itemId)) continue;
        const cardSel = '[class*="doubleCardWrapper"], [class*="card--"], '
            + '[class*="item--"], .item, li';
        const card = a.closest(cardSel) || a;
        const cardText = clean(card.innerText || card.textContent || '');
        if (!cardText || cardText.length < 4) continue;
        seen.add(itemId);

        const titleEl = card.querySelector('[class*="title--"], [class*="Title--"], .title');
        let title = titleEl ? clean(titleEl.textContent) : '';
        if (!title) {
            title = clean(a.getAttribute('title') || a.textContent || '').slice(0, 100);
        }

        const priceMatch = /(?:¥|￥)\s*([0-9]+(?:\.[0-9]+)?)/.exec(cardText);
        const price = priceMatch ? priceMatch[1] : null;

        const salesSel = '[class*="realSales"], [class*="deal"], [class*="sales"]';
        const salesEl = card.querySelector(salesSel);
        const sales = salesEl ? clean(salesEl.textContent) : null;

        const shopSel = '[class*="shopNameText"], [class*="shopName"], .shop a';
        const shopEl = card.querySelector(shopSel);
        const shopName = shopEl ? clean(shopEl.textContent) : null;

        const imgEl = card.querySelector('img');
        const pic = imgEl
            ? imgEl.getAttribute('src') || imgEl.getAttribute('data-src') || ''
            : '';

        items.push({
            itemId,
            title,
            price,
            sales,
            shopName,
            pic: pic.startsWith('//') ? 'https:' + pic : pic,
            url: href.startsWith('//') ? 'https:' + href : href,
            isTmall: href.includes('tmall.com') || cardText.includes('天猫'),
        });
    }
    return { href: location.href, count: items.length, items };
}
"""

_TB_EXTRACT_ITEM_DOM_JS = r"""
() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const pickTxt = (sels) => {
        for (const s of sels) {
            const el = document.querySelector(s);
            if (el) {
                const t = clean(el.innerText || el.textContent || '');
                if (t) return t;
            }
        }
        return '';
    };
    const title = pickTxt([
        '[class*="mainTitle"]',
        '[class*="ItemTitle--"] h1',
        'h1[class*="title"]',
        '.tb-main-title',
        'h1',
    ]);
    const priceText = pickTxt([
        '[class*="highlightPrice"] [class*="text"]',
        '[class*="priceText"]',
        '[class*="SecurityPrice"] [class*="text"]',
        '.tm-price',
        '.tb-rmb-num',
        '[class*="Price--"] [class*="text"]',
    ]);
    const stockText = pickTxt([
        '[class*="quantity"] [class*="stock"]',
        '[class*="Stock--"]',
        '#J_EmStock',
        '#J_SpanStock',
    ]);
    const shopName = pickTxt([
        '[class*="shopName"]',
        '[class*="ShopHeader"] [class*="title"]',
        '.tb-shop-name a',
        '.slogo-shopname',
    ]);

    document
        .querySelectorAll('[data-cdp-sku-opt]')
        .forEach((el) => el.removeAttribute('data-cdp-sku-opt'));
    const skuGroupSel = [
        '[class*="skuItem--"]',
        '[class*="SkuContent--"] [class*="skuItem"]',
        '.J_TSaleProp',
        'dl[class*="sku"]',
    ].join(', ');
    const groupNodes = Array.from(document.querySelectorAll(skuGroupSel));
    const groups = [];
    groupNodes.forEach((grp, gIdx) => {
        const gLabelSel = '[class*="labelText"], [class*="propName"], dt, [class*="skuTitle"]';
        const gLabelEl = grp.querySelector(gLabelSel);
        const groupName = gLabelEl
            ? clean(gLabelEl.textContent).replace(/[：:]\s*$/, '')
            : `规格${gIdx + 1}`;
        const optSel = '[class*="valueItem"], li[data-value], button, [role="option"]';
        const optEls = Array.from(grp.querySelectorAll(optSel)).filter((el) => {
            const txt = clean(el.textContent);
            return txt.length > 0 && txt.length < 120;
        });
        const values = [];
        optEls.forEach((opt, vIdx) => {
            const marker = `${gIdx}_${vIdx}`;
            opt.setAttribute('data-cdp-sku-opt', marker);
            const cls = String(opt.className || '');
            const selected =
                /select|active|current|checked/i.test(cls) ||
                opt.getAttribute('aria-checked') === 'true' ||
                opt.getAttribute('aria-selected') === 'true';
            const disabled =
                /disabled|outOfStock/i.test(cls) ||
                opt.hasAttribute('disabled') ||
                opt.getAttribute('aria-disabled') === 'true';
            values.push({
                marker,
                label: clean(opt.textContent),
                selected,
                disabled,
                dataValue: opt.getAttribute('data-value') || null,
            });
        });
        if (values.length > 0) {
            groups.push({ groupIndex: gIdx, name: groupName, values });
        }
    });

    const dsrSel = '[class*="shopScore"], [class*="dsr"], .shopdsr-item';
    const dsrNodes = Array.from(document.querySelectorAll(dsrSel))
        .map((el) => clean(el.textContent))
        .filter(Boolean);

    const rvSel = '[class*="Comment--"], [class*="rate-grid"] tr, [class*="ReviewItem"]';
    const reviews = Array.from(document.querySelectorAll(rvSel))
        .slice(0, 15)
        .map((el) => clean(el.innerText || el.textContent || ''))
        .filter((t) => t.length > 4);

    return {
        href: location.href,
        isTmall: location.hostname.includes('tmall.com'),
        title,
        priceText,
        stockText,
        shopName,
        dsr: dsrNodes,
        groups,
        reviews,
    };
}
"""

_TB_EXTRACT_ORDERS_DOM_JS = r"""
() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const boxSel = '.js-order-container, [class*="trade-order-main"], [data-id][class*="order"]';
    const containers = Array.from(document.querySelectorAll(boxSel));
    const orders = [];
    for (const box of containers) {
        const text = clean(box.innerText || box.textContent || '');
        if (!text) continue;
        const oidMatch = /(\d{14,22})/.exec(text);
        const orderId = oidMatch ? oidMatch[1] : (box.getAttribute('data-id') || '');
        const itemSel = 'a[href*="item.htm"], a[href*="detail.tmall.com"]';
        const itemLinks = Array.from(box.querySelectorAll(itemSel));
        const items = [];
        const seenTitle = new Set();
        for (const a of itemLinks) {
            const title = clean(a.textContent || a.getAttribute('title') || '');
            if (!title || seenTitle.has(title)) continue;
            seenTitle.add(title);
            const href = a.getAttribute('href') || '';
            const im = /[?&]id=(\d+)/.exec(href);
            items.push({ itemId: im ? im[1] : null, title, url: href });
        }
        orders.push({
            orderId,
            summaryText: text.slice(0, 400),
            items,
        });
    }
    return { href: location.href, count: orders.length, orders };
}
"""

_TB_EXTRACT_CART_DOM_JS = r"""
() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    document
        .querySelectorAll('[data-cdp-cart-del]')
        .forEach((el) => el.removeAttribute('data-cdp-cart-del'));
    const rowSel = [
        '[class*="trade-cart-item"]',
        '.item-holder',
        '[class*="cartItem--"]',
        '[id^="J_Item_"]',
    ].join(', ');
    const rows = Array.from(document.querySelectorAll(rowSel));
    const items = [];
    rows.forEach((row, idx) => {
        const text = clean(row.innerText || row.textContent || '');
        if (!text) return;
        const link = row.querySelector('a[href*="item.htm"], a[href*="detail.tmall.com"]');
        const href = link ? (link.getAttribute('href') || '') : '';
        const idMatch = /[?&]id=(\d+)/.exec(href);
        const itemId = idMatch ? idMatch[1] : null;
        const rawId =
            row.getAttribute('data-cartid') ||
            (row.id ? row.id.replace(/^J_Item_/, '') : '') ||
            row.getAttribute('data-id') ||
            '';
        const cartId = /^\d+$/.test(rawId) ? rawId : (itemId || String(idx));
        const titleEl = row.querySelector('[class*="itemTitle"], .item-title, a[title]');
        const fallbackTitle = clean(link?.textContent || '');
        const title = titleEl
            ? clean(titleEl.textContent || titleEl.getAttribute('title') || '')
            : fallbackTitle;
        const skuEl = row.querySelector('[class*="skuInfo"], .sku-line, [class*="prop"]');
        const skuText = skuEl ? clean(skuEl.textContent) : null;
        const priceMatch = /(?:¥|￥)\s*([0-9]+(?:\.[0-9]+)?)/.exec(text);
        const qtyInput = row.querySelector('input[type="text"], input.text-amount');
        const quantity = qtyInput ? Number.parseInt(qtyInput.value || '1', 10) : 1;
        const cb = row.querySelector('input[type="checkbox"]');
        const delBtn = Array.from(row.querySelectorAll('a, button, span')).find((el) =>
            clean(el.textContent) === '删除'
        );
        if (delBtn) delBtn.setAttribute('data-cdp-cart-del', cartId);
        items.push({
            cartId,
            itemId,
            title,
            skuText,
            priceText: priceMatch ? priceMatch[1] : null,
            quantity: Number.isInteger(quantity) ? quantity : 1,
            isChecked: cb ? Boolean(cb.checked) : false,
            url: href,
        });
    });
    return { href: location.href, count: items.length, items };
}
"""


def _check_tb_risk(risk_info: dict[str, Any] | None) -> None:
    if not isinstance(risk_info, dict):
        return
    if risk_info.get("hasLogin"):
        raise HTTPException(
            status_code=423,
            detail="淘宝页面跳转到登录页，请在独立监督 Chrome 窗口内完成扫码/账号登录后重试。",
        )
    if risk_info.get("hasSlider"):
        raise HTTPException(
            status_code=423,
            detail="淘宝页面出现滑块/安全校验，请在独立监督 Chrome 窗口内手动完成验证后重试。",
        )


def _pick_captured_payloads(res: dict[str, Any], fragment: str) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for item in res.get("captured_responses") or []:
        if fragment in str(item.get("url") or ""):
            payload = item.get("json")
            if isinstance(payload, dict):
                matched.append(payload)
    return matched


# 从被动捕获到的 pcdetail / detail 响应提取结构化 SKU 与价格对照（如页面未触发则返回 None）
def _extract_sku_from_passive(captured_list: list[dict[str, Any]]) -> dict[str, Any] | None:
    for payload in reversed(captured_list):
        data = payload.get("data")
        if not isinstance(data, dict):
            continue
        sku_base = data.get("skuBase")
        sku_core = data.get("skuCore")
        if isinstance(sku_base, dict) and isinstance(sku_core, dict):
            return {"skuBase": sku_base, "skuCore": sku_core, "raw": data}
    return None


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

    def _require_client(self) -> TunnelClient:
        if self.tunnel_client is None:
            raise HTTPException(
                status_code=503, detail="tunnel_client 未初始化，无法执行淘宝页面操作"
            )
        return self.tunnel_client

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
        kw = keyword.strip()
        if not kw:
            raise HTTPException(status_code=400, detail="keyword 不能为空")

        actions: list[dict[str, Any]] = [
            {"type": "bring_to_front"},
            {"type": "goto", "url": "https://www.taobao.com/", "wait_until": "domcontentloaded"},
            {"type": "sleep", "ms": 700},
            {"type": "wait_for_selector", "selector": "#q, input[name='q']", "timeout_ms": 15000},
            {"type": "fill", "selector": "#q, input[name='q']", "text": kw, "delay_ms": 35},
            {"type": "sleep", "ms": 250},
            {"type": "press", "selector": "#q, input[name='q']", "key": "Enter"},
            {"type": "sleep", "ms": 300},
            {
                "type": "evaluate",
                "expression": (
                    "() => { if (/s\\.taobao\\.com/i.test(location.hostname)) return true; "
                    "const btn = document.querySelector("
                    "'button.btn-search, button[type=\"submit\"], [class*=\"search-button\"]'); "
                    "if (btn) { btn.click(); return true; } return false; }"
                ),
            },
            {
                "type": "wait_for_function",
                "expression": (
                    "() => /s\\.taobao\\.com/i.test(location.hostname) || "
                    "/login\\.|sec\\.taobao\\.com|punish/i.test(location.href) || "
                    "Boolean(document.querySelector('#nc_1_n1z, .baxia-dialog'))"
                ),
                "timeout_ms": 18000,
            },
            {"type": "sleep", "ms": 1200},
            {
                "type": "wait_for_function",
                "expression": (
                    "() => document.querySelectorAll("
                    "'a[href*=\"item.htm\"], a[href*=\"detail.tmall.com\"]').length > 0 || "
                    "/login\\.|sec\\.taobao\\.com|punish/i.test(location.href) || "
                    "Boolean(document.querySelector('#nc_1_n1z, .baxia-dialog'))"
                ),
                "timeout_ms": 15000,
            },
        ]

        sort_text_map = {
            "sales": "销量",
            "price-asc": "价格",
            "price-desc": "价格",
            "credit": "信用",
        }
        sort_js = (
            "(label) => { const els = Array.from(document.querySelectorAll("
            "'a, button, li, span')); const hit = els.find((el) => "
            "(el.textContent || '').trim() === label); "
            "if (hit) { hit.click(); return true; } return false; }"
        )
        next_js = (
            "() => { const els = Array.from(document.querySelectorAll('button, a')); "
            "const next = els.find((el) => (el.textContent || '').includes('下一页')); "
            "if (next) { next.click(); return true; } return false; }"
        )
        if sort in sort_text_map:
            actions.extend(
                [
                    {"type": "evaluate", "expression": sort_js, "arg": sort_text_map[sort]},
                    {"type": "sleep", "ms": 1100},
                ]
            )

        for _ in range(max(0, page - 1)):
            actions.extend(
                [
                    {"type": "mouse_wheel", "dy": 900},
                    {"type": "sleep", "ms": 400},
                    {"type": "evaluate", "expression": next_js},
                    {"type": "sleep", "ms": 1200},
                ]
            )

        actions.extend(
            [
                {"type": "mouse_wheel", "dy": 650},
                {"type": "sleep", "ms": 450},
                {"type": "mouse_wheel", "dy": 650},
                {"type": "sleep", "ms": 350},
                {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
                {"type": "evaluate", "expression": _TB_EXTRACT_SEARCH_DOM_JS},
            ]
        )

        res = await self._run_ui(
            actions,
            capture_url_patterns=["mtop.taobao.wsearch", "search/index.json"],
            timeout_ms=60000,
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

    # 打开真实商品详情页并读取渲染出的 SKU 规格分组 DOM
    async def specs(self, item_id: str) -> dict[str, Any]:
        clean_id = item_id.strip()
        item_url = f"https://item.taobao.com/item.htm?id={clean_id}"
        res = await self._run_ui(
            [
                {"type": "bring_to_front"},
                {"type": "goto", "url": item_url, "wait_until": "domcontentloaded"},
                {"type": "sleep", "ms": 1200},
                {
                    "type": "wait_for_function",
                    "expression": (
                        '() => Boolean(document.querySelector(\'h1, [class*="mainTitle"], '
                        '[class*="skuItem"], #nc_1_n1z, .baxia-dialog\'))'
                    ),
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
    async def detail(
        self,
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
            {"type": "mouse_wheel", "dy": 280},
            {"type": "sleep", "ms": 350},
            {"type": "evaluate", "expression": _TB_EXTRACT_ITEM_DOM_JS},
        ]

        first_res = await self._run_ui(
            actions,
            url=item_url,
            capture_url_patterns=["mtop.taobao.pcdetail.data.get", "mtop.taobao.detail.getdetail"],
            timeout_ms=45000,
        )
        first_results = first_res.get("results") or []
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
        if wanted_labels:
            for target_lbl in wanted_labels:
                # 定位并依次点选匹配的规格按钮
                for grp in (item_dom or {}).get("groups") or []:
                    hit = next(
                        (
                            v
                            for v in grp.get("values") or []
                            if v.get("label") == target_lbl
                            or target_lbl in str(v.get("label") or "")
                        ),
                        None,
                    )
                    if hit and hit.get("marker"):
                        follow_actions.extend(
                            [
                                {
                                    "type": "click",
                                    "selector": f'[data-cdp-sku-opt="{hit["marker"]}"]',
                                },
                                {"type": "sleep", "ms": 500},
                            ]
                        )
                        break

        if reviews:
            rev_tab_js = (
                "() => { const els = Array.from("
                "document.querySelectorAll('[role=\"tab\"], a, button, span')); "
                "const tab = els.find((el) => "
                "/评价|累计评价|宝贝评价/.test((el.textContent || '').trim())); "
                "if (tab) { tab.click(); return true; } return false; }"
            )
            follow_actions.extend(
                [
                    {"type": "evaluate", "expression": rev_tab_js},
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
            res2 = await self._run_ui(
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

    # 进入真实店铺页并在店内搜索框输入关键词查询商品
    async def shop_search(
        self,
        *,
        shop_ref: str,
        keyword: str,
        page: int = 1,
        pages: int = 1,
    ) -> dict[str, Any]:
        ref = shop_ref.strip()
        if ref.startswith(("http://", "https://")):
            shop_url = ref
        elif re.fullmatch(r"\d+", ref):
            shop_url = f"https://shop{ref}.taobao.com/"
        else:
            shop_url = "https://www.taobao.com/"

        all_items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        shop_inp_sel = (
            'input[name="keyword"], input[placeholder*="搜本店"], '
            'input[placeholder*="店内"], input[name="q"]'
        )
        shop_fill_js = (
            f"(kw) => {{ const inp = document.querySelector({json.dumps(shop_inp_sel)}); "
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
        res = await self._run_ui(actions, url=shop_url, timeout_ms=45000)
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

    # 打开真实「已买到的宝贝」页面并切换状态标签读取订单 DOM
    async def orders(self, *, page: int = 1, pages: int = 1, tab: str = "all") -> dict[str, Any]:
        orders_url = "https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm"
        tab_labels = {
            "waitPay": "待付款",
            "waitSend": "待发货",
            "waitConfirm": "待收货",
            "waitRate": "待评价",
        }
        actions: list[dict[str, Any]] = [
            {"type": "bring_to_front"},
            {"type": "goto", "url": orders_url, "wait_until": "domcontentloaded"},
            {"type": "sleep", "ms": 1300},
        ]
        if tab in tab_labels:
            actions.extend(
                [
                    {
                        "type": "evaluate",
                        "expression": (
                            "(lbl) => { const el = Array.from("
                            "document.querySelectorAll('a, span, div'))"
                            ".find((n) => (n.textContent || '').trim() === lbl); "
                            "if (el) { el.click(); return true; } return false; }"
                        ),
                        "arg": tab_labels[tab],
                    },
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
        res = await self._run_ui(
            actions,
            url=orders_url,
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
    async def cart_list(self) -> dict[str, Any]:
        cart_url = "https://cart.taobao.com/cart.htm"
        res = await self._run_ui(
            [
                {"type": "bring_to_front"},
                {"type": "goto", "url": cart_url, "wait_until": "domcontentloaded"},
                {"type": "sleep", "ms": 1400},
                {"type": "mouse_wheel", "dy": 650},
                {"type": "sleep", "ms": 450},
                {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
                {"type": "evaluate", "expression": _TB_EXTRACT_CART_DOM_JS},
            ],
            url=cart_url,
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
    async def cart_add(
        self, *, item_id: str, sku_id: str | None = None, quantity: int = 1
    ) -> dict[str, Any]:
        clean_id = item_id.strip()
        detail_res = await self.detail(
            item_id=clean_id,
            labels=[sku_id] if sku_id else None,
            use_default=True,
        )
        actions: list[dict[str, Any]] = [{"type": "bring_to_front"}]
        if quantity > 1:
            for _ in range(min(quantity - 1, 20)):
                actions.extend(
                    [
                        {
                            "type": "evaluate",
                            "expression": (
                                '() => { const btn = document.querySelector(\'[class*="addBtn"], '
                                '.tb-increase, a.J_Plus, button[aria-label*="加"]\');'
                                " if (btn) { btn.click(); return true; } return false; }"
                            ),
                        },
                        {"type": "sleep", "ms": 180},
                    ]
                )
        add_bag_js = (
            "() => { const btns = Array.from("
            "document.querySelectorAll('button, a, div[role=\"button\"]')); "
            "const add = btns.find((el) => "
            "/加入购物车/.test((el.textContent || '').trim())); "
            "if (!add) return false; add.scrollIntoView({block:'center'}); "
            "add.click(); return true; }"
        )
        actions.extend(
            [
                {"type": "evaluate", "expression": add_bag_js},
                {"type": "sleep", "ms": 1300},
                {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
            ]
        )
        res = await self._run_ui(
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
    async def cart_remove(self, cart_id: str) -> dict[str, Any]:
        cid = str(cart_id or "").strip()
        if not cid:
            raise HTTPException(status_code=400, detail="cart_id 不能为空")
        cart_url = "https://cart.taobao.com/cart.htm"
        res = await self._run_ui(
            [
                {"type": "bring_to_front"},
                {"type": "goto", "url": cart_url, "wait_until": "domcontentloaded"},
                {"type": "sleep", "ms": 1400},
                {"type": "evaluate", "expression": _TB_EXTRACT_CART_DOM_JS},
                {"type": "click", "selector": f'[data-cdp-cart-del="{cid}"]'},
                {"type": "sleep", "ms": 700},
                {
                    "type": "evaluate",
                    "expression": (
                        "() => { const btns = Array.from(document.querySelectorAll('button, a')); "
                        "const ok = btns.find((el) => "
                        "/^(确定|确认|删除)$/.test((el.textContent || '').trim())); "
                        "if (ok) { ok.click(); return true; } return false; }"
                    ),
                },
                {"type": "sleep", "ms": 900},
                {"type": "evaluate", "expression": _TB_CHECK_RISK_JS},
            ],
            url=cart_url,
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


# 避免未使用 import（保留 quote 供后续 URL 扩展）
_ = (quote, json)
