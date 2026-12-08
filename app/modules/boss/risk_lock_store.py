# 本地风控锁数据模型、摘要计算与原子文件读写底层模块（fail-closed）。

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOCK_FILENAME = "risk_lock.json"
FALLBACK_LOCK_DIR = "cache"
STOKEN_COOKIE = "__zp_stoken__"
ABSENT_STOKEN = "absent"
_ZHIPIN_HOST = "zhipin.com"
_LOCK_VERSION = 1
_MAX_TIMESTAMP = 4_102_444_800.0

# 风险锁命中时的用户人工处理指引
UNLOCK_OPERATOR_ACTIONS: tuple[str, ...] = (
    "请在日常 Chrome 打开 https://www.zhipin.com/web/geek/jobs 完成安全验证并确认职位页正常",
    "确认恢复后，由用户显式调用 clear_risk_lock（或 POST /api/v1/risk-lock/clear）解除锁",
    "解除本地锁不会解除平台侧风控；若再次触发风控请立即停止请求并等待冷却",
)


# 本地风控锁实体（不可变数据类）
@dataclass(frozen=True)
class RiskLock:
    reason: str
    platform_code: int | None
    locked_at: float
    stoken_sha256: str | None = None
    message: str = ""
    source_path: str | None = None
    corrupt: bool = False


# 本地风控阻断异常：命中既有风控锁或新触发风控时抛出，阻止继续请求
class RiskLockActiveError(RuntimeError):
    # 初始化风控锁激活异常并携带锁详情与请求发送标志
    def __init__(self, message: str, *, lock: RiskLock, request_sent: bool = False) -> None:
        self.lock = lock
        self.request_sent = request_sent
        super().__init__(message)

    # 将风控锁异常转换为结构化 HTTP 诊断详情字典
    def to_detail(self) -> dict[str, Any]:
        return {
            "error_code": "RISK_LOCK_ACTIVE",
            "message": str(self),
            "request_sent": self.request_sent,
            "risk_lock": {
                "locked": True,
                "reason": self.lock.reason,
                "platform_code": self.lock.platform_code,
                "corrupt": self.lock.corrupt,
                "stoken_recorded": bool(
                    self.lock.stoken_sha256 and self.lock.stoken_sha256 != ABSENT_STOKEN
                ),
                "explicit_resume_required": True,
            },
            "operator_actions": list(UNLOCK_OPERATOR_ACTIONS),
        }


# 计算 __zp_stoken__ 的 SHA-256 十六进制摘要（永不保留明文）
def hash_stoken(value: str | None) -> str:
    if not value:
        return ABSENT_STOKEN
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


# 从浏览器 cookie 列表中提取 __zp_stoken__ 的 SHA-256 摘要
def stoken_hash_from_cookies(cookies: Any) -> str:
    for cookie in cookies or []:
        if not isinstance(cookie, dict) or cookie.get("name") != STOKEN_COOKIE:
            continue
        host = str(cookie.get("domain") or "").lstrip(".").lower()
        if host and host != _ZHIPIN_HOST and not host.endswith(f".{_ZHIPIN_HOST}"):
            continue
        return hash_stoken(str(cookie.get("value") or ""))
    return ABSENT_STOKEN


# 将原始时间戳安全解析为有限浮点数（非法值归零）
def _finite_timestamp(raw: Any) -> float:
    try:
        parsed = float(raw or 0)
    except (OverflowError, TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) and 0 <= parsed <= _MAX_TIMESTAMP else 0.0


# 返回主本地风控锁文件路径
def lock_path(data_dir: Path) -> Path:
    return data_dir / LOCK_FILENAME


# 返回主路径与备用目录路径构成的双保险风控锁路径对
def lock_paths(data_dir: Path) -> tuple[Path, Path]:
    return (lock_path(data_dir), data_dir / FALLBACK_LOCK_DIR / LOCK_FILENAME)


# 原子写入 JSON 文件（先写同目录临时文件再 replace，避免半截文件）
def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=".risk_lock_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as fp:
            fp.write(text)
            fp.flush()
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


# 查询风控锁文件的底层 stat mode（用于识别符号链接等异常）
def _lock_path_mode(path: Path) -> int | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        try:
            return path.stat().st_mode
        except FileNotFoundError:
            pass
    return mode


# 构造损坏风控锁的保守锁定对象，防止绕过风控保护
def _corrupt_lock() -> RiskLock:
    return RiskLock(
        reason="CORRUPT_RISK_LOCK",
        platform_code=None,
        locked_at=0.0,
        stoken_sha256=None,
        message="本地风控锁文件损坏或无法读取，按安全策略阻断所有请求",
        corrupt=True,
    )


# 读取并反序列化磁盘上的风控锁 JSON 文件
def _read_lock_file(path: Path) -> RiskLock:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("锁文件内容不是 JSON 对象")
        raw_hash = payload.get("stoken_sha256")
        stoken_hash = str(raw_hash) if isinstance(raw_hash, str) and raw_hash else None
        raw_code = payload.get("platform_code")
        platform_code = (
            int(raw_code) if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
        )
        source_path = payload.get("source_path")
        return RiskLock(
            reason=str(payload.get("reason") or "ENVIRONMENT_RISK"),
            platform_code=platform_code,
            locked_at=_finite_timestamp(payload.get("locked_at")),
            stoken_sha256=stoken_hash,
            message=str(payload.get("message") or ""),
            source_path=str(source_path) if isinstance(source_path, str) and source_path else None,
            corrupt=False,
        )
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return _corrupt_lock()


# 检查主位置与后备位置，返回命中的锁对象与文件路径
def read_lock_entry(data_dir: Path) -> tuple[RiskLock, Path] | None:
    corrupt: tuple[RiskLock, Path] | None = None
    for path in lock_paths(data_dir):
        try:
            mode = _lock_path_mode(path)
        except (OSError, ValueError):
            if corrupt is None:
                corrupt = (_corrupt_lock(), path)
            continue
        if mode is None:
            continue
        if not stat.S_ISREG(mode):
            if corrupt is None:
                corrupt = (_corrupt_lock(), path)
            continue
        lock = _read_lock_file(path)
        if not lock.corrupt:
            return lock, path
        if corrupt is None:
            corrupt = (lock, path)
    return corrupt
