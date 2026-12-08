# BOSS 直聘 Playwright 真实页面操作驱动（零手搓 HTTP/fetch）：
# 核心原则：严格只读 + 真实 UI 驱动 + 命中风控立即原子写入 data/risk_lock.json

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from app.suite.modules.boss.driver.card_navigator import (
    BossApiError,
    detect_dom_risk,
    execute_card_click,
    execute_detail_page,
    execute_search_page,
    pick_captured_json,
)
from app.suite.modules.boss.driver.protocol import (
    WEB_GEEK_JOB_URL,
    detect_risk_response,
    is_platform_success_code,
    response_message,
)
from app.suite.modules.boss.risk.risk_lock import (
    ABSENT_STOKEN,
    RiskLockActiveError,
    raise_if_locked,
    stoken_hash_from_cookies,
    write_lock,
)
from app.suite.modules.boss.risk.throttle import RequestThrottle

logger = logging.getLogger(__name__)

# 兼容旧引用名
_detect_dom_risk = detect_dom_risk
_pick_captured_json = pick_captured_json


# 登录态与 __zp_stoken__ 脱敏检查快照
@dataclass(slots=True)
class BossSessionSnapshot:
    logged_in: bool
    has_wt2_cookie: bool
    stoken_present: bool
    stoken_sha256_prefix: str | None
    worker_ready: bool
    worker_url: str | None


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

    # 根据风控检测结果字典触发本地风控锁并阻断后续请求
    async def _trip_risk_from_dict(self, risk_info: dict[str, Any]) -> None:
        await self._trip_risk_lock(
            reason=risk_info["reason"],
            platform_code=risk_info["platform_code"],
            message=risk_info["message"],
            source_path=risk_info.get("source_path"),
        )

    # 校验页面与响应风控状态；命中风险码立即锁定，命中限流抛 BossApiError(rate_limited=True)
    async def _validate_payload_and_risk(
        self,
        payload: dict[str, Any] | None,
        dom_risk: dict[str, Any] | None,
    ) -> None:
        if dom_risk is not None:
            await self._trip_risk_from_dict(dom_risk)
        if not isinstance(payload, dict):
            return
        risk = detect_risk_response(payload)
        if risk is not None:
            await self._trip_risk_from_dict(risk)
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

        # 执行 BOSS 职位搜索页加载与接口捕获
        async def _execute() -> dict[str, Any]:
            return await execute_search_page(
                browser=self.browser,
                data_dir=self.data_dir,
                search_url=search_url,
                target_page=target_page,
                query_kw=query_kw,
                request_timeout_ms=self.request_timeout_ms,
                validate_fn=self._validate_payload_and_risk,
                trip_fn=self._trip_risk_from_dict,
            )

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

        # 执行搜索结果卡片点击并捕获 card.json 详情响应
        async def _execute() -> dict[str, Any]:
            return await execute_card_click(
                browser=self.browser,
                data_dir=self.data_dir,
                security_id=security_id,
                lid=lid,
                encrypt_job_id=encrypt_job_id,
                request_timeout_ms=self.request_timeout_ms,
                validate_fn=self._validate_payload_and_risk,
                trip_fn=self._trip_risk_from_dict,
            )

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

        # 执行职位详情页直接打开并提取完整 JD 数据
        async def _execute() -> dict[str, Any]:
            return await execute_detail_page(
                browser=self.browser,
                data_dir=self.data_dir,
                encrypt_job_id=encrypt_job_id,
                security_id=security_id,
                lid=lid,
                request_timeout_ms=self.request_timeout_ms,
                validate_fn=self._validate_payload_and_risk,
            )

        return await self.throttle.run(_execute, profile="detail")
