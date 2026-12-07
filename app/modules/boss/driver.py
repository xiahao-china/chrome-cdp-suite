# BOSS 直聘浏览器上下文执行驱动：
# 核心原则：
# 1. 严格只读：所有请求必须命中 ALLOWED_READ_PATHS 白名单，绝不执行任何写操作
# 2. 零 httpx / 零 headless：全部请求都在日常 Chrome 的 https://www.zhipin.com Worker 页内
#    通过 fetch(..., { credentials: 'include' }) 执行，天然复用真实 TLS 指纹与 __zp_stoken__
# 3. 风控硬拦截：每次请求前检查 data/risk_lock.json；响应命中 code 37 / 31 / 32 / 35 / 36 / 38
#    或 HTTP 403 / 安全验证页时立即原子写盘锁定并抛 RiskLockActiveError

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.modules.boss.protocol import (
    DETAIL_URL,
    JOB_CARD_URL,
    SEARCH_URL,
    USER_INFO_URL,
    WEB_GEEK_JOB_URL,
    detect_risk_page,
    detect_risk_response,
    ensure_read_only_url,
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

# 注入到 BOSS Worker 页内执行的同域 fetch 脚本（使用真实浏览器 Cookie 与凭证）
_FETCH_SCRIPT = r"""
async ({method, url, params, data, referer, timeoutMs, traceId}) => {
    const controller = new AbortController();
    let timer;
    const deadline = new Promise((_, reject) => {
        timer = setTimeout(() => {
            controller.abort();
            reject(new Error('browser fetch deadline exceeded'));
        }, timeoutMs);
    });
    try {
        return await Promise.race([deadline, (async () => {
            let fetchUrl = url;
            if (params && Object.keys(params).length > 0) {
                const sp = new URLSearchParams();
                for (const [k, v] of Object.entries(params)) {
                    if (v !== null && v !== undefined) sp.append(k, String(v));
                }
                const qs = sp.toString();
                if (qs) fetchUrl = url + '?' + qs;
            }

            const options = {
                method: method,
                signal: controller.signal,
                credentials: 'include',
                headers: {
                    'Accept': 'application/json, text/plain, */*',
                    'Referer': referer,
                    'X-Requested-With': 'XMLHttpRequest',
                    'traceid': traceId,
                },
            };

            if (method === 'POST' && data) {
                options.headers['Content-Type'] = 'application/x-www-form-urlencoded';
                const formData = new URLSearchParams();
                for (const [k, v] of Object.entries(data)) {
                    formData.append(k, v === null || v === undefined ? '' : String(v));
                }
                options.body = formData.toString();
            }

            const resp = await fetch(fetchUrl, options);
            const contentType = resp.headers.get('Content-Type') || '';
            if (resp.status === 403) {
                return {
                    code: 36,
                    message: 'HTTP 403 forbidden',
                    zpData: {},
                    __bridge_security_response__: {
                        http_status: 403,
                        url: resp.url,
                        content_type: contentType,
                        body_snippet: '',
                    },
                };
            }
            if (resp.status === 429) {
                return {
                    code: 9,
                    message: 'HTTP 429 rate limited',
                    zpData: {},
                };
            }
            const body = await resp.text();
            try {
                const parsed = JSON.parse(body);
                if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
                    for (const key of Object.keys(parsed)) {
                        if (key.startsWith('__bridge_')) delete parsed[key];
                    }
                    return parsed;
                }
                return {code: -1, message: 'response JSON is not an object', zpData: {}};
            } catch (_err) {
                return {
                    code: -1,
                    message: 'response is not JSON',
                    zpData: {},
                    __bridge_security_response__: {
                        http_status: resp.status,
                        url: resp.url,
                        content_type: contentType,
                        body_snippet: body.slice(0, 1200),
                    },
                };
            }
        })()]);
    } catch (err) {
        return {
            code: -1,
            message: String(err && err.message ? err.message : err),
            zpData: {},
            __bridge_request_error__: true,
        };
    } finally {
        clearTimeout(timer);
    }
}
"""


# 平台非风控业务错误异常（如限流 code 9 或接口返回非 0 业务码）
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


# 在已附着的 Chrome Worker 页内执行只读 BOSS 请求并统一处理风控锁与限速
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

    # 检查当前浏览器上下文中的登录态与 __zp_stoken__ 存在性（绝不返回明文凭据）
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
            "已立即写入本地风控锁并阻断后续请求，请在日常 Chrome 手动完成验证后显式解锁。",
            lock=lock,
            request_sent=True,
        )

    # 在 Worker 页中执行单次只读 fetch（带风控预检、单并发慢节奏限速与响应风控拦截）
    async def fetch_read_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        referer: str = WEB_GEEK_JOB_URL,
        throttle_profile: Literal["default", "detail"] = "default",
    ) -> dict[str, Any]:
        ensure_read_only_url(url)
        # 1. 发请求前先检查本地风控锁（fail-closed）
        raise_if_locked(self.data_dir)

        async def _execute() -> dict[str, Any]:
            # 进入互斥锁后再次确认风控锁，避免排队期间前一个请求刚触发风控
            raise_if_locked(self.data_dir)
            page = await self.browser.ensure_worker_page()

            # 检查当前 Worker 页本身是否已被平台重定向到安全验证或 403 受限页
            page_risk = detect_risk_page(url=str(getattr(page, "url", "") or ""))
            if page_risk is not None:
                await self._trip_risk_lock(
                    reason=page_risk["reason"],
                    platform_code=page_risk["platform_code"],
                    message=page_risk["message"],
                    source_path=page_risk.get("source_path"),
                )

            payload = {
                "method": method.upper(),
                "url": url,
                "params": params or {},
                "data": data,
                "referer": referer,
                "timeoutMs": self.request_timeout_ms,
                "traceId": f"F-{uuid.uuid4().hex[:16]}",
            }
            result = await page.evaluate(_FETCH_SCRIPT, payload)
            self.browser.record_worker_request()

            if not isinstance(result, dict):
                raise BossApiError("浏览器 fetch 返回非对象响应")

            # 检查响应是否命中平台风控码或安全验证 HTML 页
            risk = detect_risk_response(result)
            if risk is not None:
                await self._trip_risk_lock(
                    reason=risk["reason"],
                    platform_code=risk["platform_code"],
                    message=risk["message"],
                    source_path=risk.get("source_path"),
                )

            code = result.get("code")
            if code in (9, "9"):
                raise BossApiError(
                    response_message(result) or "触发 BOSS 平台限流 (code 9)，请稍后再试",
                    code=9,
                    rate_limited=True,
                )

            if not is_platform_success_code(code):
                raise BossApiError(
                    response_message(result) or f"BOSS 接口返回异常业务码: {code}",
                    code=int(code)
                    if isinstance(code, int) and not isinstance(code, bool)
                    else None,
                )

            return result

        return await self.throttle.run(_execute, profile=throttle_profile)

    # 调用只读职位搜索接口（POST + form-urlencoded，与真机网页行为一致）
    async def search_jobs_page(self, form_data: dict[str, Any]) -> dict[str, Any]:
        return await self.fetch_read_json(
            "POST",
            SEARCH_URL,
            data=form_data,
            referer=WEB_GEEK_JOB_URL,
        )

    # 调用只读职位详情接口（按 encryptJobId 查询完整 JD，使用详情慢节流）
    async def fetch_job_detail(self, encrypt_job_id: str) -> dict[str, Any]:
        return await self.fetch_read_json(
            "GET",
            DETAIL_URL,
            params={"encryptJobId": encrypt_job_id},
            referer=WEB_GEEK_JOB_URL,
            throttle_profile="detail",
        )

    # 调用只读职位卡片接口（按 securityId 与可选 lid 查询 JD 卡片，使用详情慢节流）
    async def fetch_job_card(self, security_id: str, lid: str = "") -> dict[str, Any]:
        return await self.fetch_read_json(
            "GET",
            JOB_CARD_URL,
            params={"securityId": security_id, "lid": lid},
            referer=WEB_GEEK_JOB_URL,
            throttle_profile="detail",
        )

    # 调用只读用户信息接口（仅在需要简要账号诊断时可选使用）
    async def fetch_user_info(self) -> dict[str, Any]:
        return await self.fetch_read_json(
            "GET",
            USER_INFO_URL,
            referer="https://www.zhipin.com/",
        )
