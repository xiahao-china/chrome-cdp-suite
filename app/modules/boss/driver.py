# BOSS 直聘 Playwright 真实页面操作驱动（零手搓 HTTP/fetch）：
# 核心原则：
# 1. 严格只读：仅导航搜索页、点击列表卡片或访问职位详情页，绝不触发打招呼/投递等写操作
# 2. 真实 UI 驱动：在独立监督 Chrome 窗口内通过 Playwright goto / fill / click / scroll 操作页面，
#    由 BOSS 网页自身 JS 维护 __zp_stoken__ 与请求签名；同时被动监听页面自身触发的 XHR 响应，
#    若未捕获到 JSON 则自动降级解析渲染后的 DOM 正文
# 3. 风控硬拦截：每次操作前检查 data/risk_lock.json；页面跳转到安全验证页/登录受限页，
#    或捕获响应命中 code 37 / 31 / 32 / 35 / 36 / 38 / 403 时立即原子落盘锁定

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from app.modules.boss.protocol import (
    BASE_URL,
    WEB_GEEK_JOB_URL,
    detect_risk_page,
    detect_risk_response,
    is_platform_success_code,
    response_message,
)
from app.modules.boss.risk_lock import (
    ABSENT_STOKEN,
    RiskLockActiveError,
    raise_if_locked,
    stoken_hash_from_cookies,
    write_lock,
)
from app.modules.boss.throttle import RequestThrottle

logger = logging.getLogger(__name__)

_RISK_DOM_EXPR = r"""
() => {
    const href = location.href || '';
    const title = document.title || '';
    const rawBody = document.body && document.body.innerText ? document.body.innerText : '';
    const text = rawBody.slice(0, 1500);
    const sliderSel = [
        '.verify-slider', '#verify-slider', '.geetest_widget', '.nc-container', '.captcha-box'
    ].join(', ');
    const hasSlider = Boolean(document.querySelector(sliderSel));
    return { href, title, snippet: text, hasSlider };
}
"""

_EXTRACT_SEARCH_DOM_JS = r"""
() => {
    const cardSel = '.job-card-box, .job-card-wrapper, li.job-card-wrap';
    const cards = Array.from(document.querySelectorAll(cardSel));
    const items = [];
    for (const card of cards) {
        const linkEl = card.querySelector('a.job-name, a.job-card-left, a[href*="/job_detail/"]');
        const href = linkEl ? (linkEl.getAttribute('href') || '') : '';
        const jobMatch = /\/job_detail\/([^/.?]+)\.html/i.exec(href);
        const encryptJobId = jobMatch ? jobMatch[1] : '';
        let securityId = '';
        let lid = '';
        try {
            const u = new URL(href, location.origin);
            securityId = u.searchParams.get('securityId') || '';
            lid = u.searchParams.get('lid') || '';
        } catch (_e) {}
        if (!encryptJobId && !securityId) continue;

        const txt = (sel) => {
            const el = card.querySelector(sel);
            return el ? (el.textContent || '').replace(/\s+/g, ' ').trim() : '';
        };
        const title = txt('.job-name');
        const salaryDesc = txt('.salary, .job-salary');
        const areaText = txt('.job-area, .job-area-wrapper, .company-location');
        const parts = areaText.split(/[·\s]+/).filter(Boolean);
        const cityName = parts[0] || '';
        const areaDistrict = parts[1] || '';
        const tagEls = Array.from(card.querySelectorAll('.tag-list li, .job-tag-icon ~ span'));
        const tags = tagEls
            .map((el) => (el.textContent || '').replace(/\s+/g, ' ').trim())
            .filter(Boolean);
        const welfareText = txt('.info-desc');
        const welfareList = welfareText
            ? welfareText.split(/[，,、]/).map((s) => s.trim()).filter(Boolean)
            : [];
        const brandName = txt('.company-name a, .company-name, .boss-name');
        const compTags = Array.from(card.querySelectorAll('.company-tag-list li')).map((el) =>
            (el.textContent || '').replace(/\s+/g, ' ').trim()
        ).filter(Boolean);
        const bossName = txt('.info-public, .boss-name');
        const bossOnline = Boolean(card.querySelector('.boss-online-tag, .boss-online-icon'));

        items.push({
            encryptJobId,
            securityId,
            lid,
            jobName: title,
            salaryDesc,
            cityName,
            areaDistrict,
            jobExperience: tags[0] || '',
            jobDegree: tags[1] || '',
            skills: tags.slice(2),
            welfareList,
            jobLabels: tags,
            brandName,
            brandIndustry: compTags[0] || '',
            brandScaleName: compTags[compTags.length - 1] || '',
            bossName,
            bossOnline,
        });
    }
    const nextBtn = document.querySelector('.options-pages a:last-child, .ui-icon-arrow-right');
    const hasMore = Boolean(nextBtn && !nextBtn.classList.contains('disabled'));
    return {
        href: location.href,
        count: items.length,
        hasMore,
        items,
    };
}
"""

_MARK_CARD_BY_ID_JS = r"""
({ securityId, lid, encryptJobId }) => {
    document
        .querySelectorAll('[data-cdp-target-card]')
        .forEach((el) => el.removeAttribute('data-cdp-target-card'));
    const cardSel = '.job-card-box, .job-card-wrapper, li.job-card-wrap';
    const cards = Array.from(document.querySelectorAll(cardSel));
    for (const card of cards) {
        const a = card.querySelector('a.job-name, a.job-card-left, a[href*="/job_detail/"]');
        const href = a ? (a.getAttribute('href') || '') : '';
        if (encryptJobId && href.includes(encryptJobId)) {
            card.setAttribute('data-cdp-target-card', '1');
            return { found: true, href };
        }
        if (securityId && href.includes(securityId)) {
            card.setAttribute('data-cdp-target-card', '1');
            return { found: true, href };
        }
        if (lid && href.includes(lid)) {
            card.setAttribute('data-cdp-target-card', '1');
            return { found: true, href };
        }
    }
    return { found: false, href: '' };
}
"""

_EXTRACT_CARD_PANE_DOM_JS = r"""
() => {
    const pane = document.querySelector('.job-detail-box, .job-detail-container, .job-detail-body');
    if (!pane) return null;
    const txt = (sel) => {
        const el = pane.querySelector(sel);
        return el ? (el.innerText || el.textContent || '').trim() : '';
    };
    const jobName = txt('.job-name, .name');
    const salaryDesc = txt('.salary');
    const postDescription = txt('.job-sec-text, .job-detail-section .desc');
    const bossTitle = txt('.boss-info-attr, .job-boss-info .name');
    const activeTimeDesc = txt('.boss-active-time');
    const address = txt('.job-address-desc, .location-address');
    const brandName = txt('.company-name, .sider-company .company-name');
    const tags = Array.from(pane.querySelectorAll('.tag-list li, .job-keyword-list li'))
        .map((el) => (el.textContent || '').replace(/\s+/g, ' ').trim())
        .filter(Boolean);
    if (!postDescription && !jobName) return null;
    return {
        jobName,
        salaryDesc,
        postDescription,
        bossTitle,
        activeTimeDesc,
        address,
        brandName,
        jobLabels: tags,
    };
}
"""

_EXTRACT_DETAIL_PAGE_DOM_JS = r"""
() => {
    const txt = (sel) => {
        const el = document.querySelector(sel);
        return el ? (el.innerText || el.textContent || '').trim() : '';
    };
    const jobName = txt('.job-banner .name h1, .job-banner .name');
    const salaryDesc = txt('.job-banner .salary, .salary');
    const postDescription = txt('.job-sec-text, .detail-section-item .text');
    const address = txt('.location-address, .job-address-desc');
    const brandName = txt('.sider-company .company-name a, .sider-company .company-name');
    const activeTimeDesc = txt('.boss-active-time');
    const bossName = txt('.job-boss-info h2.name, .boss-info .name');
    const bossTitle = txt('.job-boss-info .boss-info-attr');
    const tags = Array.from(document.querySelectorAll('.job-banner p span, .job-keyword-list li'))
        .map((el) => (el.textContent || '').replace(/\s+/g, ' ').trim())
        .filter(Boolean);
    return {
        href: location.href,
        jobName,
        salaryDesc,
        postDescription,
        address,
        brandName,
        activeTimeDesc,
        bossName,
        bossTitle,
        skills: tags,
    };
}
"""


# 平台非风控业务错误异常（如限流 code 9 或定位失败）
class BossApiError(RuntimeError):
    # 初始化平台错误码与消息
    def __init__(
        self, message: str, *, code: int | None = None, rate_limited: bool = False
    ) -> None:
        self.code = code
        self.rate_limited = rate_limited
        super().__init__(message)


# 登录态与 __zp_stoken__ 脱敏检查快照
@dataclass(slots=True)
class BossSessionSnapshot:
    logged_in: bool
    has_wt2_cookie: bool
    stoken_present: bool
    stoken_sha256_prefix: str | None
    worker_ready: bool
    worker_url: str | None


# 判断页面风险响应文本关键字
def _detect_dom_risk(dom_info: dict[str, Any] | None, final_url: str) -> dict[str, Any] | None:
    page_risk = detect_risk_page(url=final_url)
    if page_risk is not None:
        return page_risk
    if not isinstance(dom_info, dict):
        return None
    href = str(dom_info.get("href") or final_url or "")
    page_risk2 = detect_risk_page(url=href, body=str(dom_info.get("snippet") or ""))
    if page_risk2 is not None:
        return page_risk2
    if dom_info.get("hasSlider"):
        return {
            "reason": "SLIDER_CAPTCHA_DOM",
            "platform_code": 36,
            "message": "页面检测到滑块安全验证控件，请在日常 Chrome 手动完成验证",
            "source_path": href.split("?", 1)[0],
        }
    return None


# 从 interact 返回的 captured_responses 中提取匹配 URL 的 JSON 载荷
def _pick_captured_json(resp: dict[str, Any], path_fragment: str) -> dict[str, Any] | None:
    for item in reversed(resp.get("captured_responses") or []):
        if path_fragment in str(item.get("url") or ""):
            if int(item.get("status") or 0) == 403:
                return {
                    "code": 36,
                    "message": "HTTP 403 forbidden",
                    "zpData": {},
                    "__bridge_security_response__": {"http_status": 403, "url": item.get("url")},
                }
            if int(item.get("status") or 0) == 429:
                return {"code": 9, "message": "HTTP 429 rate limited", "zpData": {}}
            payload = item.get("json")
            if isinstance(payload, dict):
                return payload
    return None


# 在独立监督 Chrome 窗口内通过 Playwright UI 操作驱动只读 BOSS 直聘查询
class BossDriver:
    # 注入浏览器管理器、节流器与数据目录
    def __init__(
        self,
        browser: Any,
        throttle: RequestThrottle,
        *,
        data_dir: Path,
        request_timeout_ms: int = 20000,
    ) -> None:
        self.browser = browser
        self.throttle = throttle
        self.data_dir = data_dir
        self.request_timeout_ms = request_timeout_ms

    # 检查当前浏览器上下文中的登录态与 __zp_stoken__ 存在性（零网络请求）
    async def inspect_session(self) -> BossSessionSnapshot:
        cookies = await self.browser.get_zhipin_cookies()
        stoken_hash = stoken_hash_from_cookies(cookies)
        stoken_present = stoken_hash != ABSENT_STOKEN
        has_wt2 = any(
            c.get("name") == "wt2" and bool(str(c.get("value") or "").strip()) for c in cookies
        )
        return BossSessionSnapshot(
            logged_in=has_wt2 and stoken_present,
            has_wt2_cookie=has_wt2,
            stoken_present=stoken_present,
            stoken_sha256_prefix=stoken_hash[:12] if stoken_present else None,
            worker_ready=self.browser.is_worker_ready(),
            worker_url=self.browser.worker_url(),
        )

    # 触发风控时收集当前 stoken SHA-256 摘要，立即原子落盘 data/risk_lock.json 并抛出阻断异常
    async def _trip_risk_lock(
        self,
        *,
        reason: str,
        platform_code: int | None,
        message: str,
        source_path: str | None = None,
    ) -> None:
        stoken_hash = ABSENT_STOKEN
        try:
            cookies = await self.browser.get_zhipin_cookies()
            stoken_hash = stoken_hash_from_cookies(cookies)
        except Exception:
            pass

        lock = write_lock(
            self.data_dir,
            reason=reason,
            platform_code=platform_code,
            message=message,
            stoken_sha256=stoken_hash,
            source_path=source_path,
        )
        logger.error("触发 BOSS 风控锁并落盘：%s (code=%s)", reason, platform_code)
        raise RiskLockActiveError(
            f"BOSS 直聘触发风控拦截（{reason}，code={platform_code}）：{message}。"
            "已立即写入本地风控锁并阻断后续操作，请在日常 Chrome 手动完成验证后显式解锁。",
            lock=lock,
            request_sent=True,
        )

    # 校验页面与响应风控状态；命中风险码立即锁定，命中限流抛 BossApiError(rate_limited=True)
    async def _validate_payload_and_risk(
        self,
        payload: dict[str, Any] | None,
        *,
        dom_risk: dict[str, Any] | None,
    ) -> None:
        if dom_risk is not None:
            await self._trip_risk_lock(
                reason=dom_risk["reason"],
                platform_code=dom_risk["platform_code"],
                message=dom_risk["message"],
                source_path=dom_risk.get("source_path"),
            )
        if not isinstance(payload, dict):
            return
        risk = detect_risk_response(payload)
        if risk is not None:
            await self._trip_risk_lock(
                reason=risk["reason"],
                platform_code=risk["platform_code"],
                message=risk["message"],
                source_path=risk.get("source_path"),
            )
        code = payload.get("code")
        if code in (9, "9"):
            raise BossApiError(
                response_message(payload) or "触发 BOSS 平台限流 (code 9)，请稍后再试",
                code=9,
                rate_limited=True,
            )
        if code is not None and not is_platform_success_code(code):
            raise BossApiError(
                response_message(payload) or f"BOSS 页面接口返回异常业务码: {code}",
                code=int(code) if isinstance(code, int) and not isinstance(code, bool) else None,
            )

    # 构建真实浏览器搜索 URL（仅含非空筛选参数，贴近网页地址栏）
    @staticmethod
    def _build_search_url(form_data: dict[str, Any]) -> str:
        allowed_keys = (
            "city",
            "query",
            "salary",
            "experience",
            "degree",
            "scale",
            "stage",
            "industry",
            "jobType",
            "page",
        )
        qs_params: dict[str, Any] = {}
        for k in allowed_keys:
            val = form_data.get(k)
            if val is not None and str(val).strip():
                if k == "page" and str(val).strip() == "1":
                    continue
                qs_params[k] = str(val).strip()
        return f"{WEB_GEEK_JOB_URL}?{urlencode(qs_params)}" if qs_params else WEB_GEEK_JOB_URL

    # 通过 Playwright UI 打开并操作 BOSS 搜索页，捕获页面自身 joblist.json 或降级读 DOM
    async def search_jobs_page(self, form_data: dict[str, Any]) -> dict[str, Any]:
        raise_if_locked(self.data_dir)
        search_url = self._build_search_url(form_data)
        target_page = int(form_data.get("page") or 1)
        query_kw = str(form_data.get("query") or "").strip()

        async def _execute() -> dict[str, Any]:
            raise_if_locked(self.data_dir)
            page = await self.browser.ensure_worker_page()

            page_risk = detect_risk_page(url=str(getattr(page, "url", "") or ""))
            if page_risk is not None:
                await self._trip_risk_lock(
                    reason=page_risk["reason"],
                    platform_code=page_risk["platform_code"],
                    message=page_risk["message"],
                    source_path=page_risk.get("source_path"),
                )

            actions: list[dict[str, Any]] = [
                {"type": "bring_to_front"},
                {"type": "goto", "url": search_url, "wait_until": "domcontentloaded"},
                {"type": "sleep", "ms": 900},
                {
                    "type": "wait_for_function",
                    "expression": (
                        "() => Boolean(document.querySelector('.job-card-box, .job-card-wrapper, "
                        "a[href*=\"/job_detail/\"], .job-empty-box, "
                        ".verify-slider, .nc-container'))"
                    ),
                    "timeout_ms": min(self.request_timeout_ms, 15000),
                },
            ]
            # 若搜索框可交互且关键词非空且处于第 1 页，模拟轻微浏览滚动以保持真实页面上下文
            if target_page == 1 and query_kw:
                actions.extend(
                    [
                        {"type": "mouse_wheel", "dy": 420},
                        {"type": "sleep", "ms": 400},
                        {"type": "mouse_wheel", "dy": 380},
                    ]
                )
            else:
                actions.append({"type": "mouse_wheel", "dy": 480})

            actions.extend(
                [
                    {"type": "evaluate", "expression": _RISK_DOM_EXPR},
                    {"type": "evaluate", "expression": _EXTRACT_SEARCH_DOM_JS},
                ]
            )

            res = await page.interact(
                actions,
                capture_url_patterns=["/wapi/zpgeek/search/joblist.json"],
                timeout_ms=max(self.request_timeout_ms, 30000),
            )
            self.browser.record_worker_request()

            results = res.get("results") or []
            dom_risk_info = results[-2].get("result") if len(results) >= 2 else None
            dom_search = results[-1].get("result") if len(results) >= 1 else None
            final_url = str(res.get("url") or "")

            captured = _pick_captured_json(res, "/wapi/zpgeek/search/joblist.json")
            await self._validate_payload_and_risk(
                captured,
                dom_risk=_detect_dom_risk(dom_risk_info, final_url),
            )
            if captured is not None:
                return captured

            # SSR 首屏直出未触发 XHR 时，自动读取页面渲染出的职位卡片 DOM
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

        return await self.throttle.run(_execute, profile="default")

    # 在当前列表页查找并真实点击目标卡片（捕获页面自身 card.json 与右侧预览 DOM），用详情慢节流
    async def fetch_job_card(
        self,
        security_id: str,
        lid: str = "",
        *,
        encrypt_job_id: str = "",
    ) -> dict[str, Any]:
        raise_if_locked(self.data_dir)

        async def _execute() -> dict[str, Any]:
            raise_if_locked(self.data_dir)
            page = await self.browser.ensure_worker_page()

            # 1. 在当前已打开列表页 DOM 中标记目标卡片，确认其存在后再由 Playwright 真实鼠标点击
            probe_res = await page.interact(
                [
                    {"type": "bring_to_front"},
                    {
                        "type": "evaluate",
                        "expression": _MARK_CARD_BY_ID_JS,
                        "arg": {
                            "securityId": security_id,
                            "lid": lid,
                            "encryptJobId": encrypt_job_id,
                        },
                    },
                    {"type": "evaluate", "expression": _RISK_DOM_EXPR},
                ],
                timeout_ms=self.request_timeout_ms,
            )
            probe_results = probe_res.get("results") or []
            mark_info = probe_results[1].get("result") if len(probe_results) >= 2 else {}
            dom_risk_info = probe_results[2].get("result") if len(probe_results) >= 3 else None
            dom_risk = _detect_dom_risk(dom_risk_info, str(probe_res.get("url") or ""))
            if dom_risk is not None:
                await self._trip_risk_lock(
                    reason=dom_risk["reason"],
                    platform_code=dom_risk["platform_code"],
                    message=dom_risk["message"],
                    source_path=dom_risk.get("source_path"),
                )

            if not isinstance(mark_info, dict) or not mark_info.get("found"):
                raise BossApiError("当前列表页未找到目标职位卡片 DOM，将改用职位详情页导航读取")

            # 2. 真实悬停并点击目标卡片，触发 BOSS 前端自己请求 card.json
            click_res = await page.interact(
                [
                    {"type": "scroll", "selector": '[data-cdp-target-card="1"]', "dy": 0},
                    {"type": "hover", "selector": '[data-cdp-target-card="1"]'},
                    {"type": "sleep", "ms": 260},
                    {"type": "click", "selector": '[data-cdp-target-card="1"]'},
                    {"type": "sleep", "ms": 1100},
                    {"type": "evaluate", "expression": _RISK_DOM_EXPR},
                    {"type": "evaluate", "expression": _EXTRACT_CARD_PANE_DOM_JS},
                ],
                capture_url_patterns=["/wapi/zpgeek/job/card.json"],
                timeout_ms=max(self.request_timeout_ms, 25000),
            )
            self.browser.record_worker_request()

            c_results = click_res.get("results") or []
            click_risk_info = c_results[-2].get("result") if len(c_results) >= 2 else None
            pane_dom = c_results[-1].get("result") if len(c_results) >= 1 else None
            captured = _pick_captured_json(click_res, "/wapi/zpgeek/job/card.json")

            await self._validate_payload_and_risk(
                captured,
                dom_risk=_detect_dom_risk(click_risk_info, str(click_res.get("url") or "")),
            )
            if captured is not None:
                return captured

            if isinstance(pane_dom, dict) and pane_dom.get("postDescription"):
                return {
                    "code": 0,
                    "zpData": {
                        "jobCard": {
                            **pane_dom,
                            "securityId": security_id,
                            "lid": lid,
                        },
                        "_source": "dom",
                    },
                }

            raise BossApiError("点击职位卡片后未捕获到 card.json 且右侧预览面板正文为空")

        return await self.throttle.run(_execute, profile="detail")

    # 真实浏览器导航至职位详情页读取完整 JD DOM（同步监听页面自身 detail/card 响应），使用详情慢节流
    async def fetch_job_detail(
        self,
        encrypt_job_id: str,
        *,
        security_id: str = "",
        lid: str = "",
    ) -> dict[str, Any]:
        raise_if_locked(self.data_dir)
        qs: dict[str, str] = {}
        if security_id:
            qs["securityId"] = security_id
        if lid:
            qs["lid"] = lid
        detail_url = f"{BASE_URL}/job_detail/{encrypt_job_id}.html"
        if qs:
            detail_url = f"{detail_url}?{urlencode(qs)}"

        async def _execute() -> dict[str, Any]:
            raise_if_locked(self.data_dir)
            page = await self.browser.ensure_worker_page()

            res = await page.interact(
                [
                    {"type": "bring_to_front"},
                    {"type": "goto", "url": detail_url, "wait_until": "domcontentloaded"},
                    {"type": "sleep", "ms": 950},
                    {
                        "type": "wait_for_function",
                        "expression": (
                            "() => Boolean(document.querySelector('.job-sec-text, .verify-slider, "
                            ".nc-container, .error-content'))"
                        ),
                        "timeout_ms": min(self.request_timeout_ms, 15000),
                    },
                    {"type": "mouse_wheel", "dy": 420},
                    {"type": "sleep", "ms": 350},
                    {"type": "evaluate", "expression": _RISK_DOM_EXPR},
                    {"type": "evaluate", "expression": _EXTRACT_DETAIL_PAGE_DOM_JS},
                ],
                capture_url_patterns=[
                    "/wapi/zpgeek/job/detail.json",
                    "/wapi/zpgeek/job/card.json",
                ],
                timeout_ms=max(self.request_timeout_ms, 30000),
            )
            self.browser.record_worker_request()

            results = res.get("results") or []
            dom_risk_info = results[-2].get("result") if len(results) >= 2 else None
            dom_detail = results[-1].get("result") if len(results) >= 1 else None
            final_url = str(res.get("url") or "")

            captured = _pick_captured_json(res, "/wapi/zpgeek/job/detail.json")
            if captured is None:
                captured = _pick_captured_json(res, "/wapi/zpgeek/job/card.json")

            await self._validate_payload_and_risk(
                captured,
                dom_risk=_detect_dom_risk(dom_risk_info, final_url),
            )
            if captured is not None:
                return captured

            if isinstance(dom_detail, dict) and (
                dom_detail.get("postDescription") or dom_detail.get("jobName")
            ):
                return {
                    "code": 0,
                    "zpData": {
                        "jobInfo": {
                            "encryptId": encrypt_job_id,
                            "jobName": dom_detail.get("jobName", ""),
                            "salaryDesc": dom_detail.get("salaryDesc", ""),
                            "postDescription": dom_detail.get("postDescription", ""),
                            "address": dom_detail.get("address", ""),
                            "showSkills": dom_detail.get("skills") or [],
                        },
                        "bossInfo": {
                            "name": dom_detail.get("bossName", ""),
                            "title": dom_detail.get("bossTitle", ""),
                            "activeTimeDesc": dom_detail.get("activeTimeDesc", ""),
                        },
                        "brandComInfo": {
                            "brandName": dom_detail.get("brandName", ""),
                        },
                        "_source": "dom",
                    },
                }

            raise BossApiError("职位详情页未解析到有效 JD 正文，请确认页面未下架或受限")

        return await self.throttle.run(_execute, profile="detail")
