# 离线测试公共夹具：提供 FakePatchright / FakeBrowser / FakeContext / FakePage / FakeDownload，
# 离线验证命名空间隔离、防踢熔断、双保险下载、兼容路由与不关 Chrome 边界。

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.tunnel.engine.tunnel_engine import TunnelEngine


# 模拟 Playwright/Patchright 响应对象
class FakeResponse:
    def __init__(self, status: int = 200) -> None:
        self.status = status


# 模拟 Locator 对象（支持 click / fill / press / set_input_files）
class FakeLocator:
    def __init__(self, page: FakePage, selector: str) -> None:
        self._page = page
        self._selector = selector

    @property
    def first(self) -> FakeLocator:
        return self

    async def click(self, timeout: int | None = None) -> None:
        self._page.actions.append(("click", self._selector))
        if self._page.on_click_cb is not None:
            await self._page.on_click_cb(self._selector)

    async def fill(self, text: str, timeout: int | None = None) -> None:
        self._page.actions.append(("fill", self._selector, text))

    async def press(self, key: str, timeout: int | None = None) -> None:
        self._page.actions.append(("press", self._selector, key))

    async def set_input_files(self, files: list[str]) -> None:
        self._page.actions.append(("upload_files", self._selector, list(files)))


# 模拟 Download 对象（支持 save_as / failure / path）
class FakeDownload:
    def __init__(
        self,
        *,
        url: str = "https://gemini.google.com/download/file.txt",
        suggested_filename: str = "file.txt",
        content: bytes = b"hello-tunnel",
        save_error: Exception | None = None,
        artifact_path: str | None = None,
    ) -> None:
        self.url = url
        self.suggested_filename = suggested_filename
        self._content = content
        self._save_error = save_error
        self._artifact_path = artifact_path

    async def failure(self) -> str | None:
        return None

    async def path(self) -> str | None:
        return self._artifact_path

    async def save_as(self, target: str) -> None:
        if self._save_error is not None:
            raise self._save_error
        p = Path(target)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(self._content)


# 模拟 CDP 会话（记录 Browser.setDownloadBehavior 调用序列并支持事件派发）
class FakeCdpSession:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.handlers: dict[str, list[Callable[[dict[str, Any]], None]]] = {}
        self.detached = False
        self.download_path: str | None = None

    def on(self, event: str, handler: Callable[[dict[str, Any]], None]) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def emit(self, event: str, params: dict[str, Any]) -> None:
        for fn in self.handlers.get(event, []):
            fn(params)

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(params or {})
        self.sent.append((method, payload))
        if method == "Browser.setDownloadBehavior":
            self.download_path = payload.get("downloadPath")
        return {}

    async def detach(self) -> None:
        self.detached = True


# 模拟 Page 对象
class FakePage:
    def __init__(self, context: FakeContext, url: str = "about:blank") -> None:
        self.context = context
        self.url = url
        self._closed = False
        self._title = "Fake Page"
        self._html = "<html><body>ok</body></html>"
        self.actions: list[tuple[Any, ...]] = []
        self.eval_handler: Callable[[str, Any], Any] | None = None
        self.goto_handler: Callable[[str], str | None] | None = None
        self.next_download: FakeDownload | None = None
        self.on_click_cb: Callable[[str], Any] | None = None

    def is_closed(self) -> bool:
        return self._closed

    async def close(self) -> None:
        self._closed = True

    async def goto(
        self,
        url: str,
        *,
        wait_until: str = "domcontentloaded",
        timeout: int = 30000,
    ) -> FakeResponse:
        self.actions.append(("goto", url))
        if self.goto_handler is not None:
            override = self.goto_handler(url)
            self.url = override if override is not None else url
        else:
            self.url = url
        return FakeResponse(status=200)

    async def content(self) -> str:
        return self._html

    async def title(self) -> str:
        return self._title

    async def wait_for_selector(self, selector: str, timeout: int = 15000) -> None:
        self.actions.append(("wait_for_selector", selector))

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        self.actions.append(("evaluate", expression[:40], arg))
        if self.eval_handler is not None:
            res = self.eval_handler(expression, arg)
            if asyncio.iscoroutine(res):
                return await res
            return res
        return {"ok": True, "url": self.url}

    @asynccontextmanager
    async def expect_download(self, timeout: int = 30000):
        dl = self.next_download or FakeDownload()

        class _DlInfo:
            @property
            async def value(self) -> FakeDownload:
                return dl

        yield _DlInfo()


# 模拟 BrowserContext
class FakeContext:
    def __init__(self, browser: FakeBrowser) -> None:
        self.browser = browser
        self.pages: list[FakePage] = []
        self.cookies_store: list[dict[str, Any]] = []
        self.page_factory_hook: Callable[[FakePage], None] | None = None
        self.cdp_session: FakeCdpSession | None = None

    async def new_page(self) -> FakePage:
        page = FakePage(self)
        if self.page_factory_hook is not None:
            self.page_factory_hook(page)
        self.pages.append(page)
        return page

    async def cookies(self, urls: list[str] | None = None) -> list[dict[str, Any]]:
        if not urls:
            return list(self.cookies_store)
        matched = []
        for c in self.cookies_store:
            dom = str(c.get("domain") or "").lstrip(".")
            if not dom or any(dom in u for u in urls):
                matched.append(c)
        return matched

    async def new_cdp_session(self, page: FakePage) -> FakeCdpSession:
        self.cdp_session = FakeCdpSession()
        return self.cdp_session


# 模拟 Browser 对象（记录 browser.close() 是否被错误调用）
class FakeBrowser:
    def __init__(self) -> None:
        self._connected = True
        self.close_called = False
        self.contexts: list[FakeContext] = [FakeContext(self)]
        # 默认放一个用户自己的日常标签页，验证底座绝不会触碰或关闭它
        self.user_page = FakePage(self.contexts[0], url="https://example.com/user-tab")
        self.contexts[0].pages.append(self.user_page)
        self.cdp_sessions: list[FakeCdpSession] = []

    def is_connected(self) -> bool:
        return self._connected

    async def close(self) -> None:
        self.close_called = True
        self._connected = False

    async def new_browser_cdp_session(self) -> FakeCdpSession:
        sess = FakeCdpSession()
        self.cdp_sessions.append(sess)
        return sess


# 模拟 Patchright async_playwright() 运行时
class FakePlaywrightRuntime:
    def __init__(self, browser_factory: Callable[[], FakeBrowser] | None = None) -> None:
        self._browser_factory = browser_factory or FakeBrowser
        self.browsers: list[FakeBrowser] = []
        self.connect_calls: list[str] = []
        self.connect_kwargs: list[dict[str, Any]] = []
        self.stop_count = 0

    @property
    def chromium(self) -> FakePlaywrightRuntime:
        return self

    async def start(self) -> FakePlaywrightRuntime:
        return self

    async def stop(self) -> None:
        self.stop_count += 1

    async def connect_over_cdp(
        self,
        endpoint: str,
        timeout: float = 30000.0,
        no_defaults: bool | None = None,
    ) -> FakeBrowser:
        self.connect_calls.append(endpoint)
        self.connect_kwargs.append({"timeout": timeout, "no_defaults": no_defaults})
        browser = self._browser_factory()
        self.browsers.append(browser)
        return browser


# 快速构造零延迟的离线测试 Settings
def make_test_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=str(tmp_path / "data"),
        download_dir=str(tmp_path / "downloads"),
        cdp_mode="endpoint",
        cdp_endpoint="http://127.0.0.1:9222",
        taobao_pace_min=0.0,
        taobao_pace_jitter=0.0,
        taobao_pace_min_sensitive=0.0,
        taobao_pace_jitter_sensitive=0.0,
        taobao_cooldown_min_reqs=0,
        taobao_cooldown_max_reqs=0,
        boss_pace_min=0.0,
        boss_pace_max=0.0,
        boss_cooldown_min_reqs=0,
        boss_cooldown_max_reqs=0,
    )


# 提供已注入 FakePatchright 且完成连接的离线 TunnelEngine 夹具
@pytest.fixture
async def fake_tunnel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    runtime = FakePlaywrightRuntime()
    monkeypatch.setattr(
        "app.tunnel.engine.tunnel_engine._load_async_playwright",
        lambda: lambda: runtime,
    )
    cfg = make_test_settings(tmp_path)
    engine = TunnelEngine(
        cfg=cfg, endpoint_resolver=lambda: "ws://127.0.0.1:9222/devtools/browser/abcdef1234567890"
    )
    await engine.connect()
    yield engine, runtime, runtime.browsers[-1]
    await engine.close()
