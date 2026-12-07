# 升级与自动化回归测试共享夹具。

from __future__ import annotations


class StubProgressPage:
    def __init__(self, progress_seq: list[dict], *, has_stop_click: bool = True) -> None:
        self.seq = list(progress_seq)
        self.idx = 0
        self.url = "https://gemini.google.com/app/thread-1"
        self.stopped_clicked = False
        self.cleared_clicks = 0
        self.has_stop_click = has_stop_click

    async def evaluate(self, script: str, *args):
        _ = args
        if "stopBtn" in script or "POLL_PROGRESS" in script or "fnv1a" in script:
            item = self.seq[min(self.idx, len(self.seq) - 1)]
            self.idx += 1
            return item
        if "CLEAR_ATTACHMENTS" in script or (
            "uploader-file-preview" in script and "clicked" in script
        ):
            self.cleared_clicks += 1
            return 1
        if "CLICK_FIRST" in script or "disabled" in script:
            if self.has_stop_click:
                self.stopped_clicked = True
                return "button[aria-label*='停止']"
        return []
