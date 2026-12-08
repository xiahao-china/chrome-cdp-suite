# BOSS 直聘命名空间共享隧道浏览器适配器：
# 封装单常驻 Worker 页（session_key="boss:main"）的脚本执行、DOM 交互、Cookie 读取与防踢熔断透传。

from __future__ import annotations

import logging
import time
from typing import Any

from app.suite.client.tunnel_client import TunnelClient, TunnelClientError
from app.tunnel.engine.namespaces import WorkerKickLoopError

logger = logging.getLogger(__name__)


# 将隧道侧返回的 503 防踢循环熔断错误统一转化为 WorkerKickLoopError，便于上层风控锁识别
def _raise_if_kick_breaker(exc: TunnelClientError) -> None:
    detail = exc.detail
    if isinstance(detail, dict) and detail.get("error_code") == "WORKER_KICK_LOOP":
        raise WorkerKickLoopError(
            str(detail.get("message") or "BOSS Worker 触发防踢熔断"),
            namespace="boss",
            kick_count=int(detail.get("kick_count") or 0),
            last_url=detail.get("last_url"),
        ) from exc
    if exc.status_code == 503 or "kick" in str(detail).lower() or "breaker" in str(detail).lower():
        raise WorkerKickLoopError(str(detail), namespace="boss", kick_count=1) from exc


# BOSS 常驻 Worker 页代理对象：向 BossDriver 暴露与 Playwright Page 相似的 evaluate / interact 接口
class _BossWorkerPage:
    # 绑定所属管理器、当前页面 URL 与脚本超时配置
    def __init__(
        self,
        manager: BossTunnelBrowserManager,
        url: str,
        *,
        eval_timeout_ms: int,
    ) -> None:
        self._manager = manager
        self.url = url
        self._eval_timeout_ms = eval_timeout_ms

    # 在 BOSS 常驻页隔离上下文中执行 JS（skip_pace=True，节流由业务层 RequestThrottle 统一控制）
    async def evaluate(self, script: str, arg: Any = None) -> Any:
        try:
            res = await self._manager.client.eval(
                namespace=self._manager.NAMESPACE,
                session_key=self._manager.SESSION_KEY,
                expression=script,
                arg=arg,
                url=self._manager.boss_home_url,
                timeout_ms=self._eval_timeout_ms,
                skip_pace=True,
                isolated_context=True,
            )
            page_url = res.get("url")
            if page_url:
                self.url = str(page_url)
                self._manager._worker_url = str(page_url)
            self._manager._breaker_tripped = False
            return res.get("result")
        except TunnelClientError as exc:
            _raise_if_kick_breaker(exc)
            raise

    # 在 BOSS 常驻页上执行高层 DOM 交互动作，并可按 capture_url_patterns 顺带截获后台接口响应
    async def interact(
        self,
        actions: list[dict[str, Any]],
        *,
        capture_url_patterns: list[str] | None = None,
        timeout_ms: int | None = None,
        bring_to_front: bool = True,
        skip_pace: bool = True,
    ) -> dict[str, Any]:
        try:
            res = await self._manager.client.interact(
                namespace=self._manager.NAMESPACE,
                session_key=self._manager.SESSION_KEY,
                url=self._manager.boss_home_url,
                actions=actions,
                timeout_ms=timeout_ms or max(self._eval_timeout_ms, 30000),
                capture_url_patterns=capture_url_patterns,
                bring_to_front=bring_to_front,
                skip_pace=skip_pace,
            )
            page_url = res.get("url")
            if page_url:
                self.url = str(page_url)
                self._manager._worker_url = str(page_url)
            self._manager._breaker_tripped = False
            return res
        except TunnelClientError as exc:
            _raise_if_kick_breaker(exc)
            raise


# 面向 BOSS 直聘业务模块的共享隧道浏览器管理器（固定单常驻页 boss:main）
class BossTunnelBrowserManager:
    NAMESPACE = "boss"
    SESSION_KEY = "boss:main"

    # 初始化隧道客户端、BOSS 首页地址与默认请求超时
    def __init__(
        self,
        client: TunnelClient,
        *,
        boss_home_url: str = "https://www.zhipin.com/",
        request_timeout_ms: int = 20000,
    ) -> None:
        self.client = client
        self.boss_home_url = boss_home_url
        self.request_timeout_ms = request_timeout_ms
        self._connected = False
        self._worker_url: str | None = None
        self._worker_requests = 0
        self._breaker_tripped = False
        self._last_request_ts: float | None = None

    # 隧道连接是否已就绪
    @property
    def connected(self) -> bool:
        return self._connected

    # 校验 19000 底座已连上 Chrome CDP
    async def connect(self) -> None:
        health = await self.client.health()
        if not health.get("cdp_connected"):
            raise RuntimeError("共享 CDP 隧道尚未连上 Chrome CDP")
        self._connected = True

    # 关闭管理器：清理 boss 命名空间自建标签页，不关闭共享底座
    async def close(self) -> None:
        try:
            if self._connected:
                await self.client.refresh_tab(namespace=self.NAMESPACE)
        except Exception as exc:
            logger.debug("清理 boss 命名空间页签失败（可忽略）: %s", exc)
        finally:
            self._connected = False
            self._worker_url = None

    # 确保 BOSS 单常驻 Worker 页存在并返回代理对象；触发防踢熔断时同步标记 _breaker_tripped
    async def ensure_worker_page(self) -> _BossWorkerPage:
        if not self._connected:
            await self.connect()
        try:
            info = await self.client.ensure_tab(
                namespace=self.NAMESPACE,
                session_key=self.SESSION_KEY,
                url=self.boss_home_url,
            )
            self._worker_url = str(info.get("url") or self.boss_home_url)
            self._breaker_tripped = False
            return _BossWorkerPage(
                self,
                self._worker_url,
                eval_timeout_ms=self.request_timeout_ms,
            )
        except TunnelClientError as exc:
            self._breaker_tripped = exc.status_code == 503
            _raise_if_kick_breaker(exc)
            raise

    # 读取 zhipin.com 域名下的浏览器 Cookie（用于判断登录态是否有效）
    async def get_zhipin_cookies(self) -> list[dict[str, Any]]:
        if not self._connected:
            return []
        try:
            res = await self.client.cookies(
                namespace=self.NAMESPACE,
                urls=["https://www.zhipin.com"],
                include_values=True,
            )
            raw = res.get("cookies") or []
            return [c for c in raw if isinstance(c, dict)]
        except Exception as exc:
            logger.debug("通过隧道读取 zhipin Cookie 失败: %s", exc)
            return []

    # 累加本地业务请求计数与最近请求时间戳
    def record_worker_request(self) -> None:
        self._worker_requests += 1
        self._last_request_ts = time.time()

    # 判断当前 BOSS Worker 页是否处于可立即执行请求的就绪态
    def is_worker_ready(self) -> bool:
        return self._connected and not self._breaker_tripped and bool(self._worker_url)

    # 返回去除了查询参数（避免泄露敏感 token）的当前 Worker 页 URL
    def worker_url(self) -> str | None:
        return self._worker_url.split("?", 1)[0] if self._worker_url else None

    # 复位隧道侧与本地记录的 boss 防踢循环熔断器
    async def reset_kick_breaker(self) -> dict[str, Any]:
        self._breaker_tripped = False
        return await self.client.reset_breaker(namespace=self.NAMESPACE)

    # 汇总当前 BOSS Worker 的健康与熔断统计（供 /api/v1/boss/health 展示）
    def worker_stats(self) -> dict[str, Any]:
        return {
            "transport": "tunnel",
            "tunnel_url": self.client.base_url,
            "connected": self._connected,
            "worker_ready": self.is_worker_ready(),
            "worker_url": self.worker_url(),
            "worker_requests": self._worker_requests,
            "worker_age_seconds": 0.0,
            "worker_refresh_count": 0,
            "unexpected_kick_count": 0,
            "recent_kick_count": 0,
            "kick_breaker_tripped": self._breaker_tripped,
            "last_kick_reason": None,
            "last_kick_url": None,
        }
