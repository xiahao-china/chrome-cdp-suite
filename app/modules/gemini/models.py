# Gemini DOM 驱动数据结构与异常定义模块。

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal


# 表示任务被用户主动取消时抛出的运行时异常
class TaskCancelledError(RuntimeError):
    pass


# 表示 Gemini 页面 DOM 异常或未登录时抛出的诊断异常
class DomError(RuntimeError):
    # 初始化 DOM 异常并记录事件类型、选择器键名与详情
    def __init__(self, event_type: str, selector_key: str | None = None, detail: str = "") -> None:
        super().__init__(f"{event_type}: {selector_key or ''} {detail}".strip())
        self.event_type = event_type
        self.selector_key = selector_key
        self.detail = detail


# 表示 Gemini 页面的登录态、URL 与回复数量基础状态
@dataclass
class PageState:
    url: str
    logged_in: bool
    has_editor: bool
    model_label: str | None
    response_count: int


# 表示单次轮询采样到的 Gemini 回复生成进度快照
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


# 表示 Gemini 回复中生成并下载的单个文件元数据
@dataclass
class GeneratedFile:
    name: str
    file_type: str = ""
    path: str = ""
    size: int = 0


# 表示网页侧边栏中的单条历史对话摘要
@dataclass
class ConversationItem:
    thread_id: str
    title: str
    href: str
    active: bool


# 表示模型选择菜单中的单个模型档位选项
@dataclass
class ModelOption:
    label: str
    test_id: str | None
    selected: bool
    disabled: bool


# 表示模型菜单读取结果（当前模型与全部可选项）
@dataclass
class ModelListResult:
    current_label: str | None
    options: list[ModelOption]
    thinking_levels: list[ModelOption]


# 表示当前对话模式（chat / task）及其锁定与可用状态
@dataclass
class ModeState:
    mode: Literal["chat", "task"]
    locked: bool
    available: list[str]


# 表示输入框中已附加的单个附件状态信息
@dataclass
class AttachmentInfo:
    name: str
    is_image: bool
    loading: bool


# 表示历史对话中的单轮用户或模型发言内容
@dataclass
class ConversationTurn:
    index: int
    role: Literal["user", "model"]
    text: str
    code_blocks: list[dict]


# 表示 Gemini 视口完整状态快照（模式、模型、草稿与附件）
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

    # 将视口快照数据类转换为普通字典
    def to_dict(self) -> dict:
        return asdict(self)
