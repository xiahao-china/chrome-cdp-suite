# ScopedCdpDownloadSession 下载单测：
# 1. 默认安全路径：不发送 Browser.setDownloadBehavior，改由监听 Chrome 原生下载目录安全落盘
# 2. 显式接管路径（allow_cdp_override=True）：定向到专属临时目录并原子落盘，退出时恢复 default
# 3. 兜底路径：当 save_as 抛 ENOENT（CDP artifacts 目录错位）时，按严格 UUID 从临时目录安全找回

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

from app.tunnel.engine.actions import _perform_download_click
from app.tunnel.engine.download import (
    ScopedCdpDownloadSession,
    resolve_chrome_download_dir,
    save_download_resiliently,
)
from tests.conftest import FakeBrowser, FakeDownload, FakePage


# 验证默认安全路径：绝不调用 Browser.setDownloadBehavior，通过监听原生下载目录捕获新文件
async def test_scoped_download_default_safe_native_dir(tmp_path: Path) -> None:
    native_dir = tmp_path / "chrome_downloads"
    native_dir.mkdir()
    (native_dir / "old_file.pdf").write_bytes(b"old-content")

    browser = FakeBrowser()
    page = FakePage(browser.contexts[0], url="https://gemini.google.com/app")

    async with ScopedCdpDownloadSession(
        page, poll_interval=0.02, native_download_dir=native_dir
    ) as session:
        assert session.cdp_active is False
        assert browser.cdp_sessions == []
        session.begin_file()

        async def _simulate_chrome_native_download() -> None:
            crdl = native_dir / "summary.pdf.crdownload"
            crdl.write_bytes(b"partial")
            await asyncio.sleep(0.04)
            crdl.rename(native_dir / "summary.pdf")
            (native_dir / "summary.pdf").write_bytes(b"%PDF-1.7-native-ok")

        writer = asyncio.create_task(_simulate_chrome_native_download())
        captured = await session.wait_native_file(timeout=3.0)
        await writer
        assert captured == native_dir / "summary.pdf"
        assert captured.read_bytes() == b"%PDF-1.7-native-ok"

    # 全程未创建 CDP 会话，绝不污染日常 Chrome DownloadManagerDelegate
    assert browser.cdp_sessions == []


# 验证从 Chrome Profile Preferences 自动解析原生下载目录，并在 download_click 中零 CDP 劫持落盘
async def test_download_click_uses_native_chrome_dir_without_cdp_override(tmp_path: Path) -> None:
    user_data = tmp_path / "ChromeUserData"
    native_dir = tmp_path / "MyDownloads"
    native_dir.mkdir()
    (user_data / "Default").mkdir(parents=True)
    (user_data / "Local State").write_text(
        json.dumps({"profile": {"last_used": "Default"}}), encoding="utf-8"
    )
    (user_data / "Default" / "Preferences").write_text(
        json.dumps({"download": {"default_directory": str(native_dir)}}), encoding="utf-8"
    )
    assert resolve_chrome_download_dir(str(user_data)) == native_dir

    browser = FakeBrowser()

    class _EventPage(FakePage):
        def __init__(self, ctx) -> None:
            super().__init__(ctx, url="https://gemini.google.com/app")
            self._listeners: dict[str, list] = {}

        def on(self, event: str, fn) -> None:
            self._listeners.setdefault(event, []).append(fn)

        def remove_listener(self, event: str, fn) -> None:
            if event in self._listeners and fn in self._listeners[event]:
                self._listeners[event].remove(fn)

    page = _EventPage(browser.contexts[0])

    async def _on_click(_selector: str) -> None:
        (native_dir / "report.csv").write_bytes(b"col1,col2\n1,2\n")

    page.on_click_cb = _on_click
    target_path = tmp_path / "out" / "report.csv"
    suggested, size = await _perform_download_click(
        page,
        page.locator("button.download"),
        target_path,
        act_timeout=5000,
        allow_cdp_download_override=False,
        chrome_user_data_dir=str(user_data),
    )
    assert suggested == "report.csv"
    assert size == len(b"col1,col2\n1,2\n")
    assert target_path.read_bytes() == b"col1,col2\n1,2\n"
    # 保留 Chrome 原生下载目录中的原文件，确保浏览器内“打开/在文件夹中显示”有效
    assert (native_dir / "report.csv").is_file()
    assert browser.cdp_sessions == []


# 验证显式接管路径：allow_cdp_override=True 时 CDP 定向落盘并在退出时强制恢复 behavior="default"
async def test_scoped_cdp_download_primary_path(tmp_path: Path) -> None:
    browser = FakeBrowser()
    page = FakePage(browser.contexts[0], url="https://gemini.google.com/app")
    guid = str(uuid4())
    target = tmp_path / "out" / "report.pdf"

    async with ScopedCdpDownloadSession(
        page, poll_interval=0.02, allow_cdp_override=True
    ) as session:
        assert session.cdp_active is True
        cdp = browser.cdp_sessions[-1]
        assert cdp.download_path is not None
        session.begin_file()

        # 模拟 Chrome 写入专属 staging_dir/<guid> 并发出进度完成事件
        staged = Path(cdp.download_path) / guid
        staged.write_bytes(b"%PDF-1.7-test-payload")
        cdp.emit(
            "Browser.downloadWillBegin",
            {
                "guid": guid,
                "url": "https://gemini.google.com/dl",
                "suggestedFilename": "report.pdf",
            },
        )
        cdp.emit(
            "Browser.downloadProgress",
            {"guid": guid, "state": "completed", "totalBytes": 21, "receivedBytes": 21},
        )

        dl = FakeDownload(url="https://gemini.google.com/dl", suggested_filename="report.pdf")
        size = await save_download_resiliently(dl, target, session=session, timeout=5.0)
        assert size == 21
        assert target.read_bytes() == b"%PDF-1.7-test-payload"

    # 退出作用域后必须已恢复 Chrome 默认下载行为并释放 CDP 会话
    assert cdp.sent[-1] == ("Browser.setDownloadBehavior", {"behavior": "default"})
    assert cdp.detached is True


# 验证兜底路径：dl.save_as() 抛 ENOENT 时按严格 UUID 从 playwright-artifacts-* 找回
async def test_scoped_cdp_download_enoent_fallback(tmp_path: Path) -> None:
    # 假页面无 CDP 会话，走兜底路径
    class _BarePage:
        context = None

    guid = str(uuid4())
    sibling_dir = tmp_path / "playwright-artifacts-sibling"
    sibling_dir.mkdir(parents=True)
    real_file = sibling_dir / guid
    real_file.write_bytes(b"recovered-binary-content")

    wrong_path = tmp_path / "playwright-artifacts-missing" / guid
    dl = FakeDownload(
        save_error=FileNotFoundError(f"ENOENT: no such file or directory, copyfile '{wrong_path}'"),
        artifact_path=str(wrong_path),
    )
    target = tmp_path / "saved" / "recovered.bin"

    async with ScopedCdpDownloadSession(_BarePage(), poll_interval=0.02) as session:
        assert session.cdp_active is False
        session.begin_file()
        size = await save_download_resiliently(
            dl, target, session=session, timeout=5.0, poll_interval=0.02
        )
        assert size == len(b"recovered-binary-content")
        assert target.read_bytes() == b"recovered-binary-content"
        # 消费过的临时产物应被清理
        assert not real_file.exists()
