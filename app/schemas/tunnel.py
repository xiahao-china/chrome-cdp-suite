# 通用隧道原语与统一调试接口的 Pydantic 请求/响应模型定义

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


# 确保指定命名空间+会话标签页存在的请求体
class TabEnsureRequest(BaseModel):
    namespace: str = Field(default="default", min_length=1, max_length=64)
    session_key: str = Field(default="default", min_length=1, max_length=256)
    url: str | None = None
    wait_until: Literal["load", "domcontentloaded", "networkidle", "commit"] = "domcontentloaded"
    wait_selector: str | None = None
    timeout_ms: int | None = Field(default=None, ge=1000, le=120000)
    force_refresh: bool = False


# 释放指定命名空间+会话标签页的请求体
class TabReleaseRequest(BaseModel):
    namespace: str = Field(default="default", min_length=1, max_length=64)
    session_key: str = Field(default="default", min_length=1, max_length=256)
    close: bool = False


# 刷新指定命名空间标签页（或清空整个命名空间）的请求体
class TabRefreshRequest(BaseModel):
    namespace: str = Field(default="default", min_length=1, max_length=64)
    session_key: str | None = Field(default=None, max_length=256)
    url: str | None = None
    reset_breaker: bool = False


# 批量清理指定或全部命名空间自建标签页的请求体（退出兜底使用）
class TabCleanupRequest(BaseModel):
    namespaces: list[str] | None = None


# 在指定命名空间+页签执行 JS 表达式/异步函数的请求体
class PageEvalRequest(BaseModel):
    namespace: str = Field(default="default", min_length=1, max_length=64)
    session_key: str = Field(default="default", min_length=1, max_length=256)
    expression: str = Field(min_length=1)
    arg: Any = None
    url: str | None = None
    timeout_ms: int = Field(default=20000, ge=1000, le=180000)
    is_sensitive: bool = False
    skip_pace: bool = False
    isolated_context: bool = True


# 在指定命名空间执行同域 xhr fetch 或临时 page 导航的请求体
class PageFetchRequest(BaseModel):
    namespace: str = Field(default="default", min_length=1, max_length=64)
    session_key: str | None = Field(default=None, max_length=256)
    url: str = Field(min_length=4)
    mode: Literal["xhr", "page"] = "xhr"
    method: str = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    seed_url: str | None = None
    timeout_ms: int = Field(default=20000, ge=1000, le=180000)
    omit_credentials: bool = False
    is_sensitive: bool = False
    skip_pace: bool = False


# 读取指定域名 Cookie 的请求体（默认仅返回存在性与脱敏哈希摘要）
class PageCookiesRequest(BaseModel):
    namespace: str = Field(default="default", min_length=1, max_length=64)
    urls: list[str] | None = None
    names: list[str] | None = None
    include_values: bool = False


# 链式定位单步描述（支持 has_text 文本过滤与 nth/-1 索引）
class LocatorChainStep(BaseModel):
    selector: str = Field(min_length=1)
    has_text: str | None = None
    nth: int | None = None


# 单步页面高层交互指令（供 Gemini 等执行定位/填写/上传/双保险下载）
class InteractAction(BaseModel):
    type: Literal[
        "goto",
        "wait_for_selector",
        "wait_for_function",
        "click",
        "fill",
        "press",
        "upload_files",
        "download_click",
        "evaluate",
        "count",
    ]
    selector: str | None = None
    has_text: str | None = None
    nth: int | None = None
    locator_chain: list[LocatorChainStep] | None = None
    state: Literal["attached", "detached", "visible", "hidden"] | None = None
    url: str | None = None
    wait_until: Literal["load", "domcontentloaded", "networkidle", "commit"] = "domcontentloaded"
    text: str | None = None
    key: str | None = None
    files: list[str] | None = None
    save_as: str | None = None
    expression: str | None = None
    arg: Any = None
    timeout_ms: int | None = Field(default=None, ge=500, le=180000)


# 批量高层交互请求体
class PageInteractRequest(BaseModel):
    namespace: str = Field(default="gemini", min_length=1, max_length=64)
    session_key: str = Field(default="default", min_length=1, max_length=256)
    url: str | None = None
    actions: list[InteractAction] = Field(min_length=1, max_length=50)
    timeout_ms: int = Field(default=30000, ge=1000, le=180000)


# 复位指定命名空间防踢循环熔断器的请求体
class ResetBreakerRequest(BaseModel):
    namespace: str = Field(default="boss", min_length=1, max_length=64)


# 探测指定 origin 连通性的请求体
class ProbeOriginRequest(BaseModel):
    url: str = Field(min_length=4)
    namespace: str = Field(default="debug", min_length=1, max_length=64)
