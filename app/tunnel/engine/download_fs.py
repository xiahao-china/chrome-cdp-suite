# 下载文件系统与临时产物找回工具：UUID 校验、稳态轮询、原子复制与 sibling artifacts 恢复。

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from app.tunnel.engine.cdp import default_chrome_user_data_dir

# 严格匹配标准 UUID（v1-v5 通用 36 字符格式），杜绝路径穿越或误匹配普通文件
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# 从 ENOENT 报错文本中提取 playwright-artifacts-* 源路径与 GUID（兼容 Windows/POSIX）
_ARTIFACT_PATH_RE = re.compile(
    r"['\"]?([^'\"\r\n]*playwright-artifacts-[^/\\'\"\r\n]+[/\\]"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}))['\"]?"
)

# 浏览器未完成下载的常见临时后缀与系统忽略文件
_INCOMPLETE_SUFFIXES = (".crdownload", ".part", ".tmp")
_IGNORED_NATIVE_FILENAMES = frozenset({"desktop.ini", ".ds_store", "thumbs.db"})


# 判断字符串是否为合法 UUID
def is_valid_uuid(value: str | None) -> bool:
    return bool(value) and bool(_UUID_RE.match(value.strip()))


# 判断异常是否为文件系统缺失类错误（ENOENT / FileNotFoundError）
def is_enoent_error(exc: BaseException) -> bool:
    if isinstance(exc, FileNotFoundError):
        return True
    msg = str(exc).lower()
    return "enoent" in msg or "no such file or directory" in msg


# 从报错文本或 dl.path() 提取下载 GUID 与预期的 artifacts 文件路径
def extract_artifact_guid_and_path(
    error_text: str = "",
    dl_path: str | None = None,
) -> tuple[str | None, Path | None]:
    if dl_path:
        raw_p = dl_path.strip()
        tail = raw_p.replace("\\", "/").rsplit("/", 1)[-1]
        if is_valid_uuid(tail):
            return tail, Path(raw_p)

    match = _ARTIFACT_PATH_RE.search(error_text or "")
    if match:
        full_path, guid = match.group(1), match.group(2)
        return guid, Path(full_path)

    return None, None


# 校验候选 playwright-artifacts-* 目录安全性（非符号链接，POSIX 下必须属于当前用户）
def _is_safe_artifact_dir(dir_path: Path) -> bool:
    if not dir_path.name.startswith("playwright-artifacts-"):
        return False
    try:
        if dir_path.is_symlink() or not dir_path.is_dir():
            return False
        if hasattr(os, "getuid"):
            st = dir_path.stat()
            if st.st_uid != os.getuid():
                return False
    except OSError:
        return False
    return True


# 检查目标文件旁是否存在尚未重命名的 .crdownload / .part / .tmp 过渡文件
def _has_incomplete_sibling(candidate: Path) -> bool:
    for suffix in _INCOMPLETE_SUFFIXES:
        if candidate.with_name(f"{candidate.name}{suffix}").exists():
            return True
    return False


# 轮询等待文件落盘完成且字节大小稳定
async def wait_for_stable_file(
    candidate: Path,
    *,
    timeout: float,
    min_size: int = 1,
    poll_interval: float = 0.15,
    expected_size: int | None = None,
) -> int | None:
    deadline = time.monotonic() + max(0.05, timeout)
    last_size: int | None = None

    while True:
        try:
            if (
                not candidate.is_symlink()
                and candidate.is_file()
                and not _has_incomplete_sibling(candidate)
            ):
                size = candidate.stat().st_size
                meets_min = size >= min_size
                meets_expected = not expected_size or expected_size <= 0 or size >= expected_size
                if meets_min and meets_expected:
                    if last_size is not None and size == last_size:
                        return size
                    last_size = size
                else:
                    last_size = None
            else:
                last_size = None
        except OSError:
            last_size = None

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if last_size is not None and last_size >= min_size:
                try:
                    if (
                        not candidate.is_symlink()
                        and candidate.is_file()
                        and not _has_incomplete_sibling(candidate)
                        and candidate.stat().st_size == last_size
                    ):
                        return last_size
                except OSError:
                    pass
            return None
        await asyncio.sleep(min(poll_interval, remaining))


# 原子复制文件到目标路径并校验字节大小一致
def atomic_copy_file(src: Path, dst: Path) -> int:
    src_size = src.stat().st_size
    if src_size <= 0:
        raise OSError(f"下载源文件为空: {src}")

    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_name(f".{dst.name}.{uuid4().hex[:8]}.part")
    try:
        shutil.copy2(src, tmp_dst)
        copied_size = tmp_dst.stat().st_size
        if copied_size != src_size:
            raise OSError(f"复制文件大小校验失败: src={src_size}, dst={copied_size}")
        # Windows 下刚写完临时文件时系统索引/安全扫描可能短暂占用句柄，做短重试防 WinError 5；
        # 若仍被安全软件锁住重命名句柄，则回退直接复制并校验大小确保落盘成功。
        for attempt in range(8):
            try:
                os.replace(tmp_dst, dst)
                break
            except PermissionError:
                if attempt >= 7:
                    shutil.copyfile(src, dst)
                    if dst.stat().st_size != src_size:
                        raise OSError(
                            f"回退复制文件大小校验失败: src={src_size}, dst={dst.stat().st_size}"
                        ) from None
                    with suppress(OSError):
                        tmp_dst.unlink()
                    break
                time.sleep(0.05)
        return copied_size
    except Exception:
        with suppress(OSError):
            tmp_dst.unlink()
        raise


# 在同用户临时目录的 playwright-artifacts-* 中安全查找并等待同 GUID 产物落盘稳定
async def find_sibling_artifact(
    guid: str,
    *,
    search_roots: list[Path],
    started_at: float,
    timeout: float,
    poll_interval: float = 0.15,
    expected_size: int | None = None,
) -> Path | None:
    if not is_valid_uuid(guid):
        return None

    dedup_roots: list[Path] = []
    seen_roots: set[str] = set()
    for root in [*search_roots, Path(tempfile.gettempdir())]:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        key = str(resolved)
        if key not in seen_roots and resolved.is_dir():
            seen_roots.add(key)
            dedup_roots.append(resolved)

    deadline = time.monotonic() + max(0.2, timeout)
    min_mtime = started_at - 5.0

    while True:
        candidates: list[tuple[float, Path]] = []
        in_progress_seen = False

        for root in dedup_roots:
            try:
                entries = list(root.iterdir())
            except OSError:
                continue
            for subdir in entries:
                if not _is_safe_artifact_dir(subdir):
                    continue
                candidate = subdir / guid
                if _has_incomplete_sibling(candidate):
                    in_progress_seen = True
                    continue
                try:
                    if candidate.is_symlink() or not candidate.is_file():
                        continue
                    st = candidate.stat()
                except OSError:
                    continue
                if st.st_mtime >= min_mtime:
                    candidates.append((st.st_mtime, candidate))

        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            best_path = candidates[0][1]
            remaining = max(0.05, deadline - time.monotonic())
            stable_size = await wait_for_stable_file(
                best_path,
                timeout=remaining,
                min_size=1,
                poll_interval=poll_interval,
                expected_size=expected_size,
            )
            if stable_size is not None:
                return best_path

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        sleep_s = poll_interval if in_progress_seen else min(poll_interval, remaining)
        await asyncio.sleep(min(sleep_s, remaining))


# 解析日常 Chrome 原生下载目录（优先读当前 Profile Preferences，回退 ~/Downloads）
def resolve_chrome_download_dir(chrome_user_data_dir: str | None = None) -> Path | None:
    user_data = (
        Path(chrome_user_data_dir).expanduser()
        if chrome_user_data_dir
        else default_chrome_user_data_dir()
    )
    profile_names: list[str] = []
    local_state = user_data / "Local State"
    if local_state.is_file():
        with suppress(Exception):
            data = json.loads(local_state.read_text(encoding="utf-8"))
            last_used = str((data.get("profile") or {}).get("last_used") or "").strip()
            if last_used:
                profile_names.append(last_used)
    if "Default" not in profile_names:
        profile_names.append("Default")

    for profile_name in profile_names:
        prefs_path = user_data / profile_name / "Preferences"
        if not prefs_path.is_file():
            continue
        with suppress(Exception):
            prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
            raw_dir = str((prefs.get("download") or {}).get("default_directory") or "").strip()
            if raw_dir:
                cand = Path(raw_dir).expanduser()
                if cand.is_dir():
                    return cand

    fallback = Path.home() / "Downloads"
    return fallback if fallback.is_dir() else None


# 对原生下载目录做文件基线快照，记录 name -> (mtime_ns, size)
def snapshot_download_dir(download_dir: Path | None) -> dict[str, tuple[int, int]]:
    if download_dir is None or not download_dir.is_dir():
        return {}
    snap: dict[str, tuple[int, int]] = {}
    with suppress(OSError):
        for p in download_dir.iterdir():
            if p.name.lower() in _IGNORED_NATIVE_FILENAMES:
                continue
            if any(p.name.lower().endswith(s) for s in _INCOMPLETE_SUFFIXES):
                continue
            with suppress(OSError):
                if not p.is_symlink() and p.is_file():
                    st = p.stat()
                    snap[p.name] = (st.st_mtime_ns, st.st_size)
    return snap


# 在不触发 CDP Browser.setDownloadBehavior 接管的前提下，轮询等待 Chrome 原生下载目录新落盘文件
async def wait_for_new_native_download(
    download_dir: Path,
    *,
    pre_existing: dict[str, tuple[int, int]],
    started_at: float,
    timeout: float,
    poll_interval: float = 0.15,
) -> Path | None:
    if not download_dir.is_dir():
        return None
    deadline = time.monotonic() + max(0.2, timeout)
    min_mtime = started_at - 2.0

    while True:
        candidates: list[tuple[int, Path]] = []
        in_progress_seen = False
        try:
            entries = list(download_dir.iterdir())
        except OSError:
            entries = []

        for p in entries:
            lower_name = p.name.lower()
            if lower_name in _IGNORED_NATIVE_FILENAMES:
                continue
            if any(lower_name.endswith(s) for s in _INCOMPLETE_SUFFIXES):
                in_progress_seen = True
                continue
            if _has_incomplete_sibling(p):
                in_progress_seen = True
                continue
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                st = p.stat()
            except OSError:
                continue
            if st.st_size <= 0 or st.st_mtime < min_mtime:
                continue
            prev = pre_existing.get(p.name)
            if prev is None or st.st_mtime_ns > prev[0]:
                candidates.append((st.st_mtime_ns, p))

        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            best_path = candidates[0][1]
            remaining = max(0.05, deadline - time.monotonic())
            stable_size = await wait_for_stable_file(
                best_path,
                timeout=remaining,
                min_size=1,
                poll_interval=poll_interval,
            )
            if stable_size is not None:
                return best_path

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        sleep_s = poll_interval if in_progress_seen else min(poll_interval, remaining)
        await asyncio.sleep(min(sleep_s, remaining))
