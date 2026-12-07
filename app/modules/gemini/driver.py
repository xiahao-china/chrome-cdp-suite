# Gemini 网页端无截图 DOM 驱动：封装状态探测、会话切换、模型切换、附件上传、发问轮询与结果提取。
# 所有 DOM 选择器集中来自 engine/selectors.py，页面内 JS 片段集中来自 engine/_js.py。

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from app.engine.download import ScopedCdpDownloadSession, save_download_resiliently
from app.modules.gemini import _js
from app.modules.gemini.selectors import SELECTORS

# 向后兼容测试与外部引用的写入脚本别名
_WRITE_PROMPT_JS = _js.WRITE_PROMPT_JS

# 模型档位别名到网页菜单关键词（中英文及 data-test-id）的映射表
_MODEL_TIER_KEYWORDS: dict[str, list[str]] = {
    "thinking": ["neon", "thinking", "pro", "更深入"],
    "pro": ["neon", "pro", "thinking", "更深入"],
    "neon": ["neon", "更深入"],
    "flash": ["hydrogen", "flash", "fast", "日常帮助", "快速"],
    "fast": ["hydrogen", "fast", "flash", "日常帮助", "快速"],
    "hydrogen": ["hydrogen", "日常帮助"],
    "auto": ["自动", "auto"],
    "自动": ["自动", "auto"],
    "ultra": ["carbon", "ultra", "复杂工作"],
    "carbon": ["carbon", "复杂工作"],
}

# 归类为媒体上传通道（file_input_image）的文件扩展名集合
_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".svg",
    ".mp4",
    ".mov",
    ".webm",
}


# 手动取消正在等待的 Gemini 任务时抛出的控制异常
class TaskCancelledError(RuntimeError):
    pass


# 选择器失效、未登录、上传失败或提取失败等网页侧结构化异常
class DomError(RuntimeError):
    # 记录事件类型、失效选择器键与详情摘要，供上层写入 dom_events 诊断表
    def __init__(self, event_type: str, selector_key: str | None = None, detail: str = "") -> None:
        super().__init__(f"{event_type}: {selector_key or ''} {detail}".strip())
        self.event_type = event_type
        self.selector_key = selector_key
        self.detail = detail


# 页面基础状态（URL、登录态、输入框就绪态、当前模型与回复数）
@dataclass
class PageState:
    url: str
    logged_in: bool
    has_editor: bool
    model_label: str | None
    response_count: int


# 生成中轮询进度快照
@dataclass
class Progress:
    is_generating: bool
    response_count: int
    code_block_count: int
    text_len: int
    tail: str
    generated_file_count: int = 0
    text_hash: str = ""
    last_response_id: str = ""
    last_user_query_tail: str = ""
    has_response_after_last_user: bool | None = None


# 任务模式生成的可下载产物文件信息
@dataclass
class GeneratedFile:
    name: str
    file_type: str = ""
    path: str = ""
    size: int = 0


# 侧边栏单条历史对话摘要
@dataclass
class ConversationItem:
    thread_id: str
    title: str
    href: str
    active: bool


# 模型选择菜单中的单个模型或思考等级选项
@dataclass
class ModelOption:
    label: str
    test_id: str | None
    selected: bool
    disabled: bool


# 模型列表查询结果（当前标签、模型选项与思考等级选项）
@dataclass
class ModelListResult:
    current_label: str | None
    options: list[ModelOption]
    thinking_levels: list[ModelOption]


# 对话模式状态（chat / task）及是否已锁定不可切换
@dataclass
class ModeState:
    mode: Literal["chat", "task"]
    locked: bool
    available: list[str]


# 输入区已挂载附件的预览状态
@dataclass
class AttachmentInfo:
    name: str
    is_image: bool
    loading: bool


# 页面历史记录中的单轮对话（用户提问或模型回复）
@dataclass
class ConversationTurn:
    index: int
    role: Literal["user", "model"]
    text: str
    code_blocks: list[dict]


# 当前视口交互状态快照（用于检测脏页面及操作前后对比）
@dataclass
class ViewportSnapshot:
    url: str
    mode: ModeState
    model_label: str | None
    editor_text: str
    attachment_count: int
    attachments: list[dict]
    can_send: bool
    is_generating: bool
    user_query_count: int
    response_count: int

    # 序列化视口快照为纯字典结构
    def to_dict(self) -> dict:
        return asdict(self)


# Gemini 网页端无截图 DOM 驱动
class GeminiDriver:
    # 绑定目标 Playwright Page 实例
    def __init__(self, page) -> None:
        self.page = page

    # 检查当前页面 URL、登录态、输入框、模型档位与回复数
    async def check_state(self) -> PageState:
        data = await self.page.evaluate(_js.CHECK_STATE_JS, SELECTORS)
        url = str(data.get("url") or "")
        logged_out = bool(data.get("loggedOut")) or url.startswith("https://accounts.google.com")
        return PageState(
            url=url,
            logged_in=not logged_out,
            has_editor=bool(data.get("hasEditor")),
            model_label=data.get("modeLabel"),
            response_count=int(data.get("responseCount") or 0),
        )

    # 采集当前视窗交互状态快照，用于判断新对话页是否残留草稿或附件
    async def snapshot_viewport(self) -> ViewportSnapshot:
        data = await self.page.evaluate(_js.VIEWPORT_SNAPSHOT_JS, SELECTORS)
        mode_state = await self.get_mode()
        return ViewportSnapshot(
            url=str(data.get("url") or ""),
            mode=mode_state,
            model_label=data.get("modelLabel"),
            editor_text=str(data.get("editorText") or ""),
            attachment_count=int(data.get("attachmentCount") or 0),
            attachments=list(data.get("attachments") or []),
            can_send=bool(data.get("canSend")),
            is_generating=bool(data.get("isGenerating")),
            user_query_count=int(data.get("userQueryCount") or 0),
            response_count=int(data.get("responseCount") or 0),
        )

    # 若左侧边栏处于收起状态或仍在异步水合，等待对话列表渲染后再读取
    async def _ensure_sidebar_open(self) -> None:
        items = await self.page.evaluate(
            _js.LIST_CONVERSATIONS_JS,
            {"itemSelectors": SELECTORS["conversation_item"], "limit": 1},
        )
        if items:
            return
        clicked = await self.page.evaluate(_js.CLICK_FIRST_JS, SELECTORS["sidebar_open_button"])
        if clicked:
            await asyncio.sleep(0.5)
        if hasattr(self.page, "wait_for_selector"):
            try:
                await self.page.wait_for_selector(SELECTORS["conversation_item"][0], timeout=5000)
            except Exception:
                pass

    # 获取左侧边栏中的历史对话列表
    async def list_conversations(self, limit: int = 50) -> list[ConversationItem]:
        await self._ensure_sidebar_open()
        raw = await self.page.evaluate(
            _js.LIST_CONVERSATIONS_JS,
            {"itemSelectors": SELECTORS["conversation_item"], "limit": limit},
        )
        return [
            ConversationItem(
                thread_id=str(item["threadId"]),
                title=str(item["title"]),
                href=str(item["href"]),
                active=bool(item["active"]),
            )
            for item in (raw or [])
        ]

    # 开启新对话：优先点击页面 new_chat_button，未命中时直接导航回 /app 首页
    async def new_chat(self) -> None:
        new_chat_selectors = SELECTORS.get("new_chat_button") or []
        if new_chat_selectors:
            hit = await self.page.evaluate(_js.CLICK_FIRST_JS, new_chat_selectors)
            if hit:
                await asyncio.sleep(0.6)
                state = await self.check_state()
                if state.url.rstrip("/").endswith("/app") and state.has_editor:
                    return
        await self.page.goto("https://gemini.google.com/app", wait_until="domcontentloaded")
        if hasattr(self.page, "wait_for_selector"):
            await self.page.wait_for_selector(SELECTORS["prompt_input"][0], timeout=15000)

    # 按 thread_id、href 或标题子串切换历史对话（优先侧边栏点击，兜底直接跳转 URL）
    async def select_conversation(self, target: str) -> PageState:
        normalized = target.strip()
        if normalized.startswith("https://gemini.google.com"):
            normalized = normalized.removeprefix("https://gemini.google.com")
        convs = await self.list_conversations(limit=100)
        matched = next(
            (
                c
                for c in convs
                if c.thread_id == normalized
                or c.href == normalized
                or f"/app/{normalized}" == c.href
            ),
            None,
        )
        if matched is None:
            lowered = normalized.lower()
            matched = next((c for c in convs if lowered in c.title.lower()), None)

        if matched is not None and hasattr(self.page, "locator"):
            link = self.page.locator(f'a[href="{matched.href}"]')
            if await link.count() > 0:
                await link.first.click()
                await self.page.wait_for_function(
                    "(tid) => location.pathname.includes(tid)",
                    arg=matched.thread_id,
                    timeout=15000,
                )
                try:
                    await self.page.wait_for_selector(SELECTORS["reply_blocks"][0], timeout=8000)
                except Exception:
                    pass
                await asyncio.sleep(0.5)
                return await self.check_state()

        if matched is not None:
            target_url = f"https://gemini.google.com{matched.href}"
        elif normalized.startswith("/app/"):
            target_url = f"https://gemini.google.com{normalized}"
        elif "/" not in normalized and len(normalized) >= 8:
            target_url = f"https://gemini.google.com/app/{normalized}"
        else:
            raise DomError(
                "conversation_not_found", "conversation_item", f"未找到历史对话: {target}"
            )

        await self.page.goto(target_url, wait_until="domcontentloaded")
        if hasattr(self.page, "wait_for_selector"):
            await self.page.wait_for_selector(SELECTORS["prompt_input"][0], timeout=15000)
            try:
                await self.page.wait_for_selector(SELECTORS["reply_blocks"][0], timeout=8000)
            except Exception:
                pass
            await asyncio.sleep(0.5)
        return await self.check_state()

    # 获取当前对话框模式：chat（普通对话）或 task（任务模式）
    async def get_mode(self) -> ModeState:
        data = await self.page.evaluate(_js.GET_MODE_JS, SELECTORS)
        mode_val: Literal["chat", "task"] = "task" if data.get("mode") == "task" else "chat"
        return ModeState(
            mode=mode_val,
            locked=bool(data.get("locked")),
            available=list(data.get("available") or []),
        )

    # 切换新对话页的对话模式为普通对话（chat）或任务模式（task）
    async def set_mode(self, mode: Literal["chat", "task"]) -> ModeState:
        current = await self.get_mode()
        if current.mode == mode:
            return current
        if current.locked:
            # 刚进入 /app 页面时分段按钮可能仍在 Angular 水合中，短暂等待后再判锁定
            cur_url = str(getattr(self.page, "url", "") or "").rstrip("/")
            if cur_url.endswith("/app") and hasattr(self.page, "locator"):
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.5)
                    current = await self.get_mode()
                    if not current.locked:
                        break
        if current.mode == mode:
            return current
        if current.locked:
            raise DomError(
                "mode_locked",
                "mode_segmented_button",
                "已有对话不可切换任务/普通模式，请先调用 new_chat()",
            )
        label = "任务" if mode == "task" else "对话"
        alt_label = "Task" if mode == "task" else "Chat"
        if hasattr(self.page, "locator"):
            btn = self.page.locator(SELECTORS["mode_segmented_button"][0], has_text=label)
            if await btn.count() == 0:
                btn = self.page.locator(SELECTORS["mode_segmented_button"][0], has_text=alt_label)
            if await btn.count() == 0:
                raise DomError(
                    "selector_broken", "mode_segmented_button", f"未找到模式按钮: {label}"
                )
            await btn.first.click()
            await asyncio.sleep(0.4)
        else:
            clicked = await self.page.evaluate(
                _js.CLICK_FIRST_JS, SELECTORS["mode_segmented_button"]
            )
            if not clicked:
                raise DomError("selector_broken", "mode_segmented_button", "mode button not found")

        updated = await self.get_mode()
        if updated.mode != mode:
            raise DomError(
                "mode_switch_failed",
                "mode_segmented_button",
                f"目标模式={mode}, 实际={updated.mode}",
            )
        return updated

    # 发送 Escape 键关闭可能遗留的模型/上传弹层
    async def _close_overlay_if_any(self) -> None:
        if hasattr(self.page, "keyboard"):
            await self.page.keyboard.press("Escape")
            await asyncio.sleep(0.2)

    # 按候选选择器列表尝试点击；真实页面下轮询等待 Angular 水合完成，超时抛 DomError
    async def _click_selector(self, selector_key: str, timeout: float = 15.0) -> str:
        selectors = SELECTORS[selector_key]
        deadline = time.monotonic() + (timeout if hasattr(self.page, "locator") else 0.0)
        while True:
            hit = await self.page.evaluate(_js.CLICK_FIRST_JS, selectors)
            if hit:
                return str(hit)
            if time.monotonic() >= deadline:
                raise DomError("selector_broken", selector_key, f"{selector_key} not found")
            await asyncio.sleep(0.25)

    # 打开模型选择菜单并读取当前可用模型选项与思考等级列表
    async def get_models(self) -> ModelListResult:
        await self._click_selector("model_switcher")
        state = await self.check_state()
        await asyncio.sleep(0.35)
        try:
            menu_data = await self.page.evaluate(_js.READ_MODEL_MENU_JS, SELECTORS)
            if not menu_data:
                raise DomError("selector_broken", "model_menu", "model menu did not open")
            options = [
                ModelOption(
                    label=str(item["label"]),
                    test_id=item.get("testId"),
                    selected=bool(item.get("selected")),
                    disabled=bool(item.get("disabled")),
                )
                for item in menu_data.get("options", [])
            ]
            levels = [
                ModelOption(
                    label=str(item["label"]),
                    test_id=item.get("testId"),
                    selected=bool(item.get("selected")),
                    disabled=bool(item.get("disabled")),
                )
                for item in menu_data.get("thinkingLevels", [])
            ]
            return ModelListResult(
                current_label=state.model_label,
                options=options,
                thinking_levels=levels,
            )
        finally:
            await self._close_overlay_if_any()

    # 切换 Gemini 模型档位或思考等级（若当前已处于目标档位则直接跳过点击）
    async def switch_model(self, tier: str) -> str | None:
        keywords = _MODEL_TIER_KEYWORDS.get(tier.lower(), [tier.lower()])
        state = await self.check_state()
        if state.model_label and any(kw in state.model_label.lower() for kw in keywords):
            return state.model_label
        await self._click_selector("model_switcher")
        await asyncio.sleep(0.35)
        selected = await self.page.evaluate(_js.SELECT_MODEL_OPTION_JS, keywords)
        if not selected:
            await self._close_overlay_if_any()
            raise DomError(
                "selector_broken", "model_switcher", f"model option not found for {tier}"
            )
        await asyncio.sleep(0.35)
        return str(selected)

    # 读取当前输入区已挂载的附件预览列表及其加载状态
    async def list_attachments(self) -> list[AttachmentInfo]:
        raw = await self.page.evaluate(_js.ATTACHMENTS_STATE_JS, SELECTORS)
        return [
            AttachmentInfo(
                name=str(item.get("name") or ""),
                is_image=bool(item.get("isImage")),
                loading=bool(item.get("loading")),
            )
            for item in (raw or [])
        ]

    # 上传图片、文档或压缩包附件，实时检测页面错误提示并轮询等待上传进度完成
    # 清理输入框上方残留或上传卡住的附件预览卡片；若卡死无法移除则刷新页面兜底
    async def clear_attachments(self) -> int:
        clicked = 0
        with suppress(Exception):
            clicked = int(await self.page.evaluate(_js.CLEAR_ATTACHMENTS_JS) or 0)
        await asyncio.sleep(0.3)
        remaining: list[AttachmentInfo] = []
        with suppress(Exception):
            remaining = await self.list_attachments()
        if any(att.loading for att in remaining) and hasattr(self.page, "reload"):
            with suppress(Exception):
                await self.page.reload(wait_until="domcontentloaded", timeout=15000)
        return clicked

    async def upload_attachments(
        self,
        paths: list[str | Path] | str | Path,
        kind: Literal["auto", "image", "document", "archive"] = "auto",
        timeout: float | None = None,
    ) -> list[AttachmentInfo]:
        if isinstance(paths, (str, Path)):
            path_list = [Path(paths)]
        else:
            path_list = [Path(p) for p in paths]
        if not path_list:
            return await self.list_attachments()

        resolved: list[Path] = []
        for p in path_list:
            if not p.is_file():
                raise FileNotFoundError(f"待上传附件不存在: {p}")
            resolved.append(p.resolve())

        if timeout is None:
            total_mb = sum(p.stat().st_size for p in resolved) / (1024 * 1024)
            eff_timeout = min(180.0, max(30.0, 30.0 + total_mb * 10.0))
        else:
            eff_timeout = float(timeout)

        before = await self.list_attachments()
        expected_total = len(before) + len(resolved)

        image_files: list[str] = []
        doc_files: list[str] = []
        for p in resolved:
            is_img = kind == "image" or (kind == "auto" and p.suffix.lower() in _IMAGE_EXTENSIONS)
            if is_img:
                image_files.append(str(p))
            else:
                doc_files.append(str(p))

        if not hasattr(self.page, "locator"):
            raise RuntimeError("upload_attachments 需要真实 Playwright Page 支持 set_input_files")

        # 定位隐藏的 file input；若尚未渲染则先点击“上传和工具”按钮触发挂载
        async def _ensure_file_input(selectors: list[str]):
            for sel in selectors:
                loc = self.page.locator(sel)
                if await loc.count() > 0:
                    return loc.first
            clicked = await self.page.evaluate(_js.CLICK_FIRST_JS, SELECTORS["upload_menu_button"])
            if not clicked:
                raise DomError("selector_broken", "upload_menu_button", "未找到上传和工具按钮")
            await asyncio.sleep(0.4)
            for sel in selectors:
                loc = self.page.locator(sel)
                if await loc.count() > 0:
                    return loc.first
            return None

        if image_files:
            img_input = await _ensure_file_input(SELECTORS["file_input_image"])
            if img_input is None:
                await self._close_overlay_if_any()
                raise DomError("selector_broken", "file_input_image", "未找到图片上传 input")
            await img_input.set_input_files(image_files)
            await asyncio.sleep(0.3)

        if doc_files:
            doc_input = await _ensure_file_input(SELECTORS["file_input_file"])
            if doc_input is None:
                await self._close_overlay_if_any()
                raise DomError("selector_broken", "file_input_file", "未找到文档/压缩包上传 input")
            await doc_input.set_input_files(doc_files)
            await asyncio.sleep(0.3)

        await self._close_overlay_if_any()

        # 轮询等待全部预览卡片出现且脱离 loading，同时监测页面报错弹窗并在异常时清理残留
        deadline = time.monotonic() + eff_timeout
        try:
            while True:
                upload_error = await self.page.evaluate(_js.CHECK_UPLOAD_ERROR_JS)
                if upload_error:
                    raise DomError("upload_failed", "attachment_preview", str(upload_error))
                current = await self.list_attachments()
                if len(current) >= expected_total and all(not a.loading for a in current):
                    return current
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"等待附件上传完成超时（>{eff_timeout:.1f}s）："
                        f"期望 {expected_total} 个，当前 {len(current)} 个"
                    )
                await asyncio.sleep(0.4)
        except (TimeoutError, DomError):
            with suppress(Exception):
                await self.clear_attachments()
            raise

    # 上传单个图片附件的便捷包装
    async def upload_image(
        self, path: str | Path, timeout: float | None = None
    ) -> list[AttachmentInfo]:
        return await self.upload_attachments(path, kind="image", timeout=timeout)

    # 上传单个文档/代码/文本附件的便捷包装
    async def upload_document(
        self, path: str | Path, timeout: float | None = None
    ) -> list[AttachmentInfo]:
        return await self.upload_attachments(path, kind="document", timeout=timeout)

    # 上传单个压缩包附件（如 .zip）的便捷包装
    async def upload_archive(
        self, path: str | Path, timeout: float | None = None
    ) -> list[AttachmentInfo]:
        return await self.upload_attachments(path, kind="archive", timeout=timeout)

    # 以兼容 TrustedHTML 的方式向富文本输入框写入 prompt（仅填充不发送）
    async def fill_prompt(self, prompt: str) -> None:
        write_res = await self.page.evaluate(
            _js.WRITE_PROMPT_JS,
            {"prompt": prompt, "promptSelectors": SELECTORS["prompt_input"]},
        )
        if not write_res or not write_res.get("ok"):
            detail = (write_res or {}).get("error", "editor not found")
            raise DomError("selector_broken", "prompt_input", str(detail))

    # 点击发送按钮；真实页面下短暂等待按钮解除 disabled 状态
    async def click_send(self) -> None:
        await self._click_selector("send_button", timeout=5.0)

    # 写入 prompt 并短暂停顿等待前端响应 input 事件后点击发送
    async def send_prompt(self, prompt: str) -> None:
        await self.fill_prompt(prompt)
        await asyncio.sleep(0.3)
        await self.click_send()

    # 增量拉取当前最新回复的生成进度，避免在轮询阶段读取全量正文
    async def poll_progress(self) -> Progress:
        data = await self.page.evaluate(_js.POLL_PROGRESS_JS, SELECTORS)
        raw_after = data.get("hasResponseAfterLastUser")
        return Progress(
            is_generating=bool(data.get("isGenerating")),
            response_count=int(data.get("responseCount") or 0),
            code_block_count=int(data.get("codeBlockCount") or 0),
            text_len=int(data.get("textLen") or 0),
            tail=str(data.get("tail") or ""),
            generated_file_count=int(data.get("generatedFileCount") or 0),
            text_hash=str(data.get("textHash") or ""),
            last_response_id=str(data.get("lastResponseId") or ""),
            last_user_query_tail=str(data.get("lastUserQueryTail") or ""),
            has_response_after_last_user=bool(raw_after) if raw_after is not None else None,
        )

    # 判断长对话虚拟滚动或普通场景下本轮新回复是否已出现
    @staticmethod
    def _has_new_response(
        progress: Progress,
        *,
        min_response_count: int,
        before_progress: Progress | None,
        ever_generating: bool,
    ) -> bool:
        if min_response_count > 0 and progress.response_count >= min_response_count:
            return True
        if min_response_count <= 0 and before_progress is None:
            return True
        if ever_generating and progress.has_response_after_last_user is not False:
            return True
        if before_progress is None:
            return False
        if progress.has_response_after_last_user is False:
            return False
        if (
            progress.last_response_id
            and progress.last_response_id != before_progress.last_response_id
        ):
            return True
        if progress.text_hash and progress.text_hash != before_progress.text_hash:
            return True
        if not progress.text_hash and (
            progress.tail != before_progress.tail or progress.text_len != before_progress.text_len
        ):
            return True
        if (
            progress.last_user_query_tail
            and progress.last_user_query_tail != before_progress.last_user_query_tail
            and progress.has_response_after_last_user is True
        ):
            return True
        return False

    # 轮询等待直到停止按钮消失且输出连续多轮稳定；支持虚拟滚动签名变化、停滞超时与即时取消
    async def wait_until_done(
        self,
        poll_interval: float,
        timeout: float,
        min_response_count: int = 0,
        stable_polls: int | None = None,
        *,
        before_progress: Progress | None = None,
        cancel_event: asyncio.Event | None = None,
        no_response_timeout: float | None = None,
    ) -> Progress:
        # 真实页面默认要求连续 2 次签名一致才判完成，避免流式停顿瞬间误判
        required_stable = (
            max(1, stable_polls)
            if stable_polls is not None
            else (2 if hasattr(self.page, "locator") else 1)
        )
        started_at = time.monotonic()
        deadline = started_at + timeout
        stable_count = 0
        last_signature: tuple[int, int, int, int, str] | None = None
        ever_generating = False

        while True:
            if cancel_event is not None and cancel_event.is_set():
                with suppress(Exception):
                    await self.page.evaluate(_js.CLICK_FIRST_JS, SELECTORS["stop_button"])
                raise TaskCancelledError("任务已被手动取消")

            progress = await self.poll_progress()
            if progress.is_generating:
                ever_generating = True

            new_response_seen = self._has_new_response(
                progress,
                min_response_count=min_response_count,
                before_progress=before_progress,
                ever_generating=ever_generating,
            )
            has_content = (
                progress.text_len > 0
                or progress.code_block_count > 0
                or progress.generated_file_count > 0
            )
            ready = (
                not progress.is_generating
                and new_response_seen
                and (has_content or required_stable == 1)
            )
            if ready:
                sig = (
                    progress.response_count,
                    progress.text_len,
                    progress.code_block_count,
                    progress.generated_file_count,
                    progress.text_hash or progress.tail,
                )
                if last_signature == sig:
                    stable_count += 1
                else:
                    last_signature = sig
                    stable_count = 1
                if stable_count >= required_stable:
                    return progress
            else:
                stable_count = 0
                last_signature = None

            now = time.monotonic()
            if (
                no_response_timeout is not None
                and not ever_generating
                and not new_response_seen
                and (now - started_at) >= no_response_timeout
            ):
                raise TimeoutError(
                    f"Gemini 持续无响应停滞超时（>{no_response_timeout:.0f}s 未检测到生成信号）"
                )

            remaining = deadline - now
            if remaining <= 0:
                raise TimeoutError(f"等待 Gemini 回复超时（>{timeout}s）")
            sleep_s = min(poll_interval, remaining)
            if cancel_event is None:
                await asyncio.sleep(sleep_s)
            else:
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=sleep_s)
                except TimeoutError:
                    pass
                if cancel_event.is_set():
                    with suppress(Exception):
                        await self.page.evaluate(_js.CLICK_FIRST_JS, SELECTORS["stop_button"])
                    raise TaskCancelledError("任务已被手动取消")

    # 提取最新一轮回复中的全部代码块列表 [{idx, lang, code}]
    async def extract_code(self) -> list[dict]:
        data = await self.page.evaluate(_js.EXTRACT_CODE_JS, SELECTORS)
        if not data or not data.get("hasResponse"):
            raise DomError("empty_response", "reply_blocks", "no model-response found")
        return list(data.get("blocks") or [])

    # 提取最新一轮回复 DOM 并还原为标准 Markdown 文本
    async def extract_markdown(self) -> str:
        data = await self.page.evaluate(_js.EXTRACT_MARKDOWN_JS, SELECTORS)
        if not data or not data.get("hasResponse"):
            raise DomError("empty_response", "reply_blocks", "no model-response found")
        return str(data.get("markdown") or "")

    # 提取当前页面中完整的多轮对话记录（按 DOM 顺序返回 user / model）
    async def extract_conversation(self) -> list[ConversationTurn]:
        raw = await self.page.evaluate(_js.EXTRACT_CONVERSATION_JS, SELECTORS)
        turns: list[ConversationTurn] = []
        for item in raw or []:
            role: Literal["user", "model"] = "user" if item.get("role") == "user" else "model"
            turns.append(
                ConversationTurn(
                    index=int(item.get("index") or 0),
                    role=role,
                    text=str(item.get("text") or ""),
                    code_blocks=list(item.get("codeBlocks") or []),
                )
            )
        return turns

    # 列出最新一轮回复中的可下载产物卡片（如任务模式生成的 .zip 压缩包）
    async def list_generated_files(self) -> list[GeneratedFile]:
        raw = await self.page.evaluate(_js.LIST_GENERATED_FILES_JS, SELECTORS)
        return [
            GeneratedFile(
                name=str(item.get("name") or ""),
                file_type=str(item.get("fileType") or ""),
            )
            for item in (raw or [])
        ]

    # 清洗下载文件名中的路径穿越与 Windows 非法字符，并在缺失扩展名时按 file_type 补全
    @staticmethod
    def _safe_download_filename(raw_name: str | None, file_type: str, fallback_idx: int) -> str:
        base = Path(raw_name or "").name.strip()
        for ch in '<>:"/\\|?*':
            base = base.replace(ch, "_")
        if base in ("", ".", ".."):
            base = f"artifact_{fallback_idx}"
        if not Path(base).suffix and file_type:
            ext = "".join(c for c in file_type.lower() if c.isalnum())
            if ext:
                base = f"{base}.{ext}"
        return base

    # 下载最新一轮回复中的所有生成文件到 dest_dir，遇重名自动追加序号并返回本地文件信息
    async def download_generated_files(
        self, dest_dir: Path | str, timeout: float = 60.0
    ) -> list[GeneratedFile]:
        listed = await self.list_generated_files()
        if not listed:
            return []
        if not hasattr(self.page, "locator") or not hasattr(self.page, "expect_download"):
            raise DomError(
                "download_unsupported",
                "generated_file_download",
                "当前 Page 对象不支持文件下载捕获",
            )

        out_dir = Path(dest_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        resp_loc = self.page.locator(", ".join(SELECTORS["reply_blocks"])).last
        cards = resp_loc.locator(", ".join(SELECTORS["generated_file"]))
        card_count = await cards.count()
        btn_sel = ", ".join(SELECTORS["generated_file_download"])
        saved: list[GeneratedFile] = []

        async with ScopedCdpDownloadSession(self.page) as dl_session:
            for idx in range(card_count):
                card = cards.nth(idx)
                meta = listed[idx] if idx < len(listed) else GeneratedFile(name="")
                btn = card.locator(btn_sel)
                if await btn.count() == 0:
                    raise DomError(
                        "selector_broken",
                        "generated_file_download",
                        f"未找到产物下载按钮: index={idx}",
                    )
                dl_session.begin_file()
                async with self.page.expect_download(timeout=timeout * 1000) as dl_info:
                    await btn.first.click()
                dl = await dl_info.value

                chosen_name = self._safe_download_filename(
                    meta.name or getattr(dl, "suggested_filename", None),
                    meta.file_type,
                    idx,
                )
                target_path = out_dir / chosen_name
                stem, suffix = target_path.stem, target_path.suffix
                dup = 1
                while target_path.exists():
                    target_path = out_dir / f"{stem}_{dup}{suffix}"
                    dup += 1

                size = await save_download_resiliently(
                    dl,
                    target_path,
                    session=dl_session,
                    timeout=timeout,
                )
                saved.append(
                    GeneratedFile(
                        name=target_path.name,
                        file_type=meta.file_type,
                        path=str(target_path),
                        size=size,
                    )
                )
        return saved
