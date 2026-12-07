# CDP 文件下载双保险落盘模块（适配自 gemini-web-bridge 的 ScopedCdpDownloadSession）。
# 解决 connect_over_cdp 模式下 Playwright/Patchright 临时目录错位导致的 ENOENT：
# 1. 主路径（Scoped CDP 定向）：在下载窗口内加锁，通过 CDP Browser.setDownloadBehavior 将下载
#    定向到本次专属临时目录，落盘稳定后原子复制到合法目标路径，退出时强制恢复 behavior="default"，
#    绝不污染用户日常 Chrome 默认下载目录。
# 2. 兜底路径（同 GUID 安全找回）：若 CDP 定向不可用或 dl.save_as() 遇 ENOENT，
#    从报错/事件/dl.path() 解析严格 UUID，在同用户临时目录的 playwright-artifacts-* 中等待
#    .crdownload 结束且大小稳定后原子复制并清理临时产物。

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)

# 严格匹配标准 UUID（v1-v5 通用 36 字符格式），杜绝路径穿越或误匹配普通文件
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# 从 ENOENT 报错文本中提取 playwright-artifacts-* 源路径与 GUID（兼容 Windows/POSIX）
_ARTIFACT_PATH_RE = re.compile(
    r"['\"]?([^'\"\r\n]*playwright-artifacts-[^/\\'\"\r\n]+[/\\]"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}))['\"]?"
)

# 浏览器未完成下载的常见临时后缀
_INCOMPLETE_SUFFIXES = (".crdownload", ".part", ".tmp")

# 串行化 CDP Browser.setDownloadBehavior 切换的全局锁，避免同 BrowserContext 竞态
_CDP_DOWNLOAD_LOCK = asyncio.Lock()


# 记录单次 CDP 下载事件的生命周期状态
@dataclass
class _CdpDownloadEvent:
    guid: str
    url: str = ""
    suggested_filename: str = ""
    state: str = "inProgress"
    total_bytes: int = 0
    received_bytes: int = 0
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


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


# 尝试为目标 Page 打开 CDP 会话（优先浏览器级会话，回退页面级会话）
async def open_cdp_session(page: Any) -> Any | None:
    context = getattr(page, "context", None)
    if context is None:
        return None

    browser = getattr(context, "browser", None)
    new_browser_cdp = getattr(browser, "new_browser_cdp_session", None)
    if callable(new_browser_cdp):
        try:
            return await new_browser_cdp()
        except Exception:
            pass

    new_page_cdp = getattr(context, "new_cdp_session", None)
    if callable(new_page_cdp):
        try:
            return await new_page_cdp(page)
        except Exception:
            pass

    return None


# 尽力将 Chrome 下载行为恢复为默认（绝不破坏用户日常默认下载目录）
async def reset_cdp_download_behavior(target: Any) -> None:
    if target is None:
        return

    send_fn = getattr(target, "send", None)
    if callable(send_fn):
        with suppress(Exception):
            await send_fn("Browser.setDownloadBehavior", {"behavior": "default"})
        return

    new_browser_cdp = getattr(target, "new_browser_cdp_session", None)
    if callable(new_browser_cdp):
        cdp = None
        try:
            cdp = await new_browser_cdp()
            await cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
        except Exception:
            pass
        finally:
            if cdp is not None:
                detach_fn = getattr(cdp, "detach", None)
                if callable(detach_fn):
                    with suppress(Exception):
                        await detach_fn()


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


# 作用域隔离的 CDP 下载会话：下载前定向到专属临时目录，退出时强制恢复默认下载行为
class ScopedCdpDownloadSession:
    # 绑定目标页面与轮询间隔
    def __init__(self, page: Any, *, poll_interval: float = 0.15) -> None:
        self._page = page
        self._poll_interval = poll_interval
        self._cdp: Any = None
        self._cdp_active = False
        self._staging_dir: Path | None = None
        self._events_by_guid: dict[str, _CdpDownloadEvent] = {}
        self._consumed_guids: set[str] = set()
        self._file_started_at: float = 0.0
        self._pre_existing_staging_names: set[str] = set()

    # 返回当前作用域是否已成功启用 CDP 下载定向
    @property
    def cdp_active(self) -> bool:
        return self._cdp_active

    # 返回当前单文件下载的启动时间戳
    @property
    def file_started_at(self) -> float:
        return self._file_started_at

    # 进入下载作用域：加锁、创建专属临时目录并设置 Browser.setDownloadBehavior
    async def __aenter__(self) -> ScopedCdpDownloadSession:
        await _CDP_DOWNLOAD_LOCK.acquire()
        try:
            self._staging_dir = Path(tempfile.mkdtemp(prefix="cdp-tunnel-dl-"))
            cdp = await open_cdp_session(self._page)
            if cdp is not None:
                self._cdp = cdp
                on_fn = getattr(cdp, "on", None)
                if callable(on_fn):
                    with suppress(Exception):
                        on_fn("Browser.downloadWillBegin", self._on_download_will_begin)
                        on_fn("Browser.downloadProgress", self._on_download_progress)
                try:
                    await cdp.send(
                        "Browser.setDownloadBehavior",
                        {
                            "behavior": "allowAndName",
                            "downloadPath": str(self._staging_dir),
                            "eventsEnabled": True,
                        },
                    )
                    self._cdp_active = True
                except Exception as exc:
                    logger.debug("启用 CDP Browser.setDownloadBehavior 失败，回退常规下载: %s", exc)
                    self._cdp_active = False
            return self
        except Exception:
            await self._cleanup()
            _CDP_DOWNLOAD_LOCK.release()
            raise

    # 退出下载作用域：恢复 Chrome 默认下载行为、释放 CDP 会话、清理临时目录并解锁
    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        try:
            await self._cleanup()
        finally:
            _CDP_DOWNLOAD_LOCK.release()

    # 清理 CDP 状态与专属临时目录
    async def _cleanup(self) -> None:
        if self._cdp is not None:
            if self._cdp_active:
                await reset_cdp_download_behavior(self._cdp)
            detach_fn = getattr(self._cdp, "detach", None)
            if callable(detach_fn):
                with suppress(Exception):
                    await detach_fn()
            self._cdp = None
            self._cdp_active = False

        if self._staging_dir is not None:
            shutil.rmtree(self._staging_dir, ignore_errors=True)
            self._staging_dir = None

    # 记录 CDP Browser.downloadWillBegin 事件中的 GUID 与元数据
    def _on_download_will_begin(self, params: dict[str, Any]) -> None:
        guid = str(params.get("guid") or "").strip()
        if not guid:
            return
        self._events_by_guid[guid] = _CdpDownloadEvent(
            guid=guid,
            url=str(params.get("url") or ""),
            suggested_filename=str(params.get("suggestedFilename") or ""),
        )

    # 跟踪 CDP Browser.downloadProgress 进度与完成/取消状态
    def _on_download_progress(self, params: dict[str, Any]) -> None:
        guid = str(params.get("guid") or "").strip()
        if not guid:
            return
        ev = self._events_by_guid.get(guid)
        if ev is None:
            ev = _CdpDownloadEvent(guid=guid)
            self._events_by_guid[guid] = ev
        ev.state = str(params.get("state") or ev.state)
        if params.get("totalBytes") is not None:
            with suppress(TypeError, ValueError):
                ev.total_bytes = int(params["totalBytes"])
        if params.get("receivedBytes") is not None:
            with suppress(TypeError, ValueError):
                ev.received_bytes = int(params["receivedBytes"])
        if ev.state in ("completed", "canceled"):
            ev.done_event.set()

    # 标记即将触发下载动作，记录起始时间与当前目录快照
    def begin_file(self) -> None:
        self._file_started_at = time.time()
        self._pre_existing_staging_names = set()
        if self._staging_dir is not None and self._staging_dir.is_dir():
            with suppress(OSError):
                self._pre_existing_staging_names = {p.name for p in self._staging_dir.iterdir()}

    # 匹配与当前 Download 对象对应的 CDP 事件
    def match_event(self, dl: Any) -> _CdpDownloadEvent | None:
        unconsumed = [
            ev for guid, ev in self._events_by_guid.items() if guid not in self._consumed_guids
        ]
        if not unconsumed:
            return None

        dl_url = str(getattr(dl, "url", "") or "")
        dl_name = str(getattr(dl, "suggested_filename", "") or "")

        for ev in reversed(unconsumed):
            if dl_url and dl_name and ev.url == dl_url and ev.suggested_filename == dl_name:
                return ev
        for ev in reversed(unconsumed):
            if dl_name and ev.suggested_filename == dl_name:
                return ev
        return unconsumed[-1]

    # 等待并定位当前下载在专属 staging_dir 中落盘稳定的文件
    async def wait_staged_file(
        self,
        dl: Any,
        *,
        timeout: float,
    ) -> tuple[Path | None, str | None, int | None]:
        if not self._cdp_active or self._staging_dir is None:
            return None, None, None

        deadline = time.monotonic() + max(0.5, timeout)

        failure_fn = getattr(dl, "failure", None)
        if callable(failure_fn):
            remaining = max(0.5, deadline - time.monotonic())
            fail_msg = await asyncio.wait_for(failure_fn(), timeout=remaining)
            if fail_msg:
                raise RuntimeError(f"浏览器下载失败: {fail_msg}")

        ev = self.match_event(dl)
        if ev is not None and not ev.done_event.is_set():
            cap = 15.0 if callable(failure_fn) else timeout
            wait_s = min(max(0.2, deadline - time.monotonic()), cap)
            with suppress(TimeoutError):
                await asyncio.wait_for(ev.done_event.wait(), timeout=wait_s)

        if ev is not None:
            self._consumed_guids.add(ev.guid)
            if ev.state == "canceled":
                raise RuntimeError(f"浏览器下载已取消: guid={ev.guid}")

        cdp_guid = ev.guid if ev is not None else None
        expected_size = ev.total_bytes if (ev is not None and ev.total_bytes > 0) else None

        if cdp_guid and is_valid_uuid(cdp_guid):
            candidate = self._staging_dir / cdp_guid
            if candidate.exists() or _has_incomplete_sibling(candidate):
                remaining = max(0.2, deadline - time.monotonic())
                stable = await wait_for_stable_file(
                    candidate,
                    timeout=remaining,
                    min_size=1,
                    poll_interval=self._poll_interval,
                    expected_size=expected_size,
                )
                if stable is not None:
                    return candidate, cdp_guid, expected_size

        try:
            new_files = [
                p
                for p in self._staging_dir.iterdir()
                if p.name not in self._pre_existing_staging_names
                and not p.is_symlink()
                and p.is_file()
                and not any(p.name.endswith(s) for s in _INCOMPLETE_SUFFIXES)
            ]
        except OSError:
            new_files = []

        if len(new_files) == 1:
            remaining = max(0.2, deadline - time.monotonic())
            stable = await wait_for_stable_file(
                new_files[0],
                timeout=remaining,
                min_size=1,
                poll_interval=self._poll_interval,
                expected_size=expected_size,
            )
            if stable is not None:
                return new_files[0], cdp_guid, expected_size

        return None, cdp_guid, expected_size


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
