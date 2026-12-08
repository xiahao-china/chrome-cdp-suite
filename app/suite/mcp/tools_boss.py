# BOSS 直聘只读能力域 MCP 工具注册。

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer

from app.suite.mcp.server import SuiteMcpServices, call_http_tool, require_svc
from app.suite.modules.boss.api.schemas import JobDetailRequest, JobSearchRequest


# 向 MCPServer 注册 BOSS 直聘只读状态、搜索、详情与清锁 4 个工具
def register_boss_tools(server: MCPServer, svc: SuiteMcpServices) -> None:
    @server.tool()
    async def boss_get_status() -> dict[str, Any]:
        """查看 BOSS 登录态（脱敏 __zp_stoken__ 摘要）、风控锁与隧道 Worker 指标。"""
        boss_svc = require_svc(svc.boss, "boss_service")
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
        boss_svc = require_svc(svc.boss, "boss_service")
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
        return (await call_http_tool(boss_svc.search_jobs(req))).model_dump()

    @server.tool()
    async def boss_get_job_detail(
        security_id: str | None = None,
        encrypt_job_id: str | None = None,
        job_url: str | None = None,
        lid: str | None = None,
        card_only: bool = False,
    ) -> dict[str, Any]:
        """在共享 Chrome 内只读读取单个职位完整 JD（优先走列表卡片点击）。"""
        boss_svc = require_svc(svc.boss, "boss_service")
        req = JobDetailRequest(
            security_id=security_id,
            encrypt_job_id=encrypt_job_id,
            job_url=job_url,
            lid=lid,
            card_only=card_only,
        )
        return (await call_http_tool(boss_svc.get_job_detail(req))).model_dump()

    @server.tool()
    async def boss_clear_risk_lock() -> dict[str, Any]:
        """用户在 Chrome 手动处理安全验证后显式清理本地风控锁与熔断器。"""
        boss_svc = require_svc(svc.boss, "boss_service")
        return (await boss_svc.clear_risk_lock()).model_dump()
