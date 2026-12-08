# 兼容 Facade：重导出拆分后的 BOSS / Gemini 共享隧道浏览器适配器。

from app.suite.client.adapters.boss import (
    BossTunnelBrowserManager,
    _BossWorkerPage,
    _raise_if_kick_breaker,
)
from app.suite.client.adapters.gemini import (
    GeminiTunnelBrowserManager,
    _GeminiDownload,
    _GeminiDownloadInfo,
    _GeminiKeyboard,
    _GeminiLocator,
    _GeminiPage,
)

__all__ = [
    "BossTunnelBrowserManager",
    "GeminiTunnelBrowserManager",
    "_BossWorkerPage",
    "_GeminiDownload",
    "_GeminiDownloadInfo",
    "_GeminiKeyboard",
    "_GeminiLocator",
    "_GeminiPage",
    "_raise_if_kick_breaker",
]
