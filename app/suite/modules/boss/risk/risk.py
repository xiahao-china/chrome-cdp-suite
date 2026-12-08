# BOSS 直聘只读 URL 校验、响应码归一化与安全验证/风控页检测。

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.suite.modules.boss.driver.protocol_data.endpoints import (
    ALLOWED_READ_PATHS,
    CODE_ACCOUNT_RESTRICTED,
    CODE_ACCOUNT_RISK,
    CODE_IP_RESTRICTED,
    CODE_STOKEN_EXPIRED,
    CODE_SUCCESS,
    RISK_PLATFORM_CODES,
)


# 判断给定 URL 是否属于合法的 zhipin.com 域名
def is_zhipin_url(url: str | None) -> bool:
    if not isinstance(url, str) or not url:
        return False
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    if not host:
        return False
    host = host.rstrip(".").lower()
    return host == "zhipin.com" or host.endswith(".zhipin.com")


# 校验目标 URL 为允许访问的只读 BOSS 站点地址
def ensure_read_only_url(url: str) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".").lower()
    if host not in ("www.zhipin.com", "zhipin.com"):
        raise ValueError(f"拒绝访问非 BOSS 直聘主机: {url!r}")
    if parts.path not in ALLOWED_READ_PATHS:
        raise ValueError(f"拒绝访问非只读白名单接口: {parts.path!r}")


# 判断 BOSS 平台接口返回的 code 是否代表成功（0）
def is_platform_success_code(value: Any) -> bool:
    return (type(value) is int and value == CODE_SUCCESS) or value == "0"


# 识别并归一化平台返回的已知风控错误码
def normalize_risk_code(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value in RISK_PLATFORM_CODES:
        return value
    if isinstance(value, str) and value.isdigit():
        num = int(value)
        if num in RISK_PLATFORM_CODES:
            return num
    return None


# 从 BOSS 响应字典中提取可读错误消息文本
def response_message(response: Any) -> str:
    if not isinstance(response, dict):
        return ""
    for key in ("message", "msg", "error", "zpData"):
        val = response.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


# 检测页面 URL、类型或正文是否命中验证页/风控拦截页
def detect_risk_page(
    *, url: str = "", content_type: str = "", body: str = ""
) -> dict[str, Any] | None:
    url_str = url if isinstance(url, str) else ""
    ct_str = content_type if isinstance(content_type, str) else ""
    body_str = body if isinstance(body, str) else ""

    try:
        parts = urlsplit(url_str)
        host = (parts.hostname or "").rstrip(".").lower()
        is_zhipin = not parts.netloc or host == "zhipin.com" or host.endswith(".zhipin.com")
        path = parts.path.rstrip("/")
    except ValueError:
        is_zhipin = False
        path = ""
        parts = None

    if is_zhipin and path in ("/web/passport/zp/verify.html", "/web/passport/zp/security.html"):
        return {
            "reason": "SECURITY_VERIFICATION_PAGE",
            "platform_code": CODE_ACCOUNT_RISK,
            "message": "命中 BOSS 直聘官方安全验证页，请先在日常 Chrome 完成验证",
            "source_path": path,
        }

    if is_zhipin and path == "/web/passport/zp/403.html":
        code = None
        if parts is not None:
            values = parse_qs(parts.query, keep_blank_values=True).get("code", [])
            if len(values) == 1:
                candidate = normalize_risk_code(values[0])
                if candidate in (CODE_IP_RESTRICTED, CODE_ACCOUNT_RESTRICTED):
                    code = candidate
        return {
            "reason": "ACCESS_RESTRICTED_PAGE",
            "platform_code": code or CODE_ACCOUNT_RISK,
            "message": "命中 BOSS 直聘 403 访问受限页，请先在日常 Chrome 核实并完成恢复",
            "source_path": path,
        }

    is_html = "html" in ct_str.lower() or body_str.lstrip().lower().startswith(
        ("<!doctype html", "<html")
    )
    if is_html:
        title_match = re.search(
            r"<title\b[^>]*>(.*?)</title\s*>", body_str, re.IGNORECASE | re.DOTALL
        )
        title = title_match.group(1).strip() if title_match else ""
        if any(marker in title for marker in ("安全验证", "安全校验", "风险验证", "验证码")):
            return {
                "reason": "SECURITY_VERIFICATION_PAGE",
                "platform_code": CODE_ACCOUNT_RISK,
                "message": f"页面触发安全验证（{title}），请先在日常 Chrome 处理",
                "source_path": path or None,
            }
        if "访问受限" in title or (
            re.search(r"<h[1-3]\b[^>]*>\s*访问受限\s*</h[1-3]\s*>", body_str, re.IGNORECASE)
            and any(marker in body_str for marker in ("异常行为", "违规访问", "暂时被禁止访问"))
        ):
            return {
                "reason": "ACCESS_RESTRICTED_PAGE",
                "platform_code": CODE_ACCOUNT_RISK,
                "message": "页面返回访问受限提示，请先在日常 Chrome 处理",
                "source_path": path or None,
            }
    return None


# 检测 BOSS 接口 JSON 响应是否包含风控码或安全拦截标记
def detect_risk_response(response: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(response, dict):
        return None
    sec_meta = response.get("__bridge_security_response__")
    if isinstance(sec_meta, dict):
        page_risk = detect_risk_page(
            url=str(sec_meta.get("url") or ""),
            content_type=str(sec_meta.get("content_type") or ""),
            body=str(sec_meta.get("body_snippet") or ""),
        )
        if page_risk is not None:
            return page_risk
        if sec_meta.get("http_status") == 403:
            return {
                "reason": "HTTP_403_FORBIDDEN",
                "platform_code": CODE_ACCOUNT_RISK,
                "message": "BOSS 接口返回 HTTP 403，已触发本地风控锁",
                "source_path": str(sec_meta.get("path") or "") or None,
            }

    risk_code = normalize_risk_code(response.get("code"))
    if risk_code is None:
        return None

    msg = response_message(response)
    if risk_code == CODE_STOKEN_EXPIRED:
        return {
            "reason": "CODE_37_RISK",
            "platform_code": CODE_STOKEN_EXPIRED,
            "message": msg or "触发 BOSS code 37（环境风控或 __zp_stoken__ 异常）",
            "source_path": None,
        }
    if risk_code == CODE_IP_RESTRICTED:
        return {
            "reason": "IP_RESTRICTED",
            "platform_code": CODE_IP_RESTRICTED,
            "message": msg or "触发 BOSS code 31（访问环境/IP 受限）",
            "source_path": None,
        }
    return {
        "reason": "ACCOUNT_RISK",
        "platform_code": risk_code,
        "message": msg or f"触发 BOSS 平台风控拦截 (code {risk_code})",
        "source_path": None,
    }
