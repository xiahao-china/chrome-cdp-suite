# BOSS 直聘 URL 解析与搜索列表/卡片/详情载荷归一化解析器。

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.suite.modules.boss.driver.filters import (
    employment_type_from_raw,
    is_boss_online,
    safe_text,
)
from app.suite.modules.boss.driver.protocol_data.endpoints import BASE_URL
from app.suite.modules.boss.risk.risk import is_zhipin_url

_JOB_DETAIL_URL_RE = re.compile(r"/job_detail/([A-Za-z0-9_~-]+)\.html")


# 从字典中安全提取标量字段并转为字符串
def field_text(data: Any, key: str, default: str = "") -> str:
    value = data.get(key) if isinstance(data, dict) else None
    if value is None or isinstance(value, (dict, list, tuple)):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    return value if isinstance(value, str) else safe_text(value)


# 从字典中安全提取非空字符串列表字段
def field_str_list(data: Any, key: str) -> list[str]:
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


# 从字典中安全提取嵌套字典字段
def field_dict(data: Any, key: str) -> dict[str, Any]:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else {}


# 过滤非标量与非有限浮点，仅保留 int/str 或 None
def scalar_or_none(value: Any) -> int | str | None:
    if value is None or isinstance(value, (dict, list, tuple, bool)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (int, str)):
        return value
    return safe_text(value) or None


# 根据 encryptJobId 拼接 BOSS 公开职位详情页 URL
def job_public_url(encrypt_job_id: str) -> str:
    if not encrypt_job_id:
        return ""
    return f"{BASE_URL}/job_detail/{encrypt_job_id}.html"


# 从 BOSS 职位详情 URL 解析提取 encrypt_job_id 与 query 参数
def parse_job_url(job_url: str) -> dict[str, str]:
    if not is_zhipin_url(job_url):
        raise ValueError("仅支持 zhipin.com 域名下的职位详情 URL")
    parts = urlsplit(job_url)
    match = _JOB_DETAIL_URL_RE.search(parts.path)
    query = parse_qs(parts.query, keep_blank_values=False)
    encrypt_job_id = match.group(1) if match else ""
    security_id = (query.get("securityId") or [""])[0].strip()
    lid = (query.get("lid") or [""])[0].strip()
    if not encrypt_job_id and not security_id:
        raise ValueError("无法从 job_url 中解析 encryptJobId 或 securityId，请检查链接格式")
    return {
        "encrypt_job_id": encrypt_job_id,
        "security_id": security_id,
        "lid": lid,
    }


# 表示解析归一化后的单条 BOSS 职位摘要数据结构
@dataclass
class ParsedJobItem:
    job_id: str
    security_id: str
    lid: str
    job_url: str
    title: str
    company: str
    salary: str
    city: str
    district: str
    experience: str
    education: str
    skills: list[str] = field(default_factory=list)
    welfare: list[str] = field(default_factory=list)
    job_labels: list[str] = field(default_factory=list)
    industry: str = ""
    scale: str = ""
    stage: str = ""
    boss_name: str = ""
    boss_title: str = ""
    boss_online: bool = False
    boss_active: str = "离线"
    boss_active_desc: str = ""
    raw_job_type: int | str | None = None
    employment_type: str = ""
    days_per_week: str = ""
    least_month: str = ""
    matched_welfare: list[str] = field(default_factory=list)

    # 将 BOSS 列表接口原始 JSON 字典解析为 ParsedJobItem
    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> ParsedJobItem:
        if not isinstance(raw, dict):
            raw = {}
        job_id = field_text(raw, "encryptJobId")
        raw_job_type = scalar_or_none(raw.get("jobType"))
        online = is_boss_online(raw.get("bossOnline"))
        active_desc = field_text(raw, "activeTimeDesc")
        return cls(
            job_id=job_id,
            security_id=field_text(raw, "securityId"),
            lid=field_text(raw, "lid"),
            job_url=job_public_url(job_id),
            title=field_text(raw, "jobName"),
            company=field_text(raw, "brandName"),
            salary=field_text(raw, "salaryDesc"),
            city=field_text(raw, "cityName"),
            district=field_text(raw, "areaDistrict"),
            experience=field_text(raw, "jobExperience"),
            education=field_text(raw, "jobDegree"),
            skills=field_str_list(raw, "skills"),
            welfare=field_str_list(raw, "welfareList"),
            job_labels=field_str_list(raw, "jobLabels"),
            industry=field_text(raw, "brandIndustry"),
            scale=field_text(raw, "brandScaleName"),
            stage=field_text(raw, "brandStageName"),
            boss_name=field_text(raw, "bossName"),
            boss_title=field_text(raw, "bossTitle"),
            boss_online=online,
            boss_active="在线" if online else (active_desc or "离线"),
            boss_active_desc=active_desc,
            raw_job_type=raw_job_type,
            employment_type=employment_type_from_raw(raw_job_type),
            days_per_week=field_text(raw, "daysPerWeekDesc"),
            least_month=field_text(raw, "leastMonthDesc"),
        )


# 解析 BOSS detail.json 接口返回的完整职位 JD 详情
def parse_job_detail_payload(
    zp_data: dict[str, Any], *, fallback_security_id: str = ""
) -> dict[str, Any] | None:
    job_info = field_dict(zp_data, "jobInfo")
    if not job_info:
        return None
    boss_info = field_dict(zp_data, "bossInfo")
    brand_info = field_dict(zp_data, "brandComInfo")
    job_id = field_text(job_info, "encryptJobId")
    sec_id = field_text(job_info, "securityId") or fallback_security_id
    raw_job_type = scalar_or_none(job_info.get("jobType"))
    skills = (
        field_str_list(job_info, "showSkills")
        or field_str_list(job_info, "jobLabels")
        or field_str_list(job_info, "skills")
    )
    welfare = field_str_list(brand_info, "labels") or field_str_list(job_info, "welfareList")
    return {
        "job_id": job_id,
        "security_id": sec_id,
        "job_url": job_public_url(job_id),
        "title": field_text(job_info, "jobName"),
        "company": field_text(brand_info, "brandName"),
        "salary": field_text(job_info, "salaryDesc"),
        "city": field_text(job_info, "cityName"),
        "district": field_text(job_info, "areaDistrict"),
        "address": field_text(job_info, "address"),
        "experience": field_text(job_info, "experienceName"),
        "education": field_text(job_info, "degreeName"),
        "description": field_text(zp_data, "jobDetail") or field_text(job_info, "postDescription"),
        "skills": skills,
        "welfare": welfare,
        "company_info": {
            "brand_name": field_text(brand_info, "brandName"),
            "fullname": field_text(brand_info, "fullname"),
            "industry": field_text(brand_info, "industryName"),
            "scale": field_text(brand_info, "scaleName"),
            "stage": field_text(brand_info, "stageName"),
        },
        "boss_name": field_text(boss_info, "name"),
        "boss_title": field_text(boss_info, "title"),
        "boss_active": field_text(boss_info, "activeTimeDesc")
        or ("在线" if is_boss_online(boss_info.get("bossOnline")) else "离线"),
        "raw_job_type": raw_job_type,
        "employment_type": employment_type_from_raw(raw_job_type),
        "days_per_week": field_text(job_info, "daysPerWeekDesc"),
        "least_month": field_text(job_info, "leastMonthDesc"),
        "pay_type": field_text(job_info, "payTypeDesc"),
        "source_endpoint": "job_detail",
    }


# 解析 BOSS card.json 卡片接口返回的职位详情数据
def parse_job_card_payload(
    zp_data: dict[str, Any], *, fallback_security_id: str = "", fallback_job_id: str = ""
) -> dict[str, Any] | None:
    card = field_dict(zp_data, "jobCard")
    if not card:
        return None
    job_id = field_text(card, "encryptJobId") or fallback_job_id
    sec_id = field_text(card, "securityId") or fallback_security_id
    raw_job_type = scalar_or_none(card.get("jobType"))
    return {
        "job_id": job_id,
        "security_id": sec_id,
        "job_url": job_public_url(job_id),
        "title": field_text(card, "jobName"),
        "company": field_text(card, "brandName"),
        "salary": field_text(card, "salaryDesc"),
        "city": field_text(card, "cityName"),
        "district": field_text(card, "areaDistrict"),
        "address": field_text(card, "address"),
        "experience": field_text(card, "experienceName") or field_text(card, "jobExperience"),
        "education": field_text(card, "degreeName") or field_text(card, "jobDegree"),
        "description": field_text(card, "postDescription"),
        "skills": field_str_list(card, "jobLabels") or field_str_list(card, "skills"),
        "welfare": field_str_list(card, "welfareList"),
        "company_info": {
            "brand_name": field_text(card, "brandName"),
            "fullname": field_text(card, "companyName"),
            "industry": field_text(card, "brandIndustry"),
            "scale": field_text(card, "brandScaleName"),
            "stage": field_text(card, "brandStageName"),
        },
        "boss_name": field_text(card, "bossName"),
        "boss_title": field_text(card, "bossTitle"),
        "boss_active": field_text(card, "activeTimeDesc")
        or ("在线" if is_boss_online(card.get("bossOnline")) else "离线"),
        "raw_job_type": raw_job_type,
        "employment_type": employment_type_from_raw(raw_job_type),
        "days_per_week": field_text(card, "daysPerWeekDesc"),
        "least_month": field_text(card, "leastMonthDesc"),
        "pay_type": field_text(card, "payTypeDesc"),
        "source_endpoint": "job_card",
    }
