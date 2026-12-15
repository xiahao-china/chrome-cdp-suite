# CDP 作用域下载会话管理：加锁切换 Browser.setDownloadBehavior，退出时强制恢复默认目录。

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.tunnel.engine.download_fs import (
    _INCOMPLETE_SUFFIXES,
    _has_incomplete_sibling,
    is_valid_uuid,
    resolve_chrome_download_dir,
    snapshot_download_dir,
    wait_for_new_native_download,
    wait_for_stable_file,
)

logger = logging.getLogger(__name__)
_CDP_DOWNLOAD_LOCK = asyncio.Lock()


# 记录单次 CDP 下载事件的 GUID、文件名与完成状态
@dataclass
class _CdpDownloadEvent:
    guid: str
    url: str = ""
    suggested_filename: str = ""
    state: str = "inProgress"
    total_bytes: int = 0
    received_bytes: int = 0
    done_event: asyncio.Event = field(default_factory=asyncio.Event)


# 尝试为目标 Page 打开 CDP 会话（优先浏览器级会话，回退页面级会话）
async def open_cdp_session(page: Any) -> Any | None:
    context = getattr(page, "context", None)
    if context is None:
        return None
    browser = getattr(context, "browser", None)
    for fn, args in (
        (getattr(browser, "new_browser_cdp_session", None), ()),
        (getattr(context, "new_cdp_session", None), (page,)),
    ):
        if callable(fn):
            with suppress(Exception):
                return await fn(*args)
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
            if cdp is not None and callable(getattr(cdp, "detach", None)):
                with suppress(Exception):
                    await cdp.detach()


# 作用域隔离的下载会话：
# - 默认 allow_cdp_override=False：绝不发送 Browser.setDownloadBehavior，避免 Chromium
#   DevToolsDownloadManagerDelegate 接管日常 Chrome 导致打开下载项/查看文件夹无响应；
#   改由监听 Chrome 原生下载目录捕获新文件。
# - 仅显式开启 allow_cdp_override=True 时才临时接管 CDP 下载并退出恢复 default。
class ScopedCdpDownloadSession:
    # 初始化作用域化下载会话、轮询间隔与可选原生下载目录监听
    def __init__(
        self,
        page: Any,
        *,
        poll_interval: float = 0.15,
        allow_cdp_override: bool = False,
        native_download_dir: Path | None = None,
        chrome_user_data_dir: str | None = None,
    ) -> None:
        self._page = page
        self._poll_interval = poll_interval
        self._allow_cdp_override = bool(allow_cdp_override)
        self._explicit_native_dir = native_download_dir
        self._chrome_user_data_dir = chrome_user_data_dir
        self._native_download_dir: Path | None = None
        self._cdp: Any = None
        self._cdp_active = False
        self._staging_dir: Path | None = None
        self._events_by_guid: dict[str, _CdpDownloadEvent] = {}
        self._consumed_guids: set[str] = set()
        self._file_started_at: float = 0.0
        self._pre_existing_staging_names: set[str] = set()
        self._pre_existing_native: dict[str, tuple[int, int]] = {}

    # 返回当前 CDP 下载拦截通道是否已激活
    @property
    def cdp_active(self) -> bool:
        return self._cdp_active

    # 返回当前监听的 Chrome 原生下载目录（未开启 CDP 接管时有效）
    @property
    def native_download_dir(self) -> Path | None:
        return self._native_download_dir

    # 返回当前单文件下载开始的 Unix 时间戳
    @property
    def file_started_at(self) -> float:
        return self._file_started_at

    # 进入下载上下文：加锁；默认仅解析原生下载目录，不触发 Browser.setDownloadBehavior
    async def __aenter__(self) -> ScopedCdpDownloadSession:
        await _CDP_DOWNLOAD_LOCK.acquire()
        try:
            if not self._allow_cdp_override:
                self._native_download_dir = (
                    self._explicit_native_dir
                    if self._explicit_native_dir is not None
                    else resolve_chrome_download_dir(self._chrome_user_data_dir)
                )
                return self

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

    # 退出下载上下文：恢复默认下载行为、清理暂存目录并释放锁
    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        try:
            await self._cleanup()
        finally:
            _CDP_DOWNLOAD_LOCK.release()

    # 卸载 CDP 监听、恢复浏览器下载配置并删除临时暂存目录
    async def _cleanup(self) -> None:
        if self._cdp is not None:
            if self._cdp_active:
                await reset_cdp_download_behavior(self._cdp)
            if callable(getattr(self._cdp, "detach", None)):
                with suppress(Exception):
                    await self._cdp.detach()
            self._cdp = None
            self._cdp_active = False
        if self._staging_dir is not None:
            shutil.rmtree(self._staging_dir, ignore_errors=True)
            self._staging_dir = None

    # 处理 Browser.downloadWillBegin 事件并登记下载元数据
    def _on_download_will_begin(self, params: dict[str, Any]) -> None:
        guid = str(params.get("guid") or "").strip()
        if guid:
            self._events_by_guid[guid] = _CdpDownloadEvent(
                guid=guid,
                url=str(params.get("url") or ""),
                suggested_filename=str(params.get("suggestedFilename") or ""),
            )

    # 处理 Browser.downloadProgress 事件并更新完成/取消状态
    def _on_download_progress(self, params: dict[str, Any]) -> None:
        guid = str(params.get("guid") or "").strip()
        if not guid:
            return
        ev = self._events_by_guid.setdefault(guid, _CdpDownloadEvent(guid=guid))
        ev.state = str(params.get("state") or ev.state)
        for key, attr in (("totalBytes", "total_bytes"), ("receivedBytes", "received_bytes")):
            if params.get(key) is not None:
                with suppress(TypeError, ValueError):
                    setattr(ev, attr, int(params[key]))
        if ev.state in ("completed", "canceled"):
            ev.done_event.set()

    # 记录单个文件点击下载前的暂存目录与原生下载目录基线快照
    def begin_file(self) -> None:
        self._file_started_at = time.time()
        self._pre_existing_staging_names = set()
        if self._staging_dir is not None and self._staging_dir.is_dir():
            with suppress(OSError):
                self._pre_existing_staging_names = {p.name for p in self._staging_dir.iterdir()}
        self._pre_existing_native = snapshot_download_dir(self._native_download_dir)

    # 轮询等待 Chrome 原生下载目录出现新落盘的完整文件（不依赖 Browser.setDownloadBehavior）
    async def wait_native_file(self, *, timeout: float) -> Path | None:
        if self._native_download_dir is None:
            return None
        return await wait_for_new_native_download(
            self._native_download_dir,
            pre_existing=self._pre_existing_native,
            started_at=self._file_started_at or time.time(),
            timeout=timeout,
            poll_interval=self._poll_interval,
        )

    # 为 Playwright Download 对象匹配对应的未消费 CDP 下载事件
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

    # 轮询等待 CDP 暂存目录出现完整落盘文件并返回路径与大小
    async def wait_staged_file(
        self, dl: Any, *, timeout: float
    ) -> tuple[Path | None, str | None, int | None]:
        if not self._cdp_active or self._staging_dir is None:
            return None, None, None
        deadline = time.monotonic() + max(0.5, timeout)

        failure_fn = getattr(dl, "failure", None)
        if callable(failure_fn):
            fail_msg = await asyncio.wait_for(
                failure_fn(), timeout=max(0.5, deadline - time.monotonic())
            )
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
                stable = await wait_for_stable_file(
                    candidate,
                    timeout=max(0.2, deadline - time.monotonic()),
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
            stable = await wait_for_stable_file(
                new_files[0],
                timeout=max(0.2, deadline - time.monotonic()),
                min_size=1,
                poll_interval=self._poll_interval,
                expected_size=expected_size,
            )
            if stable is not None:
                return new_files[0], cdp_guid, expected_size

        return None, cdp_guid, expected_size
