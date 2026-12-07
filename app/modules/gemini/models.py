# Gemini DOM 驱动数据结构与异常定义模块。

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Literal


class TaskCancelledError(RuntimeError):
    pass


class DomError(RuntimeError):
    def __init__(self, event_type: str, selector_key: str | None = None, detail: str = "") -> None:
        super().__init__(f"{event_type}: {selector_key or ''} {detail}".strip())
        self.event_type = event_type
        self.selector_key = selector_key
        self.detail = detail


@dataclass
class PageState:
    url: str
    logged_in: bool
    has_editor: bool
    model_label: str | None
    response_count: int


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


@dataclass
class GeneratedFile:
    name: str
    file_type: str = ""
    path: str = ""
    size: int = 0


@dataclass
class ConversationItem:
    thread_id: str
    title: str
    href: str
    active: bool


@dataclass
class ModelOption:
    label: str
    test_id: str | None
    selected: bool
    disabled: bool


@dataclass
class ModelListResult:
    current_label: str | None
    options: list[ModelOption]
    thinking_levels: list[ModelOption]


@dataclass
class ModeState:
    mode: Literal["chat", "task"]
    locked: bool
    available: list[str]


@dataclass
class AttachmentInfo:
    name: str
    is_image: bool
    loading: bool


@dataclass
class ConversationTurn:
    index: int
    role: Literal["user", "model"]
    text: str
    code_blocks: list[dict]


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

    def to_dict(self) -> dict:
        return asdict(self)
