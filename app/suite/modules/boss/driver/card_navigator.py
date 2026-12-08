# BOSS 直聘页面动作流与 DOM 采集：
# 负责搜索列表、卡片悬停点击及详情页 DOM 降级抓取，并与平台风控锁校验联动。

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from app.core.assets import load_js
from app.suite.modules.boss.driver.card_dom import (
    BossApiError,
    build_dom_detail_payload,
    build_search_actions,
    detect_dom_risk,
    pick_captured_json,
)
from app.suite.modules.boss.driver.protocol import BASE_URL, detect_risk_page
from app.suite.modules.boss.risk.risk_lock import raise_if_locked

ValidateFn = Callable[[dict[str, Any] | None, dict[str, Any] | None], Awaitable[None]]
TripFn = Callable[[dict[str, Any]], Awaitable[None]]


# 执行搜索页 Playwright 动作并解析 XHR 或 DOM 职位列表
async def execute_search_page(
    *,
    browser: Any,
    data_dir: Path,
    search_url: str,
    target_page: int,
    query_kw: str,
    request_timeout_ms: int,
    validate_fn: ValidateFn,
    trip_fn: TripFn,
) -> dict[str, Any]:
    raise_if_locked(data_dir)
    page = await browser.ensure_worker_page()

    page_risk = detect_risk_page(url=str(getattr(page, "url", "") or ""))
    if page_risk is not None:
        await trip_fn(page_risk)

    actions = build_search_actions(
        search_url=search_url,
        target_page=target_page,
        query_kw=query_kw,
        request_timeout_ms=request_timeout_ms,
    )
    res = await page.interact(
        actions,
        capture_url_patterns=["/wapi/zpgeek/search/joblist.json"],
        timeout_ms=max(request_timeout_ms, 30000),
    )
    browser.record_worker_request()

    results = res.get("results") or []
    dom_risk_info = results[-2].get("result") if len(results) >= 2 else None
    dom_search = results[-1].get("result") if len(results) >= 1 else None
    final_url = str(res.get("url") or "")

    captured = pick_captured_json(res, "/wapi/zpgeek/search/joblist.json")
    await validate_fn(captured, detect_dom_risk(dom_risk_info, final_url))
    if captured is not None:
        return captured

    if isinstance(dom_search, dict) and isinstance(dom_search.get("items"), list):
        return {
            "code": 0,
            "zpData": {
                "jobList": dom_search["items"],
                "hasMore": bool(dom_search.get("hasMore")),
                "totalCount": None,
                "_source": "dom",
            },
        }

    raise BossApiError("BOSS 搜索页未返回有效列表或 DOM 卡片，请确认登录态与页面加载正常")


# 在当前列表页标记并真实点击目标卡片，捕获 card.json 或右侧预览面板 DOM
async def execute_card_click(
    *,
    browser: Any,
    data_dir: Path,
    security_id: str,
    lid: str,
    encrypt_job_id: str,
    request_timeout_ms: int,
    validate_fn: ValidateFn,
    trip_fn: TripFn,
) -> dict[str, Any]:
    raise_if_locked(data_dir)
    page = await browser.ensure_worker_page()

    probe_res = await page.interact(
        [
            {"type": "bring_to_front"},
            {
                "type": "evaluate",
                "expression": load_js("boss/mark_card.js"),
                "arg": {
                    "securityId": security_id,
                    "lid": lid,
                    "encryptJobId": encrypt_job_id,
                },
            },
            {"type": "evaluate", "expression": load_js("boss/risk_detect.js")},
        ],
        timeout_ms=request_timeout_ms,
    )
    probe_results = probe_res.get("results") or []
    mark_info = probe_results[1].get("result") if len(probe_results) >= 2 else {}
    dom_risk_info = probe_results[2].get("result") if len(probe_results) >= 3 else None
    dom_risk = detect_dom_risk(dom_risk_info, str(probe_res.get("url") or ""))
    if dom_risk is not None:
        await trip_fn(dom_risk)

    if not isinstance(mark_info, dict) or not mark_info.get("found"):
        raise BossApiError("当前列表页未找到目标职位卡片 DOM，将改用职位详情页导航读取")

    click_res = await page.interact(
        [
            {"type": "scroll", "selector": '[data-cdp-target-card="1"]', "dy": 0},
            {"type": "hover", "selector": '[data-cdp-target-card="1"]'},
            {"type": "sleep", "ms": 260},
            {"type": "click", "selector": '[data-cdp-target-card="1"]'},
            {"type": "sleep", "ms": 1100},
            {"type": "evaluate", "expression": load_js("boss/risk_detect.js")},
            {"type": "evaluate", "expression": load_js("boss/detail_pane.js")},
        ],
        capture_url_patterns=["/wapi/zpgeek/job/card.json"],
        timeout_ms=max(request_timeout_ms, 25000),
    )
    browser.record_worker_request()

    c_results = click_res.get("results") or []
    click_risk_info = c_results[-2].get("result") if len(c_results) >= 2 else None
    pane_dom = c_results[-1].get("result") if len(c_results) >= 1 else None
    captured = pick_captured_json(click_res, "/wapi/zpgeek/job/card.json")

    await validate_fn(captured, detect_dom_risk(click_risk_info, str(click_res.get("url") or "")))
    if captured is not None:
        return captured

    if isinstance(pane_dom, dict) and pane_dom.get("postDescription"):
        return {
            "code": 0,
            "zpData": {
                "jobCard": {**pane_dom, "securityId": security_id, "lid": lid},
                "_source": "dom",
            },
        }

    raise BossApiError("点击职位卡片后未捕获到 card.json 且右侧预览面板正文为空")


# 导航至 BOSS 职位详情页并读取完整 JD 正文（优先捕获 XHR，降级解析 DOM）
async def execute_detail_page(
    *,
    browser: Any,
    data_dir: Path,
    encrypt_job_id: str,
    security_id: str,
    lid: str,
    request_timeout_ms: int,
    validate_fn: ValidateFn,
) -> dict[str, Any]:
    raise_if_locked(data_dir)
    qs: dict[str, str] = {}
    if security_id:
        qs["securityId"] = security_id
    if lid:
        qs["lid"] = lid
    detail_url = f"{BASE_URL}/job_detail/{encrypt_job_id}.html"
    if qs:
        detail_url = f"{detail_url}?{urlencode(qs)}"

    page = await browser.ensure_worker_page()
    wait_expr = (
        "() => Boolean(document.querySelector('.job-sec-text, .verify-slider, "
        ".nc-container, .error-content'))"
    )
    res = await page.interact(
        [
            {"type": "bring_to_front"},
            {"type": "goto", "url": detail_url, "wait_until": "domcontentloaded"},
            {"type": "sleep", "ms": 950},
            {
                "type": "wait_for_function",
                "expression": wait_expr,
                "timeout_ms": min(request_timeout_ms, 15000),
            },
            {"type": "mouse_wheel", "dy": 420},
            {"type": "sleep", "ms": 350},
            {"type": "evaluate", "expression": load_js("boss/risk_detect.js")},
            {"type": "evaluate", "expression": load_js("boss/detail_page.js")},
        ],
        capture_url_patterns=[
            "/wapi/zpgeek/job/detail.json",
            "/wapi/zpgeek/job/card.json",
        ],
        timeout_ms=max(request_timeout_ms, 30000),
    )
    browser.record_worker_request()

    results = res.get("results") or []
    dom_risk_info = results[-2].get("result") if len(results) >= 2 else None
    dom_detail = results[-1].get("result") if len(results) >= 1 else None
    final_url = str(res.get("url") or "")

    captured = pick_captured_json(res, "/wapi/zpgeek/job/detail.json")
    if captured is None:
        captured = pick_captured_json(res, "/wapi/zpgeek/job/card.json")

    await validate_fn(captured, detect_dom_risk(dom_risk_info, final_url))
    if captured is not None:
        return captured

    if isinstance(dom_detail, dict) and (
        dom_detail.get("postDescription") or dom_detail.get("jobName")
    ):
        return build_dom_detail_payload(encrypt_job_id, dom_detail)

    raise BossApiError("职位详情页未解析到有效 JD 正文，请确认页面未下架或受限")


__all__ = [
    "BossApiError",
    "detect_dom_risk",
    "execute_card_click",
    "execute_detail_page",
    "execute_search_page",
    "pick_captured_json",
]
