# BOSS 直聘只读协议定义：接口地址白名单、城市与多维筛选字典、响应归一化、风控识别与过滤工具。
# 严格只读约束：
# - 仅收录搜索、职位详情、职位卡片与用户信息等只读端点
# - 绝不声明或允许打招呼、投递、交换联系方式等任何写操作端点

from __future__ import annotations

import difflib
import math
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

# BOSS 直聘官方基址与常用网页地址
BASE_URL = "https://www.zhipin.com"
HOME_URL = f"{BASE_URL}/"
WEB_GEEK_JOB_URL = f"{BASE_URL}/web/geek/jobs"

# 允许调用的只读 API 路径白名单（从源头杜绝任何写操作接口）
SEARCH_PATH = "/wapi/zpgeek/search/joblist.json"
DETAIL_PATH = "/wapi/zpgeek/job/detail.json"
JOB_CARD_PATH = "/wapi/zpgeek/job/card.json"
USER_INFO_PATH = "/wapi/zpuser/wap/getUserInfo.json"

SEARCH_URL = f"{BASE_URL}{SEARCH_PATH}"
DETAIL_URL = f"{BASE_URL}{DETAIL_PATH}"
JOB_CARD_URL = f"{BASE_URL}{JOB_CARD_PATH}"
USER_INFO_URL = f"{BASE_URL}{USER_INFO_PATH}"

ALLOWED_READ_PATHS: frozenset[str] = frozenset(
    {
        SEARCH_PATH,
        DETAIL_PATH,
        JOB_CARD_PATH,
        USER_INFO_PATH,
    }
)

# 平台业务响应码常量
CODE_SUCCESS = 0
CODE_RATE_LIMITED = 9
CODE_IP_RESTRICTED = 31
CODE_ACCOUNT_RESTRICTED = 32
CODE_ACCOUNT_RISK = 36
CODE_STOKEN_EXPIRED = 37

# 触发立即落盘风控锁的平台业务码集合
RISK_PLATFORM_CODES: frozenset[int] = frozenset({31, 32, 35, 36, 37, 38})

# 实习岗位响应枚举值（用于严格实习过滤）
BOSS_INTERNSHIP_RESPONSE_JOB_TYPE = 4
_MAX_TEXT_INT_BITS = 14284

# 全国代表不限城市，不参与本地城市过滤
NATIONWIDE_CITY = "全国"

# 城市中文名 -> BOSS 城市码字典
CITY_CODES: dict[str, str] = {
    "北京": "101010100",
    "上海": "101020100",
    "广州": "101280100",
    "深圳": "101280600",
    "杭州": "101210100",
    "成都": "101270100",
    "南京": "101190100",
    "武汉": "101200100",
    "西安": "101110100",
    "苏州": "101190400",
    "长沙": "101250100",
    "郑州": "101180100",
    "重庆": "101040100",
    "天津": "101030100",
    "合肥": "101220100",
    "厦门": "101230200",
    "济南": "101120100",
    "青岛": "101120200",
    "大连": "101070200",
    "宁波": "101210400",
    "福州": "101230100",
    "东莞": "101281600",
    "珠海": "101280700",
    "佛山": "101280800",
    "昆明": "101290100",
    "贵阳": "101260100",
    "太原": "101100100",
    "南昌": "101240100",
    "南宁": "101300100",
    "石家庄": "101090100",
    "哈尔滨": "101050100",
    "长春": "101060100",
    "沈阳": "101070100",
    "海口": "101310100",
    "兰州": "101160100",
    "乌鲁木齐": "101130100",
    "无锡": "101190200",
    "常州": "101191100",
    "温州": "101210700",
    "惠州": "101280300",
    "嘉兴": "101210300",
    "徐州": "101190800",
    "香港": "101320100",
    "全国": "100010000",
}

# 反向映射：城市码 -> 城市中文名
CODE_TO_CITY: dict[str, str] = {v: k for k, v in CITY_CODES.items()}

# 薪资档位字典
SALARY_CODES: dict[str, str] = {
    "3K以下": "402",
    "3-5K": "403",
    "5-10K": "404",
    "10-20K": "405",
    "20-50K": "406",
    "50K以上": "407",
    "10-15K": "405",
}

# 工作经验字典
EXPERIENCE_CODES: dict[str, str] = {
    "经验不限": "101",
    "应届": "102",
    "应届生": "102",
    "在校生": "108",
    "1年以内": "103",
    "1-3年": "104",
    "3-5年": "105",
    "5-10年": "106",
    "10年以上": "107",
}

# 学历要求字典
DEGREE_CODES: dict[str, str] = {
    "初中及以下": "209",
    "中专/中技": "208",
    "高中": "206",
    "大专": "202",
    "本科": "203",
    "硕士": "204",
    "博士": "205",
}

# 公司规模字典
SCALE_CODES: dict[str, str] = {
    "0-20人": "301",
    "20-99人": "302",
    "100-499人": "303",
    "500-999人": "304",
    "1000-9999人": "305",
    "10000人以上": "306",
}

# 融资阶段字典
STAGE_CODES: dict[str, str] = {
    "不限": "0",
    "未融资": "801",
    "天使轮": "802",
    "A轮": "803",
    "B轮": "804",
    "C轮": "805",
    "D轮及以上": "806",
    "已上市": "807",
    "不需要融资": "808",
}

# 职位类型字典
JOB_TYPE_CODES: dict[str, str] = {
    "全职": "1901",
    "实习": "1902",
    "兼职": "1903",
}

# 行业类型字典（对齐 BOSS 平台真实行业码）
INDUSTRY_CODES: dict[str, str] = {
    "不限": "0",
    "电子商务": "100001",
    "游戏": "100002",
    "社交网络与媒体": "100003",
    "广告营销": "100004",
    "大数据": "100005",
    "医疗健康": "100006",
    "生活服务(O2O)": "100007",
    "在线教育": "100012",
    "企业服务": "100015",
    "新零售": "100017",
    "智能硬件": "100018",
    "互联网": "100020",
    "计算机软件": "100021",
    "计算机硬件": "100022",
    "计算机服务": "100023",
    "通信/网络设备": "100024",
    "运营商/增值服务": "100025",
    "电子/半导体/集成电路": "100026",
    "人工智能": "100028",
    "云计算": "100029",
    "物联网": "100030",
    "广告/公关/会展": "100101",
    "广播/影视": "100103",
    "文化艺术/娱乐": "100104",
    "银行": "100201",
    "保险": "100202",
    "互联网金融": "100206",
    "投资/融资": "100207",
    "租赁/拍卖/典当/担保": "100208",
    "财富管理": "100209",
    "其他金融业": "100210",
    "学前教育": "100301",
    "学校/学历教育": "100302",
    "培训/辅导机构": "100303",
    "学术/科研": "100304",
    "职业培训": "100305",
    "医疗服务": "100402",
    "医疗器械": "100403",
    "医美服务": "100404",
    "医药批发零售": "100406",
    "交通/运输": "100501",
    "批发/零售": "100503",
    "即时配送": "100505",
    "快递": "100506",
    "公路物流": "100507",
    "装卸搬运和仓储业": "100510",
    "客运服务": "100511",
    "咨询": "100601",
    "法律": "100602",
    "人力资源服务": "100604",
    "检测/认证": "100606",
    "其他专业服务": "100608",
    "房地产开发经营": "100701",
    "装修装饰": "100704",
    "建筑材料": "100705",
    "房地产中介/租赁": "100706",
    "土木工程": "100709",
    "汽车研发/制造": "100801",
    "汽车零部件": "100802",
    "4S店/后市场": "100803",
    "新能源汽车": "100804",
    "汽车经销商": "100806",
    "汽车后市场": "100807",
    "机械设备/机电/重工": "100901",
    "仪器仪表/工业自动化": "100902",
    "通用设备": "100906",
    "专用设备": "100907",
    "电气机械/器材": "100908",
    "金属制品": "100909",
    "化学原料/化学制品": "100912",
    "仪器仪表": "100913",
    "自动化设备": "100914",
    "新材料": "100916",
    "其他制造业": "100917",
    "食品/饮料/烟酒": "101001",
    "日化": "101002",
    "服装/纺织": "101003",
    "珠宝/首饰": "101006",
    "家具/家居": "101009",
    "家用电器": "101010",
    "进出口贸易": "101012",
    "餐饮": "101101",
    "酒店/民宿": "101102",
    "旅游/景区": "101103",
    "其他生活服务": "101106",
    "休闲/娱乐": "101107",
    "电力/热力/燃气/水利": "101205",
    "新能源": "101206",
    "光伏": "101208",
    "储能": "101209",
    "其他新能源": "101212",
    "政府/公共事业": "101301",
    "其他行业": "101304",
    "智能硬件/消费电子": "101401",
    "半导体/芯片": "101405",
    "电子/硬件开发": "101406",
}

# 常用福利同义词扩展表（用于本地 AND 真实过滤）
WELFARE_KEYWORDS: dict[str, list[str]] = {
    "双休": ["双休", "周末双休", "五天工作制", "5天工作制"],
    "五险一金": ["五险一金"],
    "五险": ["五险一金", "五险"],
    "年终奖": ["年终奖", "年底双薪", "13薪", "14薪", "15薪", "16薪"],
    "带薪年假": ["带薪年假", "年假"],
    "餐补": ["餐补", "包吃", "免费午餐", "工作餐"],
    "住房补贴": ["住房补贴", "住房补助", "房补"],
    "定期体检": ["定期体检", "员工体检"],
    "股票期权": ["股票期权", "期权"],
    "加班补助": ["加班补助", "加班费"],
}

# 活跃度文案 -> 数值等级映射（数值越大越活跃）
ACTIVE_DESC_RANK: dict[str, int] = {
    "在线": 7,
    "刚刚活跃": 7,
    "今日活跃": 6,
    "3日内活跃": 5,
    "本周活跃": 4,
    "2周内活跃": 3,
    "本月活跃": 2,
    "近半年活跃": 1,
    "半年前活跃": 0,
}

# 标准活跃度档位 -> 最低等级阈值
ACTIVE_LEVELS: dict[str, int] = {
    "online": 7,
    "today": 6,
    "3d": 5,
    "week": 4,
    "2w": 3,
    "month": 2,
    "half-year": 1,
}

# 活跃度别名映射（支持 7d / 中文口语写法）
ACTIVE_LEVEL_ALIASES: dict[str, str] = {
    "在线": "online",
    "刚刚活跃": "online",
    "now": "online",
    "1d": "today",
    "1day": "today",
    "今日": "today",
    "今天": "today",
    "今日活跃": "today",
    "3day": "3d",
    "3days": "3d",
    "3日": "3d",
    "3天": "3d",
    "三天": "3d",
    "3日内": "3d",
    "3日内活跃": "3d",
    "1w": "week",
    "7d": "week",
    "7天": "week",
    "本周": "week",
    "一周": "week",
    "本周活跃": "week",
    "2week": "2w",
    "2weeks": "2w",
    "14d": "2w",
    "2周": "2w",
    "两周": "2w",
    "2周内": "2w",
    "2周内活跃": "2w",
    "1m": "month",
    "30d": "month",
    "本月": "month",
    "一个月": "month",
    "本月活跃": "month",
    "halfyear": "half-year",
    "half_year": "half-year",
    "6m": "half-year",
    "半年": "half-year",
    "近半年": "half-year",
    "近半年活跃": "half-year",
}

# 识别职位详情页 URL 中的 encryptJobId
_JOB_DETAIL_URL_RE = re.compile(r"/job_detail/([A-Za-z0-9_~-]+)\.html")


# 精确校验 URL 是否属于 zhipin.com 域名或其子域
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


# 校验接口路径是否属于严格只读白名单
def ensure_read_only_url(url: str) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".").lower()
    if host not in ("www.zhipin.com", "zhipin.com"):
        raise ValueError(f"拒绝访问非 BOSS 直聘主机: {url!r}")
    if parts.path not in ALLOWED_READ_PATHS:
        raise ValueError(f"拒绝访问非只读白名单接口: {parts.path!r}")


# 判断平台响应 code 是否为成功码（拒绝把 False 误判为 0）
def is_platform_success_code(value: Any) -> bool:
    return (type(value) is int and value == CODE_SUCCESS) or value == "0"


# 归一化平台风控码，非风控码返回 None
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


# 提取平台响应中的文本说明（忽略非字符串容器，避免把凭据 repr 写入错误消息）
def response_message(response: Any) -> str:
    if not isinstance(response, dict):
        return ""
    for key in ("message", "msg", "error", "zpData"):
        val = response.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


# 识别官方安全验证页或访问受限页，命中时返回结构化风控信息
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


# 分析 BOSS API 返回字典是否命中风控（code 37/31/32/35/36/38 或安全验证页）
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


# 安全的文本转换，防止超大整数或深嵌套对象触发异常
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


# 从响应字典中安全提取字符串字段（null/容器/非有限数均返回默认值）
def field_text(data: Any, key: str, default: str = "") -> str:
    value = data.get(key) if isinstance(data, dict) else None
    if value is None or isinstance(value, (dict, list, tuple)):
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    return value if isinstance(value, str) else safe_text(value)


# 从响应字典中安全提取字符串列表字段
def field_str_list(data: Any, key: str) -> list[str]:
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


# 从响应字典中安全提取嵌套字典字段
def field_dict(data: Any, key: str) -> dict[str, Any]:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else {}


# 归一化标量字段（过滤容器、布尔与非有限浮点数）
def scalar_or_none(value: Any) -> int | str | None:
    if value is None or isinstance(value, (dict, list, tuple, bool)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (int, str)):
        return value
    return safe_text(value) or None


# 构造职位公开详情页 URL
def job_public_url(encrypt_job_id: str) -> str:
    if not encrypt_job_id:
        return ""
    return f"{BASE_URL}/job_detail/{encrypt_job_id}.html"


# 从职位详情页 URL 中提取 encrypt_job_id、security_id 与 lid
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


# 解析城市参数：支持中文城市名（含自动去“市”字）或 BOSS 纯数字城市码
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


# 将逗号分隔的中文标签或原始数字码解析为 BOSS API 码串
def resolve_lookup_codes(value: str | None, lookup: dict[str, str], label: str) -> str | None:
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


# 规范化活跃度筛选参数（支持 online / today / 3d / 7d / week / 2w / month / half-year 及中文别名）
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


# 归一化列表项中的 bossOnline 字段
def is_boss_online(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true"}
    return False


# 基于列表项字段安全判断活跃度：返回 (pass|reject|unknown, 文案)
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


# 规范化多福利关键词输入（支持列表或逗号/顿号分隔字符串）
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


# 本地 AND 真实过滤福利关键词（匹配 welfareList / jobLabels / 可选描述文本，含同义词扩展）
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
        candidates = WELFARE_KEYWORDS.get(term, [term])
        if any(kw in tag_text for kw in candidates):
            matched.append(f"{term}(标签)")
        elif desc_text and any(kw in desc_text for kw in candidates):
            matched.append(f"{term}(描述)")
        else:
            return []
    return matched


# 归一化岗位用工类型文案
def employment_type_from_raw(raw_job_type: Any) -> str:
    if safe_text(raw_job_type) == str(BOSS_INTERNSHIP_RESPONSE_JOB_TYPE):
        return "实习"
    return ""


# 搜索列表职位条目数据结构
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

    # 从 BOSS 搜索列表原始条目解析并归一化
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


# 从 /wapi/zpgeek/job/detail.json 响应解析完整职位详情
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


# 从 /wapi/zpgeek/job/card.json 响应解析职位详情卡片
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
