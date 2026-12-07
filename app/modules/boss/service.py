# BOSS 直聘只读业务服务层：
# - get_status      : 聚合 CDP、Worker 页、登录态与 __zp_stoken__ 脱敏摘要、风控锁与统计
# - search_jobs     : 城市/筛选解析、慢节奏翻页、本地福利 AND 过滤、列表级活跃度筛选与提示
# - get_job_detail  : 支持 security_id / encrypt_job_id / job_url，在浏览器上下文抓取完整 JD
# - clear_risk_lock : 仅在用户显式调用时清理本地 data/risk_lock.json 风控锁

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.engine.namespaces import WorkerKickLoopError
from app.modules.boss.driver import BossApiError, BossDriver
from app.modules.boss.protocol import (
    BOSS_INTERNSHIP_RESPONSE_JOB_TYPE,
    DEGREE_CODES,
    EXPERIENCE_CODES,
    INDUSTRY_CODES,
    JOB_TYPE_CODES,
    NATIONWIDE_CITY,
    SALARY_CODES,
    SCALE_CODES,
    STAGE_CODES,
    ParsedJobItem,
    evaluate_list_active,
    field_dict,
    match_welfare_all,
    normalize_welfare_terms,
    parse_job_card_payload,
    parse_job_detail_payload,
    parse_job_url,
    resolve_active_level,
    resolve_city_code,
    resolve_lookup_codes,
)
from app.modules.boss.risk_lock import RiskLockActiveError, clear_lock, lock_status
from app.modules.boss.schemas import (
    BossStatusResponse,
    JobDetailRequest,
    JobDetailResponse,
    JobSearchRequest,
    JobSearchResponse,
    JobSummaryItem,
    RiskLockClearResponse,
)
from app.modules.boss.throttle import RequestThrottle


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

    # 职位搜索与多维筛选（含本地多福利 AND 过滤、可选补抓页与安全列表级活跃度筛选）
    async def search_jobs(self, req: JobSearchRequest) -> JobSearchResponse:
        try:
            city_code, city_name = resolve_city_code(req.city)
            salary_code = resolve_lookup_codes(req.salary, SALARY_CODES, "薪资范围")
            experience_code = resolve_lookup_codes(req.experience, EXPERIENCE_CODES, "经验要求")
            degree_code = resolve_lookup_codes(req.degree, DEGREE_CODES, "学历要求")
            scale_code = resolve_lookup_codes(req.scale, SCALE_CODES, "公司规模")
            stage_code = resolve_lookup_codes(req.stage, STAGE_CODES, "融资阶段")
            industry_code = resolve_lookup_codes(req.industry, INDUSTRY_CODES, "行业类型")
            job_type_code = resolve_lookup_codes(req.job_type, JOB_TYPE_CODES, "职位类型")
            welfare_terms = normalize_welfare_terms(req.welfare)
            active_level = resolve_active_level(req.active)
        except ValueError as exc:
            self._raise_http_for_error(exc)

        has_local_filter = bool(welfare_terms) or bool(active_level)
        max_scan = (
            req.max_scan_pages if req.max_scan_pages is not None else (3 if has_local_filter else 1)
        )
        strict_internship = job_type_code == "1902"

        matched_items: list[JobSummaryItem] = []
        seen_ids: set[str] = set()
        raw_seen_count = 0
        pages_scanned = 0
        active_unknown_count = 0
        total_reported: int | None = None
        has_more = False
        warnings: list[str] = []

        for offset in range(max_scan):
            current_page = req.page + offset
            form_data: dict[str, Any] = {
                "page": current_page,
                "pageSize": req.page_size,
                "city": city_code or "",
                "query": req.keyword.strip(),
                "expectInfo": "",
                "multiSubway": "",
                "multiBusinessDistrict": "",
                "position": "",
                "jobType": job_type_code or "",
                "salary": salary_code or "",
                "experience": experience_code or "",
                "degree": degree_code or "",
                "industry": industry_code or "",
                "scale": scale_code or "",
                "stage": stage_code or "",
                "scene": 1,
                "encryptExpectId": "",
            }

            try:
                raw_resp = await self.driver.search_jobs_page(form_data)
            except Exception as exc:
                self._raise_http_for_error(exc)

            pages_scanned += 1
            zp_data = field_dict(raw_resp, "zpData")
            raw_list = zp_data.get("jobList")
            if not isinstance(raw_list, list):
                raw_list = []

            if total_reported is None and isinstance(zp_data.get("totalCount"), int):
                total_reported = zp_data["totalCount"]
            has_more = bool(zp_data.get("hasMore"))

            if not raw_list:
                has_more = False
                break

            for raw_item in raw_list:
                if not isinstance(raw_item, dict):
                    continue
                raw_seen_count += 1
                parsed = ParsedJobItem.from_api(raw_item)
                dedup_key = (
                    parsed.job_id or parsed.security_id or f"{parsed.title}:{parsed.company}"
                )
                if dedup_key in seen_ids:
                    continue
                seen_ids.add(dedup_key)

                # 严格城市二次校验（排除“全国”）
                if city_name and city_name != NATIONWIDE_CITY and parsed.city:
                    if city_name not in parsed.city:
                        continue

                # 严格实习岗位过滤（BOSS jobType=1902 列表常混入校招全职）
                if strict_internship and str(parsed.raw_job_type) != str(
                    BOSS_INTERNSHIP_RESPONSE_JOB_TYPE
                ):
                    continue

                # 列表级安全活跃度过滤（绝不自动对每条列表项连发 job_card 触发风控）
                if active_level:
                    decision, desc = evaluate_list_active(raw_item, active_level)
                    if decision == "reject":
                        continue
                    if decision == "unknown":
                        active_unknown_count += 1
                        continue
                    if desc and not parsed.boss_active_desc:
                        parsed.boss_active_desc = desc

                # 多福利关键词本地 AND 真实过滤
                if welfare_terms:
                    matched_welfare = match_welfare_all(
                        welfare_terms,
                        parsed.welfare,
                        parsed.job_labels,
                    )
                    if not matched_welfare:
                        continue
                    parsed.matched_welfare = matched_welfare

                matched_items.append(
                    JobSummaryItem(
                        job_id=parsed.job_id,
                        security_id=parsed.security_id,
                        lid=parsed.lid,
                        job_url=parsed.job_url,
                        title=parsed.title,
                        company=parsed.company,
                        salary=parsed.salary,
                        city=parsed.city,
                        district=parsed.district,
                        experience=parsed.experience,
                        education=parsed.education,
                        skills=parsed.skills,
                        welfare=parsed.welfare,
                        job_labels=parsed.job_labels,
                        industry=parsed.industry,
                        scale=parsed.scale,
                        stage=parsed.stage,
                        boss_name=parsed.boss_name,
                        boss_title=parsed.boss_title,
                        boss_online=parsed.boss_online,
                        boss_active=parsed.boss_active,
                        boss_active_desc=parsed.boss_active_desc,
                        employment_type=parsed.employment_type,
                        days_per_week=parsed.days_per_week,
                        least_month=parsed.least_month,
                        matched_welfare=parsed.matched_welfare,
                    )
                )
                if len(matched_items) >= req.page_size:
                    break

            if len(matched_items) >= req.page_size or not has_more:
                break

        if active_level and active_level != "online" and active_unknown_count > 0:
            warnings.append(
                f"有 {active_unknown_count} 条职位列表项未携带 activeTimeDesc 已被保守排除；"
                "为避免逐条批量刷详情触发平台风控，本服务仅在列表层安全筛选活跃度。"
                "如需核实单条职位精确活跃时间，请对目标职位按需调用 get_job_detail。"
            )
        if (
            welfare_terms
            and len(matched_items) < req.page_size
            and pages_scanned >= max_scan
            and has_more
        ):
            warnings.append(
                f"已达到最大补抓页数上限（max_scan_pages={max_scan}），"
                f"当前命中 {len(matched_items)} 条满足福利条件"
                f"（{' + '.join(welfare_terms)}）的职位。"
            )

        return JobSearchResponse(
            items=matched_items,
            total=total_reported,
            page=req.page,
            page_size=req.page_size,
            has_more=has_more,
            pages_scanned=pages_scanned,
            raw_seen_count=raw_seen_count,
            filtered_count=len(matched_items),
            active_unknown_count=active_unknown_count,
            applied_filters={
                "keyword": req.keyword.strip(),
                "city": city_name or req.city,
                "city_code": city_code,
                "salary_code": salary_code,
                "experience_code": experience_code,
                "degree_code": degree_code,
                "scale_code": scale_code,
                "stage_code": stage_code,
                "industry_code": industry_code,
                "job_type_code": job_type_code,
                "welfare": welfare_terms,
                "active": active_level,
                "max_scan_pages": max_scan,
            },
            warnings=warnings,
        )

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

        # 1. 有 security_id 时优先走 /wapi/zpgeek/job/card.json（贴近网页真实点击）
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

        # 2. 未走 card.json 或缺少 JD 正文且允许回退时，再按慢节流调 detail.json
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
            import inspect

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
