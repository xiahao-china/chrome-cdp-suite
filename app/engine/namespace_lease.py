# 命名空间页签租约、回收策略、安全关页与防踢熔断异常定义。

from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlsplit


# BOSS 等启用防踢熔断的命名空间在短时间内连续被踢回 about:blank 或非预期关闭时抛出的异常
class WorkerKickLoopError(RuntimeError):
    # 初始化熔断诊断字段
    def __init__(
        self,
        message: str,
        *,
        namespace: str,
        kick_count: int,
        last_url: str | None = None,
    ) -> None:
        self.namespace = namespace
        self.kick_count = kick_count
        self.last_url = last_url
        super().__init__(message)

    # 转为可安全返回给 REST/MCP 的结构化诊断字典
    def to_detail(self) -> dict[str, Any]:
        return {
            "error_code": "WORKER_KICK_LOOP",
            "namespace": self.namespace,
            "message": str(self),
            "kick_count": self.kick_count,
            "last_url": self.last_url,
            "operator_actions": [
                "检查 Chrome 中是否打开了 DevTools 开发者工具面板或触发了站点反调试拦截",
                "确认日常 Chrome 可正常访问目标站点且未跳转到安全验证页",
                "排查后调用 POST /api/v1/debug/reset-breaker 或 tunnel_refresh_namespace 复位",
            ],
        }


# 单个命名空间的运行策略配置
@dataclass(slots=True)
class NamespacePolicy:
    name: str
    default_url: str = "about:blank"
    max_tabs: int = 4
    max_idle_pool: int = 0
    max_requests: int = 0
    max_age_s: float = 0.0
    allowed_host_suffixes: tuple[str, ...] = ()
    kick_breaker_enabled: bool = False
    max_unexpected_kicks: int = 2
    kick_window_seconds: float = 180.0
    nav_timeout_ms: int = 30000
    reset_url_on_recycle: str | None = None
    separate_window: bool = False


# 单个自建标签页运行元数据
@dataclass(slots=True)
class TabEntry:
    session_key: str
    page: Any
    origin: str
    created_at: float
    last_used_at: float
    requests: int = 0
    owned: bool = True

    # 生成脱敏页签摘要（去除 query 防止敏感参数泄露）
    def summary(self, now: float) -> dict[str, Any]:
        closed = True
        safe_url: str | None = None
        try:
            closed = bool(self.page.is_closed())
            if not closed:
                raw = str(self.page.url or "")
                safe_url = raw.split("?", 1)[0] if raw else None
        except Exception:
            closed = True
        return {
            "session_key": self.session_key,
            "origin": self.origin,
            "url": safe_url,
            "closed": closed,
            "owned": self.owned,
            "requests": self.requests,
            "age_s": round(max(0.0, now - self.created_at), 1),
            "idle_s": round(max(0.0, now - self.last_used_at), 1),
        }


# 安全提取 URL 的 origin（scheme://netloc）
def extract_origin(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return url


# 判断 URL 主机名是否命中允许的域名后缀集合
def matches_host_suffixes(url: str | None, suffixes: tuple[str, ...]) -> bool:
    if not suffixes:
        return True
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return False
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)


# 安全关闭自建标签页（含末页保护：防止关闭 Windows Chrome 最后一个标签页导致浏览器退出）
async def safe_close_page(page: Any, *, ctx: Any | None = None) -> None:
    if page is None:
        return
    with suppress(Exception):
        if page.is_closed():
            return
        context = ctx or getattr(page, "context", None)
        if context is not None:
            open_pages = [p for p in getattr(context, "pages", []) if not p.is_closed()]
            if len(open_pages) <= 1:
                await context.new_page()
        await page.close()


# 判断指定页签是否达到自然换血阈值（请求次数或存活时长）
def needs_natural_refresh(
    policy: NamespacePolicy, entry: TabEntry, now: float
) -> tuple[bool, str]:
    if policy.max_requests > 0 and entry.requests >= policy.max_requests:
        return True, f"requests={entry.requests}/{policy.max_requests}"
    if policy.max_age_s > 0:
        age = max(0.0, now - entry.created_at)
        if age >= policy.max_age_s:
            return True, f"age={int(age)}s/{int(policy.max_age_s)}s"
    return False, ""


# 判断页签是否仍存活且停留在允许域名内（启用域名白名单时）
def classify_entry(policy: NamespacePolicy, entry: TabEntry, now: float) -> str:
    try:
        if entry.page.is_closed():
            return "closed_unexpectedly"
        url = str(entry.page.url or "")
    except Exception:
        return "closed_unexpectedly"

    if policy.kick_breaker_enabled and not matches_host_suffixes(
        url, policy.allowed_host_suffixes
    ):
        return "kicked_blank"

    should_refresh, _ = needs_natural_refresh(policy, entry, now)
    if should_refresh:
        return "natural_refresh"
    return "ready"


# 按 LRU 淘汰最久未用页签，保持总活跃页不超过 max_tabs
async def evict_lru_if_needed(
    tabs: OrderedDict[str, TabEntry], max_tabs: int, ctx: Any
) -> None:
    while len(tabs) >= max_tabs and tabs:
        _, old_entry = tabs.popitem(last=False)
        await safe_close_page(old_entry.page, ctx=ctx)


# 尝试从空闲回收池取出可用页面（供 gemini 多会话池复用）
async def pop_idle_page(
    idle_pool: deque[Any],
    target_url: str,
    nav_timeout_ms: int,
    ctx: Any,
) -> Any | None:
    while idle_pool:
        page = idle_pool.popleft()
        try:
            if page.is_closed():
                continue
            if target_url and str(page.url or "").rstrip("/") != target_url.rstrip("/"):
                await page.goto(
                    target_url,
                    wait_until="domcontentloaded",
                    timeout=nav_timeout_ms,
                )
            return page
        except Exception:
            await safe_close_page(page, ctx=ctx)
    return None


# 将页签回收到空闲池或安全关闭
async def recycle_or_close_entry(
    policy: NamespacePolicy,
    idle_pool: deque[Any],
    entry: TabEntry,
    ctx: Any,
    *,
    close: bool,
) -> None:
    if (
        not close
        and policy.max_idle_pool > 0
        and len(idle_pool) < policy.max_idle_pool
    ):
        try:
            if not entry.page.is_closed():
                reset_url = policy.reset_url_on_recycle or policy.default_url
                if reset_url and str(entry.page.url or "").rstrip("/") != reset_url.rstrip("/"):
                    await entry.page.goto(
                        reset_url,
                        wait_until="domcontentloaded",
                        timeout=policy.nav_timeout_ms,
                    )
                idle_pool.append(entry.page)
                return
        except Exception:
            pass
    await safe_close_page(entry.page, ctx=ctx)
