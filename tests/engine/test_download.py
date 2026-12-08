# ScopedCdpDownloadSession 双保险下载单测：
# 1. 主路径：通过 CDP Browser.setDownloadBehavior 定向到专属临时目录并原子落盘，退出时恢复 default
# 2. 兜底路径：当 save_as 抛 ENOENT（CDP artifacts 目录错位）时，按严格 UUID 从临时目录安全找回

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from app.tunnel.engine.download import ScopedCdpDownloadSession, save_download_resiliently
from tests.conftest import FakeBrowser, FakeDownload, FakePage


# 验证主路径：CDP 定向落盘并在退出时强制恢复 behavior="default"
async def test_scoped_cdp_download_primary_path(tmp_path: Path) -> None:
    browser = FakeBrowser()
    page = FakePage(browser.contexts[0], url="https://gemini.google.com/app")
    guid = str(uuid4())
    target = tmp_path / "out" / "report.pdf"

    async with ScopedCdpDownloadSession(page, poll_interval=0.02) as session:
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
