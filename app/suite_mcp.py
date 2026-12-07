# 三合一统一能力中枢 MCP 入口（Streamable HTTP，挂载于 http://127.0.0.1:19100/mcp）：
# 聚合全部四大能力域工具：
# - 调试域（4）：tunnel_debug_overview / tunnel_list_tabs / tunnel_refresh_namespace /
#               tunnel_probe_origin
# - Gemini（4）：gemini_submit_task / gemini_get_task_status / gemini_get_task_result /
#               gemini_manage_session
# - BOSS  （4）：boss_get_status / boss_search_jobs / boss_get_job_detail / boss_clear_risk_lock
# - 淘宝  （9）：taobao_health / taobao_search / taobao_specs / taobao_detail / taobao_shop_search /
#               taobao_orders / taobao_cart_list / taobao_cart_add / taobao_cart_remove

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from mcp.server.mcpserver import MCPServer

from app.core.config import settings
from app.core.security import mcp_transport_security
from app.modules.boss.schemas import JobDetailRequest, JobSearchRequest
from app.modules.gemini.schemas import (
    ChatMode,
    ResultMode,
    SessionAction,
    SessionActionResponse,
    SessionAttachRequest,
    SessionCreateRequest,
    TaskSubmitRequest,
    TaskSubmitResponse,
)

INSTRUCTIONS = (
    "Chrome CDP 三合一全能本地桥接中枢（底层共享 19000 持久 CDP 隧道，零重复弹窗）："
    "1) Gemini：gemini_submit_task 提交重推理/代码设计子任务，gemini_get_task_status 轮询，"
    "gemini_get_task_result 取结果，gemini_manage_session 管会话；"
    "2) BOSS 直聘（只读）：boss_get_status / boss_search_jobs / "
    "boss_get_job_detail / boss_clear_risk_lock；"
    "3) 淘宝（走 19000 /compat/taobao）：taobao_search / taobao_specs / taobao_detail / "
    "taobao_shop_search / taobao_orders / taobao_cart_list / taobao_cart_add / "
    "taobao_cart_remove / taobao_review_pictures；"
    "4) 调试排障：tunnel_debug_overview / tunnel_list_tabs / "
    "tunnel_refresh_namespace / tunnel_probe_origin。"
)

SUITE_TOOL_NAMES = (
    "tunnel_debug_overview",
    "tunnel_list_tabs",
    "tunnel_refresh_namespace",
    "tunnel_probe_origin",
    "gemini_submit_task",
    "gemini_get_task_status",
    "gemini_get_task_result",
    "gemini_manage_session",
    "boss_get_status",
    "boss_search_jobs",
    "boss_get_job_detail",
    "boss_clear_risk_lock",
    "taobao_health",
    "taobao_search",
    "taobao_specs",
    "taobao_detail",
    "taobao_shop_search",
    "taobao_orders",
    "taobao_cart_list",
    "taobao_cart_add",
    "taobao_cart_remove",
    "taobao_review_pictures",
)


@dataclass
class SuiteMcpServices:
    tunnel_client: Any = None
    gemini_task: Any = None
    gemini_session: Any = None
    boss: Any = None
    taobao: Any = None
    taobao_media: Any = None


def _require_svc(svc: Any, name: str) -> Any:
    if svc is None:
        raise RuntimeError(f"{name} 尚未初始化")
    return svc


def build_suite_mcp(services: SuiteMcpServices | None = None) -> MCPServer:
    svc = services if services is not None else SuiteMcpServices()
    server = MCPServer(name="chrome-cdp-suite", instructions=INSTRUCTIONS)

    # ── 1. 统一调试工具（代理 19000 底座）──
    @server.tool()
    async def tunnel_debug_overview(error_limit: int = 30) -> dict[str, Any]:
        """查看共享 19000 隧道 CDP 连接状态、命名空间页签池、冷却倒计时与最近日志。"""
        client = _require_svc(svc.tunnel_client, "tunnel_client")
        return await client.debug_overview(error_limit=error_limit)

    @server.tool()
    async def tunnel_list_tabs(namespace: str | None = None) -> dict[str, Any]:
        """列出共享 CDP 隧道中全部或指定命名空间（gemini/taobao/boss）的自建标签页。"""
        client = _require_svc(svc.tunnel_client, "tunnel_client")
        return await client.list_tabs(namespace=namespace)

    @server.tool()
    async def tunnel_refresh_namespace(
        namespace: str,
        session_key: str | None = None,
        url: str | None = None,
        reset_breaker: bool = False,
    ) -> dict[str, Any]:
        """刷新或清理指定命名空间的自建标签页，可选复位防踢熔断器。"""
        client = _require_svc(svc.tunnel_client, "tunnel_client")
        return await client.refresh_tab(
            namespace=namespace,
            session_key=session_key,
            url=url,
            reset_breaker=reset_breaker,
        )

    @server.tool()
    async def tunnel_probe_origin(url: str, namespace: str = "debug") -> dict[str, Any]:
        """用临时标签页只读探测目标 origin 连通性与标题。"""
        client = _require_svc(svc.tunnel_client, "tunnel_client")
        return await client.probe_origin(url=url, namespace=namespace)

    # ── 2. Gemini Web 能力工具 ──
    @server.tool()
    async def gemini_submit_task(
        prompt: str,
        model_tier: str | None = None,
        thread_id: str | None = None,
        topic: str | None = None,
        mode: ResultMode = "markdown",
        attachments: list[str] | None = None,
        chat_mode: ChatMode | None = None,
        download_dir: str | None = None,
    ) -> dict[str, Any]:
        """提交异步子任务给网页版 Gemini，立即返回 task_id。"""
        task_svc = _require_svc(svc.gemini_task, "gemini_task_service")
        req = TaskSubmitRequest(
            prompt=prompt,
            model_tier=model_tier,
            thread_id=thread_id,
            topic=topic,
            mode=mode,
            attachments=attachments,
            chat_mode=chat_mode,
            download_dir=download_dir,
        )
        try:
            task_id = await task_svc.submit(req)
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc
        return TaskSubmitResponse(task_id=task_id).model_dump()

    @server.tool()
    async def gemini_get_task_status(task_ids: list[str]) -> list[dict[str, Any]]:
        """批量查询 Gemini 异步子任务状态。"""
        task_svc = _require_svc(svc.gemini_task, "gemini_task_service")
        items = await task_svc.get_status(task_ids)
        return [item.model_dump() for item in items]

    @server.tool()
    async def gemini_get_task_result(task_id: str) -> dict[str, Any]:
        """获取已完成 Gemini 子任务正文与生成附件信息。"""
        task_svc = _require_svc(svc.gemini_task, "gemini_task_service")
        try:
            res = await task_svc.get_result(task_id)
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc
        return res.model_dump()

    @server.tool()
    async def gemini_manage_session(
        action: SessionAction,
        thread_id: str | None = None,
        topic: str | None = None,
        model_tier: str | None = None,
        target: str | None = None,
        include_closed: bool = False,
        include_web: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        """管理 Gemini 对话会话：create/list/attach/history/close/cleanup。"""
        sess_svc = _require_svc(svc.gemini_session, "gemini_session_service")
        try:
            if action == "create":
                info = await sess_svc.create(
                    SessionCreateRequest(topic=topic, model_tier=model_tier)
                )
                return SessionActionResponse(
                    action="create",
                    ok=True,
                    thread_id=info.thread_id,
                    url=info.url,
                    topic=info.topic,
                    reused=info.reused,
                ).model_dump()
            if action == "list":
                data = await sess_svc.list_sessions(
                    include_closed=include_closed, include_web=include_web, limit=limit
                )
                return SessionActionResponse(
                    action="list",
                    ok=True,
                    sessions=data["sessions"],
                    web_conversations=data["web_conversations"],
                ).model_dump()
            if action == "attach":
                if not target:
                    raise ValueError("action='attach' 时必须传 target")
                info = await sess_svc.attach(
                    SessionAttachRequest(target=target, topic=topic, model_tier=model_tier)
                )
                return SessionActionResponse(
                    action="attach",
                    ok=True,
                    thread_id=info.thread_id,
                    url=info.url,
                    topic=info.topic,
                    reused=info.reused,
                ).model_dump()
            if action == "history":
                if not thread_id:
                    raise ValueError("action='history' 时必须传 thread_id")
                data = await sess_svc.get_history(thread_id)
                return SessionActionResponse(
                    action="history",
                    ok=True,
                    thread_id=data["thread_id"],
                    url=data.get("url"),
                    topic=data.get("topic"),
                    turns=data["turns"],
                ).model_dump()
            if action == "close":
                if not thread_id:
                    raise ValueError("action='close' 时必须传 thread_id")
                res = await sess_svc.close(thread_id)
                return res.model_dump()
            if action == "cleanup":
                res = await sess_svc.cleanup_idle(settings.idle_session_minutes)
                return res.model_dump()
            raise ValueError(f"不支持的会话动作: {action!r}")
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    # ── 3. BOSS 直聘只读能力工具 ──
    @server.tool()
    async def boss_get_status() -> dict[str, Any]:
        """查看 BOSS 登录态（脱敏 __zp_stoken__ 摘要）、风控锁与隧道 Worker 指标。"""
        boss_svc = _require_svc(svc.boss, "boss_service")
        return (await boss_svc.get_status()).model_dump()

    @server.tool()
    async def boss_search_jobs(
        keyword: str,
        city: str | None = None,
        salary: str | None = None,
        experience: str | None = None,
        degree: str | None = None,
        scale: str | None = None,
        stage: str | None = None,
        industry: str | None = None,
        job_type: str | None = None,
        page: int = 1,
        page_size: int = 15,
        welfare: list[str] | str | None = None,
        max_scan_pages: int | None = None,
        active: str | None = None,
    ) -> dict[str, Any]:
        """在共享 Chrome 内只读搜索 BOSS 直聘职位。"""
        boss_svc = _require_svc(svc.boss, "boss_service")
        req = JobSearchRequest(
            keyword=keyword,
            city=city,
            salary=salary,
            experience=experience,
            degree=degree,
            scale=scale,
            stage=stage,
            industry=industry,
            job_type=job_type,
            page=page,
            page_size=page_size,
            welfare=welfare,
            max_scan_pages=max_scan_pages,
            active=active,
        )
        try:
            return (await boss_svc.search_jobs(req)).model_dump()
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def boss_get_job_detail(
        security_id: str | None = None,
        encrypt_job_id: str | None = None,
        job_url: str | None = None,
        lid: str | None = None,
        card_only: bool = False,
    ) -> dict[str, Any]:
        """在共享 Chrome 内只读读取单个职位完整 JD（优先走列表上下文 card.json）。"""
        boss_svc = _require_svc(svc.boss, "boss_service")
        req = JobDetailRequest(
            security_id=security_id,
            encrypt_job_id=encrypt_job_id,
            job_url=job_url,
            lid=lid,
            card_only=card_only,
        )
        try:
            return (await boss_svc.get_job_detail(req)).model_dump()
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def boss_clear_risk_lock() -> dict[str, Any]:
        """用户在 Chrome 手动处理安全验证后显式清理本地风控锁与熔断器。"""
        boss_svc = _require_svc(svc.boss, "boss_service")
        return (await boss_svc.clear_risk_lock()).model_dump()

    # ── 4. 淘宝商品查询与购物车工具 ──
    @server.tool()
    async def taobao_health() -> dict[str, Any]:
        """查看淘宝兼容层与内置 taobao_cli 就绪状态。"""
        return await _require_svc(svc.taobao, "taobao_cli_service").health()

    @server.tool()
    async def taobao_search(
        keyword: str, limit: int = 20, page: int = 1, sort: str = "default"
    ) -> dict[str, Any]:
        """经共享 19000 隧道在真实 Chrome 内搜索淘宝商品。"""
        try:
            return await _require_svc(svc.taobao, "taobao_cli_service").search(
                keyword=keyword, limit=limit, page=page, sort=sort
            )
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def taobao_specs(item_id: str) -> dict[str, Any]:
        """查看淘宝商品 SKU 规格树与各规格映射。"""
        try:
            return await _require_svc(svc.taobao, "taobao_cli_service").specs(item_id)
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def taobao_detail(
        item_id: str,
        spec_id: str | None = None,
        labels: list[str] | None = None,
        use_default: bool = True,
        reviews: bool = False,
    ) -> dict[str, Any]:
        """按规格或默认项核查淘宝/天猫真实价格、库存、店铺 DSR 与可选评价计数。"""
        try:
            return await _require_svc(svc.taobao, "taobao_cli_service").detail(
                item_id=item_id,
                spec_id=spec_id,
                labels=labels,
                use_default=use_default,
                reviews=reviews,
            )
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def taobao_shop_search(
        shop_ref: str, keyword: str, page: int = 1, pages: int = 1
    ) -> dict[str, Any]:
        """在指定淘宝店铺内搜索商品（自动还原字体价格）。"""
        try:
            return await _require_svc(svc.taobao, "taobao_cli_service").shop_search(
                shop_ref=shop_ref, keyword=keyword, page=page, pages=pages
            )
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def taobao_orders(page: int = 1, pages: int = 1, tab: str = "all") -> dict[str, Any]:
        """查询已买到的宝贝订单记录（Chrome 已登录淘宝态）。"""
        try:
            return await _require_svc(svc.taobao, "taobao_cli_service").orders(
                page=page, pages=pages, tab=tab
            )
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def taobao_cart_list() -> dict[str, Any]:
        """查看当前淘宝购物车内容（只读）。"""
        try:
            return await _require_svc(svc.taobao, "taobao_cli_service").cart_list()
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def taobao_cart_add(
        item_id: str, sku_id: str | None = None, quantity: int = 1
    ) -> dict[str, Any]:
        """将指定商品（及可选 sku_id）加入购物车并自动回读核对。"""
        try:
            return await _require_svc(svc.taobao, "taobao_cli_service").cart_add(
                item_id=item_id, sku_id=sku_id, quantity=quantity
            )
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def taobao_cart_remove(cart_id: str) -> dict[str, Any]:
        """从购物车删除指定 cartId 条目（不可逆写操作）。"""
        try:
            return await _require_svc(svc.taobao, "taobao_cli_service").cart_remove(cart_id)
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    @server.tool()
    async def taobao_review_pictures(
        item_id: str,
        page: int = 1,
        page_size: int = 20,
        max_pages: int = 1,
        download: bool = False,
        compress: bool = True,
        max_edge: int = 1280,
        max_kb: int = 150,
        pack_zip: bool = False,
        max_images: int = 30,
    ) -> dict[str, Any]:
        """抓取淘宝商品带图评价晒图链接，并支持缩略压缩与 ZIP 打包喂给 Gemini。"""
        try:
            media_svc = _require_svc(svc.taobao_media, "taobao_media_service")
            return await media_svc.fetch_review_pictures(
                item_id=item_id,
                page=page,
                page_size=page_size,
                max_pages=max_pages,
                download=download,
                compress=compress,
                max_edge=max_edge,
                max_kb=max_kb,
                pack_zip=pack_zip,
                max_images=max_images,
            )
        except HTTPException as exc:
            raise ValueError(f"HTTP {exc.status_code}: {exc.detail}") from exc

    return server


def build_suite_mcp_app(server: MCPServer):
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=mcp_transport_security(),
        host=settings.suite_host,
    )
