# 本地风控锁（fail-closed）高层接口：读取、落盘、清除、拦截与诊断摘要。

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from app.suite.modules.boss.risk.risk_lock_store import (
    _LOCK_VERSION,
    ABSENT_STOKEN,
    FALLBACK_LOCK_DIR,
    LOCK_FILENAME,
    STOKEN_COOKIE,
    UNLOCK_OPERATOR_ACTIONS,
    RiskLock,
    RiskLockActiveError,
    hash_stoken,
    lock_path,
    lock_paths,
    read_lock_entry,
    stoken_hash_from_cookies,
    write_json_atomic,
)


# 只读检查当前是否存在本地风控锁（主/备任一存在即视为锁定）
def read_lock(data_dir: Path) -> RiskLock | None:
    entry = read_lock_entry(data_dir)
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
            write_json_atomic(path, payload)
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
    entry = read_lock_entry(data_dir)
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


__all__ = [
    "ABSENT_STOKEN",
    "FALLBACK_LOCK_DIR",
    "LOCK_FILENAME",
    "STOKEN_COOKIE",
    "UNLOCK_OPERATOR_ACTIONS",
    "RiskLock",
    "RiskLockActiveError",
    "clear_lock",
    "hash_stoken",
    "lock_path",
    "lock_paths",
    "lock_status",
    "raise_if_locked",
    "read_lock",
    "stoken_hash_from_cookies",
    "write_lock",
]
