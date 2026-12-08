# BOSS 直聘只读业务服务层：
# - get_status      : 聚合 CDP、Worker 页、登录态与 __zp_stoken__ 脱敏摘要、风控锁与统计
# - search_jobs     : 委派 search_flow 执行城市/筛选解析与慢节奏翻页
# - get_job_detail  : 支持 security_id / encrypt_job_id / job_url，在浏览器上下文抓取完整 JD
# - clear_risk_lock : 仅在用户显式调用时清理本地 data/risk_lock.json 风控锁

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.suite.modules.boss.api.schemas import (
    BossStatusResponse,
    JobDetailRequest,
    JobDetailResponse,
    JobSearchRequest,
    JobSearchResponse,
    RiskLockClearResponse,
)
from app.suite.modules.boss.driver.driver import BossApiError, BossDriver
from app.suite.modules.boss.driver.protocol import (
    field_dict,
    parse_job_card_payload,
    parse_job_detail_payload,
    parse_job_url,
)
from app.suite.modules.boss.risk.risk_lock import RiskLockActiveError, clear_lock, lock_status
from app.suite.modules.boss.risk.throttle import RequestThrottle
from app.suite.modules.boss.service.search_flow import run_job_search
from app.tunnel.engine.namespaces import WorkerKickLoopError


# 编排 BOSS 直聘只读查询与风控锁管理的核心服务类
class BossService:
    # 注入浏览器管理器、节流器、执行驱动与本地数据目录
    def __init__(
        self,
        browser: Any,
        throttle: RequestThrottle,
        driver: BossDriver,
        *,
        data_dir: Path,
    ) -> None:
        self.browser = browser
        self.throttle = throttle
        self.driver = driver
        self.data_dir = data_dir

    # 只读状态与诊断：绝不触发网络写操作，亦不绕过风控锁
    async def get_status(self) -> BossStatusResponse:
        cdp_connected = self.browser.connected
        worker_stats = self.browser.worker_stats()
        throttle_stats = self.throttle.stats()
        risk_info = lock_status(self.data_dir)

        logged_in: bool | None = None
        stoken_present: bool | None = None
        stoken_prefix: str | None = None
        user_summary: dict[str, Any] | None = None

        if cdp_connected:
            try:
                snap = await asyncio.wait_for(self.driver.inspect_session(), timeout=2.5)
                logged_in = snap.logged_in
                stoken_present = snap.stoken_present
                stoken_prefix = snap.stoken_sha256_prefix
                user_summary = {
                    "has_wt2_cookie": snap.has_wt2_cookie,
                    "stoken_present": snap.stoken_present,
                    "login_hint": (
                        "已检测到有效登录 Cookie 与 __zp_stoken__"
                        if snap.logged_in
                        else "未检测到完整登录 Cookie，请在日常 Chrome 登录 www.zhipin.com"
                    ),
                }
            except Exception:
                logged_in = None

        return BossStatusResponse(
            status="ok",
            cdp_connected=cdp_connected,
            worker_ready=bool(worker_stats.get("worker_ready")),
            worker_url=self.browser.worker_url(),
            logged_in=logged_in,
            stoken_present=stoken_present,
            stoken_sha256_prefix=stoken_prefix,
            user_summary=user_summary,
            risk_lock=risk_info,
            throttle_stats=throttle_stats,
            worker_stats=worker_stats,
        )

    # 将底层风控或平台异常统一映射为清晰的 HTTPException
    @staticmethod
    def _raise_http_for_error(exc: Exception) -> None:
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if isinstance(exc, RiskLockActiveError):
            raise HTTPException(status_code=423, detail=exc.to_detail()) from exc
        if isinstance(exc, WorkerKickLoopError):
            raise HTTPException(status_code=503, detail=exc.to_detail()) from exc
        if isinstance(exc, BossApiError):
            status = 429 if exc.rate_limited else 502
            raise HTTPException(
                status_code=status,
                detail={
                    "error_code": "RATE_LIMITED" if exc.rate_limited else "BOSS_API_ERROR",
                    "message": str(exc),
                },
            ) from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    # 职位搜索与多维筛选
    async def search_jobs(self, req: JobSearchRequest) -> JobSearchResponse:
        return await run_job_search(self.driver, req, self._raise_http_for_error)

    # 获取完整 JD 详情：支持 security_id、encrypt_job_id 或 job_url，统一在浏览器上下文执行
    async def get_job_detail(self, req: JobDetailRequest) -> JobDetailResponse:
        security_id = (req.security_id or "").strip()
        encrypt_job_id = (req.encrypt_job_id or "").strip()
        lid = (req.lid or "").strip()

        if req.job_url and req.job_url.strip():
            try:
                parsed_url = parse_job_url(req.job_url.strip())
            except ValueError as exc:
                self._raise_http_for_error(exc)
            encrypt_job_id = encrypt_job_id or parsed_url["encrypt_job_id"]
            security_id = security_id or parsed_url["security_id"]
            lid = lid or parsed_url["lid"]

        detail_dict: dict[str, Any] | None = None

        # 1. 有 security_id 时优先走卡片点击/预览（贴近网页真实点击）
        if security_id:
            try:
                try:
                    raw_card = await self.driver.fetch_job_card(
                        security_id, lid, encrypt_job_id=encrypt_job_id
                    )
                except TypeError:
                    raw_card = await self.driver.fetch_job_card(security_id, lid)
                zp_data = field_dict(raw_card, "zpData")
                detail_dict = parse_job_card_payload(
                    zp_data,
                    fallback_security_id=security_id,
                    fallback_job_id=encrypt_job_id,
                )
            except RiskLockActiveError as exc:
                self._raise_http_for_error(exc)
            except BossApiError as exc:
                if exc.rate_limited or req.card_only or not encrypt_job_id:
                    self._raise_http_for_error(exc)
            except Exception as exc:
                if req.card_only or not encrypt_job_id:
                    self._raise_http_for_error(exc)

        # 2. 未命中或缺少 JD 正文且允许回退时，导航至职位详情页读取完整正文
        need_detail_fallback = (
            not req.card_only
            and bool(encrypt_job_id)
            and (
                detail_dict is None
                or not str(detail_dict.get("description") or "").strip()
            )
        )
        if need_detail_fallback:
            try:
                try:
                    raw_detail = await self.driver.fetch_job_detail(
                        encrypt_job_id,
                        security_id=security_id,
                        lid=lid,
                    )
                except TypeError:
                    raw_detail = await self.driver.fetch_job_detail(encrypt_job_id)
                zp_data = field_dict(raw_detail, "zpData")
                parsed_detail = parse_job_detail_payload(
                    zp_data, fallback_security_id=security_id
                )
                if detail_dict is None:
                    detail_dict = parsed_detail
                else:
                    for key, val in parsed_detail.items():
                        if val and not detail_dict.get(key):
                            detail_dict[key] = val
            except Exception as exc:
                if detail_dict is None:
                    self._raise_http_for_error(exc)
                if isinstance(exc, RiskLockActiveError) or (
                    isinstance(exc, BossApiError) and exc.rate_limited
                ):
                    self._raise_http_for_error(exc)

        if detail_dict is None:
            raise HTTPException(status_code=404, detail="职位不存在、已下架或未返回有效详情数据")

        return JobDetailResponse(**detail_dict)

    # 显式清理本地风控锁（仅在用户在日常 Chrome 手动处理验证后调用）
    async def clear_risk_lock(self) -> RiskLockClearResponse:
        cleared = clear_lock(self.data_dir)
        if hasattr(self.browser, "reset_kick_breaker"):
            res = self.browser.reset_kick_breaker()
            if inspect.isawaitable(res):
                await res
        current = lock_status(self.data_dir)
        msg = (
            "已清理本地风控锁（data/risk_lock.json）。"
            "请确认已在日常 Chrome 正常访问 BOSS 直聘后再继续查询。"
            if cleared
            else "当前不存在本地风控锁，无需清理。"
        )
        return RiskLockClearResponse(
            ok=True,
            cleared=cleared,
            message=msg,
            risk_lock=current,
        )
