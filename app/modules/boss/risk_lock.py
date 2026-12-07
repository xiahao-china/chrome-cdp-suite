# 本地风控锁（fail-closed）：触发 BOSS 直聘 code 37 / 验证码 / 异常风控页时立即落盘阻断。
# 安全设计：
# 1. 仅存储原因、平台错误码、脱敏说明、时间戳与 __zp_stoken__ 的 SHA-256 摘要，绝不存储任何明文凭据
# 2. fail-closed 语义：锁文件损坏、无法读取或主/备用位置任一存在时一律视为锁定，阻断所有后续请求
# 3. 显式恢复：只有用户在日常 Chrome 中手动处理验证后，显式调用解锁接口才清理锁文件

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 主锁文件名与后备目录名（主位置写盘受阻时落盘到后备目录，保证 fail-closed）
LOCK_FILENAME = "risk_lock.json"
FALLBACK_LOCK_DIR = "cache"
STOKEN_COOKIE = "__zp_stoken__"
ABSENT_STOKEN = "absent"
_ZHIPIN_HOST = "zhipin.com"
_LOCK_VERSION = 1
_MAX_TIMESTAMP = 4_102_444_800.0  # 2100-01-01，防止异常超大时间戳导致时间格式化崩溃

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
    # 初始化风控异常并附带结构化锁状态
    def __init__(self, message: str, *, lock: RiskLock, request_sent: bool = False) -> None:
        self.lock = lock
        self.request_sent = request_sent
        super().__init__(message)

    # 转为可安全返回给 REST/MCP 的结构化详情字典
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


# 校验并归一化时间戳，防止 NaN/inf/超大整数导致展示层异常
def _finite_timestamp(raw: Any) -> float:
    try:
        parsed = float(raw or 0)
    except (OverflowError, TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) and 0 <= parsed <= _MAX_TIMESTAMP else 0.0


# 返回主锁文件路径（data/risk_lock.json）
def lock_path(data_dir: Path) -> Path:
    return data_dir / LOCK_FILENAME


# 返回候选锁路径列表：主位置在前，后备位置在后
def lock_paths(data_dir: Path) -> tuple[Path, Path]:
    return (lock_path(data_dir), data_dir / FALLBACK_LOCK_DIR / LOCK_FILENAME)


# 原子写入 JSON 文件（先写同目录临时文件再 replace，避免半截文件）
def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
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


# 探测锁路径文件类型；仅明确不存在时返回 None，异常按未知交由调用方 fail-closed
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


# 构造损坏锁占位对象（fail-closed）
def _corrupt_lock() -> RiskLock:
    return RiskLock(
        reason="CORRUPT_RISK_LOCK",
        platform_code=None,
        locked_at=0.0,
        stoken_sha256=None,
        message="本地风控锁文件损坏或无法读取，按安全策略阻断所有请求",
        corrupt=True,
    )


# 解析单个风控锁文件，任何解析错误均按损坏锁 fail-closed 处理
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
        reason = str(payload.get("reason") or "ENVIRONMENT_RISK")
        message = str(payload.get("message") or "")
        source_path = payload.get("source_path")
        return RiskLock(
            reason=reason,
            platform_code=platform_code,
            locked_at=_finite_timestamp(payload.get("locked_at")),
            stoken_sha256=stoken_hash,
            message=message,
            source_path=str(source_path) if isinstance(source_path, str) and source_path else None,
            corrupt=False,
        )
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return _corrupt_lock()


# 检查主位置与后备位置，返回命中的锁对象与文件路径
def _read_lock_entry(data_dir: Path) -> tuple[RiskLock, Path] | None:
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


# 只读检查当前是否存在本地风控锁（主/备任一存在即视为锁定）
def read_lock(data_dir: Path) -> RiskLock | None:
    entry = _read_lock_entry(data_dir)
    return entry[0] if entry is not None else None


# 原子写入风控锁文件（只存摘要不存明文）；主位置失败时自动回退到后备位置
def write_lock(
    data_dir: Path,
    *,
    reason: str = "ENVIRONMENT_RISK",
    platform_code: int | None = 37,
    message: str = "",
    stoken_sha256: str | None = None,
    source_path: str | None = None,
    now: float | None = None,
) -> RiskLock:
    ts = time.time() if now is None else now
    digest = stoken_sha256 or ABSENT_STOKEN
    lock = RiskLock(
        reason=reason,
        platform_code=platform_code,
        locked_at=ts,
        stoken_sha256=digest,
        message=message,
        source_path=source_path,
        corrupt=False,
    )
    payload = {
        "version": _LOCK_VERSION,
        "reason": lock.reason,
        "platform_code": lock.platform_code,
        "message": lock.message,
        "stoken_sha256": digest,
        "locked_at": lock.locked_at,
        "locked_at_iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(lock.locked_at)),
        "source_path": lock.source_path,
    }
    errors: list[OSError | UnicodeError] = []
    for path in lock_paths(data_dir):
        try:
            _write_json_atomic(path, payload)
        except (OSError, UnicodeError) as exc:
            errors.append(exc)
            continue
        # 清理另一位置的陈旧锁文件，避免主锁删除后旧备锁复活
        for stale in lock_paths(data_dir):
            if stale != path:
                try:
                    stale.unlink(missing_ok=True)
                except OSError:
                    pass
        return lock
    raise errors[-1]


# 显式清理主位置与后备位置的风控锁文件；原无锁时返回 False
def clear_lock(data_dir: Path) -> bool:
    removed = False
    for path in lock_paths(data_dir):
        try:
            path.unlink()
            removed = True
        except FileNotFoundError:
            continue
    return removed


# 在任何 BOSS 请求发出前进行本地 fail-closed 拦截
def raise_if_locked(data_dir: Path) -> None:
    lock = read_lock(data_dir)
    if lock is not None:
        code_hint = f" (code {lock.platform_code})" if lock.platform_code is not None else ""
        msg = (
            f"BOSS 直聘本地风控锁处于激活状态（{lock.reason}{code_hint}），"
            "已阻止本次请求发出。请在日常 Chrome 完成验证后显式调用 clear_risk_lock 解锁。"
        )
        raise RiskLockActiveError(msg, lock=lock, request_sent=False)


# 返回给健康检查与状态诊断的只读风控锁摘要（绝不输出任何明文凭据）
def lock_status(data_dir: Path, *, now: float | None = None) -> dict[str, Any]:
    entry = _read_lock_entry(data_dir)
    if entry is None:
        return {"locked": False}
    lock, path = entry
    current = time.time() if now is None else now
    info: dict[str, Any] = {
        "locked": True,
        "path": str(path),
        "corrupt": lock.corrupt,
        "reason": lock.reason,
        "platform_code": lock.platform_code,
        "message": lock.message,
        "source_path": lock.source_path,
        "explicit_resume_required": True,
        "stoken_recorded": bool(lock.stoken_sha256 and lock.stoken_sha256 != ABSENT_STOKEN),
        "stoken_sha256_prefix": (
            lock.stoken_sha256[:12]
            if lock.stoken_sha256 and lock.stoken_sha256 != ABSENT_STOKEN
            else None
        ),
    }
    if lock.locked_at > 0:
        try:
            info["locked_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(lock.locked_at))
            info["age_seconds"] = max(0, int(current - lock.locked_at))
        except (OverflowError, OSError, ValueError):
            info["locked_at"] = "未知时间"
    return info
