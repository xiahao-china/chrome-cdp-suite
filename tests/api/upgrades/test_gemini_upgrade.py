# Gemini 虚拟滚动检测、停滞超时、任务取消与附件失败清理单测。

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.suite.app import create_suite_app
from app.suite.modules.gemini.api.schemas import TaskSubmitRequest
from app.suite.modules.gemini.driver.driver import GeminiDriver, Progress, TaskCancelledError
from app.suite.modules.gemini.service.task_queue import TaskQueue
from app.suite.modules.gemini.service.task_runner import TaskRunner
from app.suite.modules.gemini.service.task_service import TaskService
from app.suite.modules.gemini.storage.db import init_db
from tests.api.upgrades.conftest import StubProgressPage


# 验证长对话虚拟滚动导致 responseCount 封顶不变时，wait_until_done 依靠签名变化正常完成
async def test_gemini_wait_until_done_handles_virtual_scroll() -> None:
    before = Progress(
        is_generating=False,
        response_count=10,
        code_block_count=0,
        text_len=40,
        tail="已收到第 2 份",
        text_hash="aaaa1111",
        last_user_query_tail="发第2份",
        has_response_after_last_user=True,
    )
    page = StubProgressPage(
        [
            {
                "isGenerating": False,
                "responseCount": 10,
                "codeBlockCount": 0,
                "generatedFileCount": 0,
                "textLen": 45,
                "tail": "已收到第 3 份，请发第 4 份",
                "textHash": "bbbb2222",
                "lastResponseId": "",
                "lastUserQueryTail": "发第3份",
                "hasResponseAfterLastUser": True,
            },
            {
                "isGenerating": False,
                "responseCount": 10,
                "codeBlockCount": 0,
                "generatedFileCount": 0,
                "textLen": 45,
                "tail": "已收到第 3 份，请发第 4 份",
                "textHash": "bbbb2222",
                "lastResponseId": "",
                "lastUserQueryTail": "发第3份",
                "hasResponseAfterLastUser": True,
            },
        ]
    )
    drv = GeminiDriver(page)
    done = await drv.wait_until_done(
        0.01,
        5.0,
        min_response_count=11,
        stable_polls=2,
        before_progress=before,
    )
    assert done.text_hash == "bbbb2222"
    assert done.response_count == 10


# 验证持续无响应停滞超时与主动取消任务事件
async def test_gemini_wait_no_response_timeout_and_cancel_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = Progress(
        is_generating=False,
        response_count=3,
        code_block_count=0,
        text_len=10,
        tail="old",
        text_hash="1111",
    )
    stalled_page = StubProgressPage(
        [
            {
                "isGenerating": False,
                "responseCount": 3,
                "codeBlockCount": 0,
                "generatedFileCount": 0,
                "textLen": 10,
                "tail": "old",
                "textHash": "1111",
                "hasResponseAfterLastUser": True,
            }
        ]
    )
    drv = GeminiDriver(stalled_page)
    with pytest.raises(TimeoutError, match="停滞超时"):
        await drv.wait_until_done(
            0.01,
            5.0,
            min_response_count=4,
            before_progress=before,
            no_response_timeout=0.05,
        )

    gen_page = StubProgressPage(
        [
            {
                "isGenerating": True,
                "responseCount": 4,
                "codeBlockCount": 0,
                "generatedFileCount": 0,
                "textLen": 5,
                "tail": "...",
                "textHash": "2222",
            }
        ]
    )
    drv2 = GeminiDriver(gen_page)
    ev = asyncio.Event()

    async def _trigger_cancel() -> None:
        await asyncio.sleep(0.03)
        ev.set()

    asyncio.create_task(_trigger_cancel())
    with pytest.raises(TaskCancelledError):
        await drv2.wait_until_done(1.0, 10.0, cancel_event=ev)
    assert gen_page.stopped_clicked is True

    monkeypatch.setattr(settings, "api_token", None)
    monkeypatch.setattr(settings, "gemini_db_path", str(tmp_path / "g.db"))
    db = await init_db(str(tmp_path / "g.db"))
    try:
        queue = TaskQueue()
        runner = TaskRunner(db, queue, SimpleNamespace(), settings)
        svc = TaskService(db, queue, runner=runner)
        app = create_suite_app(enable_services=False)
        app.state.gemini_task_service = svc

        tid = await svc.submit(TaskSubmitRequest(prompt="test cancel"))
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19100") as client:
            resp = await client.post(f"/api/v1/gemini/tasks/{tid}/cancel")
            assert resp.status_code == 200
            assert resp.json()["status"] == "cancelled"
    finally:
        await db.close()


# 验证 upload_attachments 动态超时与上传失败时自动调用 clear_attachments 清理残留卡片
async def test_gemini_upload_dynamic_timeout_and_clear_on_error(tmp_path: Path) -> None:
    sample = tmp_path / "big.zip"
    sample.write_bytes(b"x" * (2 * 1024 * 1024))

    class _FakeLoc:
        async def count(self) -> int:
            return 1

        @property
        def first(self):
            return self

        async def set_input_files(self, _files) -> None:
            return None

    class _UploadFailPage:
        def __init__(self) -> None:
            self.cleared = False
            self.reloaded = False

        def locator(self, _sel: str):
            return _FakeLoc()

        async def evaluate(self, script: str, *args):
            _ = args
            if "CHECK_UPLOAD_ERROR" in script or "too large" in script:
                return "文件过大"
            if "uploader-file-preview" in script and "clicked" in script:
                self.cleared = True
                return 1
            return []

        async def reload(self, **_k) -> None:
            self.reloaded = True

    page = _UploadFailPage()
    drv = GeminiDriver(page)
    with pytest.raises(Exception, match="文件过大"):
        await drv.upload_attachments([sample])
    assert page.cleared is True


# 验证停止/发送/上传选择器不再使用全局模糊 aria-label*=，避免误命中侧边栏历史会话“更多选项”按钮
def test_gemini_input_selectors_scoped_against_sidebar_pollution() -> None:
    from app.suite.modules.gemini.driver import _js
    from app.suite.modules.gemini.driver.selectors import SELECTORS

    for key in ("stop_button", "send_button", "upload_menu_button"):
        for sel in SELECTORS[key]:
            if 'aria-label*=' in sel:
                assert (
                    ".input-area-container" in sel or "input-area-v2" in sel
                ), f"{key} 包含未限定作用域的全局模糊选择器: {sel}"

    assert "bard-sidenav" in _js.POLL_PROGRESS_JS
    assert "更多选项" in _js.POLL_PROGRESS_JS
    assert "more options" in _js.POLL_PROGRESS_JS
    assert "正在深入思考" in _js.POLL_PROGRESS_JS
    assert "message-actions" in _js.POLL_PROGRESS_JS
    assert "thinkingPending" in _js.POLL_PROGRESS_JS
