# CDP 文件下载双保险落盘入口 Facade（组合 download_cdp 与 download_fs 并保留全部兼容导出）。

from __future__ import annotations

import logging
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from app.tunnel.engine.download_cdp import (
    ScopedCdpDownloadSession,
    open_cdp_session,
    reset_cdp_download_behavior,
)
from app.tunnel.engine.download_fs import (
    atomic_copy_file,
    extract_artifact_guid_and_path,
    find_sibling_artifact,
    is_enoent_error,
    is_valid_uuid,
    resolve_chrome_download_dir,
    snapshot_download_dir,
    wait_for_new_native_download,
    wait_for_stable_file,
)

logger = logging.getLogger(__name__)


# 双保险保存 Download 到 target_path：主路径走 CDP 临时目录，遇 ENOENT 自动找回同 GUID 文件
async def save_download_resiliently(
    dl: Any,
    target_path: Path,
    *,
    session: ScopedCdpDownloadSession,
    timeout: float = 60.0,
    poll_interval: float = 0.15,
) -> int:
    staged_path, cdp_guid, expected_size = await session.wait_staged_file(dl, timeout=timeout)
    if staged_path is not None:
        size = atomic_copy_file(staged_path, target_path)
        with suppress(OSError):
            staged_path.unlink()
        return size

    save_exc: Exception | None = None
    try:
        await dl.save_as(str(target_path))
        if target_path.is_file():
            return target_path.stat().st_size
    except Exception as exc:
        if not is_enoent_error(exc):
            raise
        save_exc = exc

    dl_path_str: str | None = None
    path_fn = getattr(dl, "path", None)
    if callable(path_fn):
        with suppress(Exception):
            raw_path = await path_fn()
            if raw_path:
                dl_path_str = str(raw_path)

    parsed_guid, expected_path = extract_artifact_guid_and_path(
        error_text=str(save_exc or ""),
        dl_path=dl_path_str,
    )
    guid = cdp_guid if is_valid_uuid(cdp_guid) else parsed_guid

    search_roots: list[Path] = []
    if expected_path is not None:
        search_roots.append(expected_path.parent.parent)

    if guid:
        recovered = await find_sibling_artifact(
            guid,
            search_roots=search_roots,
            started_at=session.file_started_at or time.time(),
            timeout=min(timeout, 20.0),
            poll_interval=poll_interval,
            expected_size=expected_size,
        )
        if recovered is not None:
            size = atomic_copy_file(recovered, target_path)
            logger.warning(
                "检测到 CDP artifacts 目录错位，已通过同 GUID 兜底恢复下载文件: %s -> %s (%d 字节)",
                recovered,
                target_path,
                size,
            )
            with suppress(OSError):
                recovered.unlink()
            return size

    if save_exc is not None:
        raise save_exc
    raise FileNotFoundError(f"下载文件未成功落盘: {target_path}")


__all__ = [
    "ScopedCdpDownloadSession",
    "atomic_copy_file",
    "extract_artifact_guid_and_path",
    "find_sibling_artifact",
    "is_enoent_error",
    "is_valid_uuid",
    "open_cdp_session",
    "reset_cdp_download_behavior",
    "resolve_chrome_download_dir",
    "save_download_resiliently",
    "snapshot_download_dir",
    "wait_for_new_native_download",
    "wait_for_stable_file",
]
