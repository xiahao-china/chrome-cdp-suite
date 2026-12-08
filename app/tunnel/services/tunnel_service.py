# 通用隧道原语与统一调试服务层：
# 负责将底层 TunnelEngine 的操作封装为面向 REST 与 MCP 的统一服务接口，
# 统一处理 WorkerKickLoopError / 参数校验 / 下载根目录安全约束，并将关键异常记入环形日志缓冲。

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.tunnel.engine.namespaces import WorkerKickLoopError
from app.tunnel.engine.tunnel_engine import TunnelEngine
from app.tunnel.schemas.tunnel import (
    PageCookiesRequest,
    PageEvalRequest,
    PageFetchRequest,
    PageInteractRequest,
    TabCleanupRequest,
    TabEnsureRequest,
    TabRefreshRequest,
    TabReleaseRequest,
)


# 通用隧道与调试业务服务
class TunnelService:
    # 注入持久化 CDP 隧道引擎与合法下载落盘根目录
    def __init__(self, engine: TunnelEngine, *, download_root: Path) -> None:
        self.engine = engine
        self.download_root = download_root

    # 统一将底层异常转换为结构化 HTTPException 并记入环形日志缓冲
    def _handle_error(self, exc: Exception, *, namespace: str | None = None) -> None:
        if isinstance(exc, WorkerKickLoopError):
            self.engine.log_buffer.record(
                str(exc),
                level="ERROR",
                namespace=exc.namespace,
                source="breaker",
            )
            raise HTTPException(status_code=503, detail=exc.to_detail()) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if isinstance(exc, FileNotFoundError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        self.engine.log_buffer.record(
            f"操作失败: {exc}",
            level="ERROR",
            namespace=namespace,
            source="service",
        )
        raise HTTPException(status_code=502, detail=f"CDP 隧道执行失败: {exc}") from exc

    # 返回快速健康探活摘要
    def get_health(self) -> dict[str, Any]:
        return self.engine.health_summary()

    # 返回完整统一调试诊断快照
    def get_debug_overview(self, *, error_limit: int = 30) -> dict[str, Any]:
        return self.engine.debug_overview(error_limit=error_limit)

    # 列出所有或指定命名空间的自建标签页
    def list_tabs(self, *, namespace: str | None = None) -> dict[str, Any]:
        tabs = self.engine.list_tabs(namespace=namespace)
        return {
            "ok": True,
            "namespace": namespace,
            "count": len(tabs),
            "tabs": tabs,
        }

    # 确保标签页存在
    async def ensure_tab(self, req: TabEnsureRequest) -> dict[str, Any]:
        try:
            return await self.engine.ensure_tab(
                namespace=req.namespace,
                session_key=req.session_key,
                url=req.url,
                wait_until=req.wait_until,
                wait_selector=req.wait_selector,
                timeout_ms=req.timeout_ms,
                force_refresh=req.force_refresh,
            )
        except Exception as exc:
            self._handle_error(exc, namespace=req.namespace)
            raise

    # 释放标签页
    async def release_tab(self, req: TabReleaseRequest) -> dict[str, Any]:
        try:
            return await self.engine.release_tab(
                namespace=req.namespace,
                session_key=req.session_key,
                close=req.close,
            )
        except Exception as exc:
            self._handle_error(exc, namespace=req.namespace)
            raise

    # 刷新标签页或清空命名空间
    async def refresh_tab(self, req: TabRefreshRequest) -> dict[str, Any]:
        try:
            return await self.engine.refresh_tab(
                namespace=req.namespace,
                session_key=req.session_key,
                url=req.url,
                reset_breaker=req.reset_breaker,
            )
        except Exception as exc:
            self._handle_error(exc, namespace=req.namespace)
            raise

    # 批量清理指定或全部命名空间的自建标签页
    async def cleanup_tabs(self, req: TabCleanupRequest) -> dict[str, Any]:
        try:
            closed = await self.engine.close_owned_tabs(req.namespaces)
            return {
                "ok": True,
                "closed": closed,
                "closed_tabs": sum(closed.values()),
            }
        except Exception as exc:
            self._handle_error(exc)
            raise

    # 在指定命名空间+页签执行 JS 表达式
    async def eval_on_page(self, req: PageEvalRequest) -> dict[str, Any]:
        try:
            return await self.engine.eval_on_page(
                namespace=req.namespace,
                expression=req.expression,
                arg=req.arg,
                session_key=req.session_key,
                url=req.url,
                timeout_ms=req.timeout_ms,
                is_sensitive=req.is_sensitive,
                skip_pace=req.skip_pace,
                isolated_context=req.isolated_context,
            )
        except Exception as exc:
            self._handle_error(exc, namespace=req.namespace)
            raise

    # 在指定命名空间执行同域 xhr fetch 或临时 page 导航
    async def fetch_on_page(self, req: PageFetchRequest) -> dict[str, Any]:
        if not req.url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="url 必须以 http:// 或 https:// 开头")
        try:
            return await self.engine.fetch_on_page(
                namespace=req.namespace,
                url=req.url,
                mode=req.mode,
                method=req.method,
                headers=req.headers,
                body=req.body,
                session_key=req.session_key,
                seed_url=req.seed_url,
                timeout_ms=req.timeout_ms,
                omit_credentials=req.omit_credentials,
                is_sensitive=req.is_sensitive,
                skip_pace=req.skip_pace,
            )
        except Exception as exc:
            self._handle_error(exc, namespace=req.namespace)
            raise

    # 读取指定域名 Cookie（默认脱敏）
    async def get_cookies(self, req: PageCookiesRequest) -> dict[str, Any]:
        try:
            return await self.engine.get_cookies(
                namespace=req.namespace,
                urls=req.urls,
                names=req.names,
                include_values=req.include_values,
            )
        except Exception as exc:
            self._handle_error(exc, namespace=req.namespace)
            raise

    # 执行高层页面交互（含上传附件、双保险下载与被动网络响应捕获）
    async def interact_on_page(self, req: PageInteractRequest) -> dict[str, Any]:
        try:
            actions = [a.model_dump(exclude_none=True) for a in req.actions]
            return await self.engine.interact_on_page(
                namespace=req.namespace,
                session_key=req.session_key,
                url=req.url,
                actions=actions,
                allowed_download_root=self.download_root,
                timeout_ms=req.timeout_ms,
                capture_url_patterns=req.capture_url_patterns,
                bring_to_front=req.bring_to_front,
                is_sensitive=req.is_sensitive,
                skip_pace=req.skip_pace,
                request_weight=req.request_weight,
            )
        except Exception as exc:
            self._handle_error(exc, namespace=req.namespace)
            raise

    # 复位指定命名空间防踢循环熔断器
    async def reset_breaker(self, namespace: str) -> dict[str, Any]:
        try:
            return await self.engine.reset_namespace_breaker(namespace)
        except Exception as exc:
            self._handle_error(exc, namespace=namespace)
            raise

    # 探测指定 origin 的连通性与页面标题
    async def probe_origin(self, *, url: str, namespace: str = "debug") -> dict[str, Any]:
        if not url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="url 必须以 http:// 或 https:// 开头")
        try:
            return await self.engine.probe_origin(url=url, namespace=namespace)
        except Exception as exc:
            self._handle_error(exc, namespace=namespace)
            raise
