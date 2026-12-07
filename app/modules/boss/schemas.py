# REST 与 MCP 共用的 Pydantic v2 请求/响应模型定义。

from __future__ import annotations

from typing import Any

from pydantic import AliasChoices, BaseModel, Field, model_validator


# 服务健康检查与 BOSS 状态诊断响应
class BossStatusResponse(BaseModel):
    status: str = "ok"
    service: str = "boss-zhipin-bridge"
    read_only: bool = True
    cdp_connected: bool | None = None
    worker_ready: bool = False
    worker_url: str | None = None
    logged_in: bool | None = None
    stoken_present: bool | None = None
    stoken_sha256_prefix: str | None = None
    user_summary: dict[str, Any] | None = None
    risk_lock: dict[str, Any] = Field(default_factory=lambda: {"locked": False})
    throttle_stats: dict[str, Any] | None = None
    worker_stats: dict[str, Any] | None = None


# 职位搜索请求参数（支持多维筛选、本地多福利 AND 过滤与列表级活跃度筛选）
class JobSearchRequest(BaseModel):
    keyword: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="职位搜索关键词，例如 'Python 后端' 或 'AI Agent'",
    )
    city: str | None = Field(
        default=None,
        description="城市中文名（如 '北京'、'上海'、'全国'）或 BOSS 城市数字码（如 '101010100'）",
    )
    salary: str | None = Field(
        default=None,
        description="薪资档位（如 '10-20K'、'20-50K'、'50K以上'）或数字码",
    )
    experience: str | None = Field(
        default=None,
        description="经验要求（如 '应届'、'1-3年'、'3-5年'、'5-10年'）或数字码",
    )
    degree: str | None = Field(
        default=None,
        validation_alias=AliasChoices("degree", "education"),
        description="学历要求（如 '大专'、'本科'、'硕士'、'博士'）或数字码",
    )
    scale: str | None = Field(
        default=None,
        description="公司规模（如 '100-499人'、'1000-9999人'、'10000人以上'）或数字码",
    )
    stage: str | None = Field(
        default=None,
        description="融资阶段（如 'A轮'、'B轮'、'已上市'、'不需要融资'）或数字码",
    )
    industry: str | None = Field(
        default=None,
        description="行业类型（如 '人工智能'、'互联网'、'计算机软件'）或数字码",
    )
    job_type: str | None = Field(
        default=None,
        description="职位类型（'全职' / '实习' / '兼职'）或数字码",
    )
    page: int = Field(default=1, ge=1, le=50, description="起始页码，从 1 开始")
    page_size: int = Field(default=15, ge=1, le=30, description="目标返回条数，默认 15")
    welfare: list[str] | str | None = Field(
        default=None,
        description="多福利关键词本地 AND 真实过滤（如 ['双休', '五险一金'] 或 '双休,五险一金'）",
    )
    max_scan_pages: int | None = Field(
        default=None,
        ge=1,
        le=5,
        description="启用本地福利/活跃度过滤时的最大补抓页数（1-5；默认普通 1 页、本地过滤 3 页）",
    )
    active: str | None = Field(
        default=None,
        description="HR 活跃度筛选（如 'online'、'today'、'3d'、'7d'/'week'、'2w'、'month'）",
    )


# 搜索结果中的单条职位信息
class JobSummaryItem(BaseModel):
    job_id: str
    security_id: str
    lid: str = ""
    job_url: str = ""
    title: str
    company: str
    salary: str
    city: str
    district: str = ""
    experience: str = ""
    education: str = ""
    skills: list[str] = Field(default_factory=list)
    welfare: list[str] = Field(default_factory=list)
    job_labels: list[str] = Field(default_factory=list)
    industry: str = ""
    scale: str = ""
    stage: str = ""
    boss_name: str = ""
    boss_title: str = ""
    boss_online: bool = False
    boss_active: str = "离线"
    boss_active_desc: str = ""
    employment_type: str = ""
    days_per_week: str = ""
    least_month: str = ""
    matched_welfare: list[str] = Field(default_factory=list)


# 职位搜索统一响应
class JobSearchResponse(BaseModel):
    items: list[JobSummaryItem]
    total: int | None = None
    page: int
    page_size: int
    has_more: bool
    pages_scanned: int
    raw_seen_count: int
    filtered_count: int
    active_unknown_count: int = 0
    applied_filters: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)


# 职位详情查询请求（支持 security_id / encrypt_job_id / job_url 任一入口）
class JobDetailRequest(BaseModel):
    security_id: str | None = Field(default=None, description="搜索结果中的 security_id")
    encrypt_job_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("encrypt_job_id", "job_id"),
        description="搜索结果中的 job_id / encryptJobId",
    )
    job_url: str | None = Field(
        default=None,
        description="BOSS 职位详情页链接（如 https://www.zhipin.com/job_detail/<id>.html）",
    )
    lid: str = Field(default="", description="可选列表项 lid（随 security_id 一起传入）")
    card_only: bool = Field(
        default=False,
        description="仅调用列表上下文卡片接口 card.json（不回退 detail.json，大幅降低风控风险）",
    )

    # 校验至少提供一个有效职位标识
    @model_validator(mode="after")
    def _check_at_least_one_identifier(self) -> JobDetailRequest:
        has_any = any(
            isinstance(v, str) and v.strip()
            for v in (self.security_id, self.encrypt_job_id, self.job_url)
        )
        if not has_any:
            raise ValueError("必须至少提供 security_id、encrypt_job_id 或 job_url 之一")
        return self


# 职位完整 JD 详情响应
class JobDetailResponse(BaseModel):
    job_id: str = ""
    security_id: str = ""
    job_url: str = ""
    title: str = ""
    company: str = ""
    salary: str = ""
    city: str = ""
    district: str = ""
    address: str = ""
    experience: str = ""
    education: str = ""
    description: str = ""
    skills: list[str] = Field(default_factory=list)
    welfare: list[str] = Field(default_factory=list)
    company_info: dict[str, str] = Field(default_factory=dict)
    boss_name: str = ""
    boss_title: str = ""
    boss_active: str = "离线"
    employment_type: str = ""
    days_per_week: str = ""
    least_month: str = ""
    pay_type: str = ""
    source_endpoint: str = ""


# 风控锁显式清理响应
class RiskLockClearResponse(BaseModel):
    ok: bool = True
    cleared: bool
    message: str
    risk_lock: dict[str, Any]
