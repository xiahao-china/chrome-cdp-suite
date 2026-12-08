# BOSS 直聘多页扫描与多维本地过滤流程

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.suite.modules.boss.api.schemas import JobSearchRequest, JobSearchResponse, JobSummaryItem
from app.suite.modules.boss.driver.driver import BossDriver
from app.suite.modules.boss.driver.protocol import (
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
    resolve_active_level,
    resolve_city_code,
    resolve_lookup_codes,
)


# 将内部 ParsedJobItem 转换为对外响应模型 JobSummaryItem
def _to_summary_item(parsed: ParsedJobItem) -> JobSummaryItem:
    return JobSummaryItem(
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


# 执行 BOSS 搜索请求的多页补抓与本地筛选
async def run_job_search(
    driver: BossDriver,
    req: JobSearchRequest,
    raise_http_for_error: Callable[[Exception], None],
) -> JobSearchResponse:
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
        raise_http_for_error(exc)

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
            raw_resp = await driver.search_jobs_page(form_data)
        except Exception as exc:
            raise_http_for_error(exc)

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

            if city_name and city_name != NATIONWIDE_CITY and parsed.city:
                if city_name not in parsed.city:
                    continue

            if strict_internship and str(parsed.raw_job_type) != str(
                BOSS_INTERNSHIP_RESPONSE_JOB_TYPE
            ):
                continue

            if active_level:
                decision, desc = evaluate_list_active(raw_item, active_level)
                if decision == "reject":
                    continue
                if decision == "unknown":
                    active_unknown_count += 1
                    continue
                if desc and not parsed.boss_active_desc:
                    parsed.boss_active_desc = desc

            if welfare_terms:
                matched_welfare = match_welfare_all(
                    welfare_terms,
                    parsed.welfare,
                    parsed.job_labels,
                )
                if not matched_welfare:
                    continue
                parsed.matched_welfare = matched_welfare

            matched_items.append(_to_summary_item(parsed))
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
