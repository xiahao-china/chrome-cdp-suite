# BOSS 直聘页面动作构建、风险文本检测与捕获响应解析辅助模块。

from __future__ import annotations

from typing import Any

from app.core.assets import load_js
from app.suite.modules.boss.driver.protocol import detect_risk_page


# 平台非风控业务错误异常（如限流 code 9 或定位失败）
class BossApiError(RuntimeError):
    # 初始化 BOSS 平台响应异常并记录平台错误码与限流标志
    def __init__(
        self, message: str, *, code: int | None = None, rate_limited: bool = False
    ) -> None:
        self.code = code
        self.rate_limited = rate_limited
        super().__init__(message)


# 判断页面风险响应文本关键字
def detect_dom_risk(dom_info: dict[str, Any] | None, final_url: str) -> dict[str, Any] | None:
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
def pick_captured_json(resp: dict[str, Any], path_fragment: str) -> dict[str, Any] | None:
    for item in reversed(resp.get("captured_responses") or []):
        if path_fragment not in str(item.get("url") or ""):
            continue
        status = int(item.get("status") or 0)
        if status == 403:
            return {
                "code": 36,
                "message": "HTTP 403 forbidden",
                "zpData": {},
                "__bridge_security_response__": {"http_status": 403, "url": item.get("url")},
            }
        if status == 429:
            return {"code": 9, "message": "HTTP 429 rate limited", "zpData": {}}
        payload = item.get("json")
        if isinstance(payload, dict):
            return payload
    return None


# 构造搜索页交互动作序列
def build_search_actions(
    *, search_url: str, target_page: int, query_kw: str, request_timeout_ms: int
) -> list[dict[str, Any]]:
    wait_expr = (
        "() => Boolean(document.querySelector('.job-card-box, .job-card-wrapper, "
        'a[href*="/job_detail/"], .job-empty-box, '
        ".verify-slider, .nc-container'))"
    )
    actions: list[dict[str, Any]] = [
        {"type": "bring_to_front"},
        {"type": "goto", "url": search_url, "wait_until": "domcontentloaded"},
        {"type": "sleep", "ms": 900},
        {
            "type": "wait_for_function",
            "expression": wait_expr,
            "timeout_ms": min(request_timeout_ms, 15000),
        },
    ]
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
            {"type": "evaluate", "expression": load_js("boss/risk_detect.js")},
            {"type": "evaluate", "expression": load_js("boss/search_cards.js")},
        ]
    )
    return actions


# 将详情页 DOM 抓取结果装配为与 XHR 一致的 zpData 结构
def build_dom_detail_payload(encrypt_job_id: str, dom_detail: dict[str, Any]) -> dict[str, Any]:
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
