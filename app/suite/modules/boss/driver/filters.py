# BOSS 直聘城市/标签编码解析与本地福利、活跃度过滤逻辑。

from __future__ import annotations

import difflib
import re
from collections.abc import Mapping
from typing import Any

from app.suite.modules.boss.driver.protocol_data.dict_filters import (
    ACTIVE_DESC_RANK,
    ACTIVE_LEVEL_ALIASES,
    ACTIVE_LEVELS,
    WELFARE_KEYWORDS,
)
from app.suite.modules.boss.driver.protocol_data.dict_geo import CITY_CODES, CODE_TO_CITY
from app.suite.modules.boss.driver.protocol_data.endpoints import (
    _MAX_TEXT_INT_BITS,
    BOSS_INTERNSHIP_RESPONSE_JOB_TYPE,
)


# 将标量值安全转换为去首尾空白的字符串
def safe_text(value: Any) -> str:
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value.bit_length() > _MAX_TEXT_INT_BITS
    ):
        return ""
    try:
        return str(value)
    except (ValueError, RecursionError):
        return ""


# 将城市中文名或数字码解析为 BOSS 城市编码与规范名
def resolve_city_code(city: str | None) -> tuple[str | None, str | None]:
    if not city or not city.strip():
        return None, None
    raw = city.strip()
    if raw.isascii() and raw.isdigit():
        return raw, CODE_TO_CITY.get(raw)
    normalized = raw[:-1] if raw.endswith("市") and raw[:-1] in CITY_CODES else raw
    code = CITY_CODES.get(normalized)
    if code is None:
        close = difflib.get_close_matches(normalized, list(CITY_CODES), n=5, cutoff=0.4)
        hint = (
            f"相近城市：{'、'.join(close)}"
            if close
            else f"支持如：{'、'.join(list(CITY_CODES)[:10])} 等"
        )
        raise ValueError(f"未知城市: {city}（{hint}，也可直接传 BOSS 城市数字码）")
    return code, normalized


# 将薪资/经验/学历等筛选项中文名映射为 BOSS 协议数字码
def resolve_lookup_codes(
    value: str | None, lookup: Mapping[str, str], label: str
) -> str | None:
    if not value or not value.strip():
        return None
    codes: list[str] = []
    for part in (p.strip() for p in value.split(",") if p.strip()):
        if part.isascii() and part.isdigit():
            code = part
        else:
            found = lookup.get(part)
            if found is None:
                close = difflib.get_close_matches(part, list(lookup), n=5, cutoff=0.4)
                if close:
                    raise ValueError(f"未知{label}: {part}，相近可选值：{'、'.join(close)}")
                options = list(lookup)
                preview = "、".join(options[:8])
                raise ValueError(f"未知{label}: {part}，可选值示例：{preview}")
            code = found
        if code not in codes:
            codes.append(code)
    return ",".join(codes) if codes else None


# 归一化用户传入的 HR 活跃度筛选等级标识
def resolve_active_level(value: str | None) -> str | None:
    if value is None:
        return None
    text = re.sub(r"\s+", "", str(value)).lower()
    if not text:
        return None
    if text in ACTIVE_LEVELS:
        return text
    mapped = ACTIVE_LEVEL_ALIASES.get(text)
    if mapped is None:
        choices = ", ".join(ACTIVE_LEVELS)
        raise ValueError(f"未知活跃度档位: {value}，可选：{choices}（也支持 7d、3日、在线 等别名）")
    return mapped


# 将接口返回的 bossOnline 原始字段归一化为布尔值
def is_boss_online(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true"}
    return False


# 依据列表项在线态与活跃描述判断职位是否通过活跃度筛选
def evaluate_list_active(raw_item: dict[str, Any], level: str) -> tuple[str, str]:
    if is_boss_online(raw_item.get("bossOnline")):
        return ("pass", "在线")
    desc = raw_item.get("activeTimeDesc")
    if isinstance(desc, str) and desc.strip():
        clean = desc.strip()
        rank = ACTIVE_DESC_RANK.get(re.sub(r"\s+", "", clean))
        if rank is None:
            return ("unknown", clean)
        return ("pass" if rank >= ACTIVE_LEVELS[level] else "reject", clean)
    if level == "online":
        return ("reject", "离线")
    return ("unknown", "")


# 清洗并去重用户传入的多福利筛选关键词列表
def normalize_welfare_terms(welfare: list[str] | str | None) -> list[str]:
    if welfare is None:
        return []
    raw_items = [welfare] if isinstance(welfare, str) else list(welfare)
    terms: list[str] = []
    for item in raw_items:
        for part in re.split(r"[,，、;；]+", str(item)):
            clean = part.strip()
            if clean and clean not in terms:
                terms.append(clean)
    return terms


# 校验职位福利与标签是否同时满足全部本地福利筛选词（AND）
def match_welfare_all(
    terms: list[str],
    welfare_list: list[str],
    job_labels: list[str] | None = None,
    description: str = "",
) -> list[str]:
    if not terms:
        return []
    tag_text = " ".join(welfare_list + (job_labels or []))
    desc_text = description if isinstance(description, str) else ""
    matched: list[str] = []
    for term in terms:
        candidates = WELFARE_KEYWORDS.get(term, (term,))
        if any(kw in tag_text for kw in candidates):
            matched.append(f"{term}(标签)")
        elif desc_text and any(kw in desc_text for kw in candidates):
            matched.append(f"{term}(描述)")
        else:
            return []
    return matched


# 根据原始 jobType 字段识别是否为实习岗位
def employment_type_from_raw(raw_job_type: Any) -> str:
    if safe_text(raw_job_type) == str(BOSS_INTERNSHIP_RESPONSE_JOB_TYPE):
        return "实习"
    return ""
