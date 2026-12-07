# 环形内存日志缓冲区：保存最近的错误、告警与关键调度事件，供 /api/v1/debug 与 MCP 调试工具查询。
# 同时提供标准 logging.Handler 挂载，自动捕获引擎与服务层的 WARNING/ERROR 日志。

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


# 单条调试日志记录结构
@dataclass(slots=True)
class LogRecordItem:
    timestamp: str
    level: str
    namespace: str | None
    source: str
    message: str

    # 转为可 JSON 序列化的字典
    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "level": self.level,
            "namespace": self.namespace,
            "source": self.source,
            "message": self.message,
        }


# 固定容量的环形内存日志缓冲（超出上限自动淘汰最旧记录）
class RingLogBuffer:
    # 初始化环形队列最大容量
    def __init__(self, capacity: int = 200) -> None:
        self.capacity = max(10, capacity)
        self._items: deque[LogRecordItem] = deque(maxlen=self.capacity)

    # 写入一条结构化事件或错误日志
    def record(
        self,
        message: str,
        *,
        level: str = "ERROR",
        namespace: str | None = None,
        source: str = "tunnel",
    ) -> None:
        ts = datetime.now(UTC).astimezone().isoformat(timespec="seconds")
        self._items.append(
            LogRecordItem(
                timestamp=ts,
                level=level.upper(),
                namespace=namespace,
                source=source,
                message=str(message)[:800],
            )
        )

    # 按时间倒序返回最近 limit 条记录，可选按命名空间或级别过滤
    def recent(
        self,
        *,
        limit: int = 50,
        namespace: str | None = None,
        level: str | None = None,
    ) -> list[dict[str, Any]]:
        level_upper = level.upper() if level else None
        matched: list[dict[str, Any]] = []
        for item in reversed(self._items):
            if namespace is not None and item.namespace != namespace:
                continue
            if level_upper is not None and item.level != level_upper:
                continue
            matched.append(item.to_dict())
            if len(matched) >= limit:
                break
        return matched

    # 返回当前缓冲内总条数
    def __len__(self) -> int:
        return len(self._items)

    # 清空内存日志缓冲
    def clear(self) -> None:
        self._items.clear()


# 标准 logging.Handler 适配器，将 WARNING 及以上日志同步写入 RingLogBuffer
class RingBufferLogHandler(logging.Handler):
    # 绑定目标环形缓冲区并设置最低捕获级别
    def __init__(self, buffer: RingLogBuffer, level: int = logging.WARNING) -> None:
        super().__init__(level=level)
        self._buffer = buffer

    # 将标准 LogRecord 写入内存环形缓冲
    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record) if self.formatter else record.getMessage()
            ns = getattr(record, "namespace", None)
            self._buffer.record(
                msg,
                level=record.levelname,
                namespace=ns,
                source=record.name,
            )
        except Exception:
            pass
