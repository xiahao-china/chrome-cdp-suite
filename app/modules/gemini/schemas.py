# 会话相关 Pydantic 入参 / 出参模型（REST 与 MCP 共用）。

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# 会话管理支持的操作类型
SessionAction = Literal["create", "list", "attach", "history", "close", "cleanup"]


# 创建会话请求体
class SessionCreateRequest(BaseModel):
    topic: str | None = None
    model_tier: str | None = None
    reuse_if_open: bool = True


# 绑定/恢复网页已有历史对话请求体
class SessionAttachRequest(BaseModel):
    target: str
    topic: str | None = None
    model_tier: str | None = None


# 会话基础信息响应体
class SessionInfo(BaseModel):
    thread_id: str
    url: str | None = None
    model_tier: str | None = None
    topic: str | None = None
    reused: bool = False


# 会话操作（创建/列举/绑定/历史/关闭/清理）通用响应体
class SessionActionResponse(BaseModel):
    action: SessionAction
    ok: bool
    thread_id: str | None = None
    cleaned: int | None = None
    url: str | None = None
    topic: str | None = None
    reused: bool | None = None
    sessions: list[dict] | None = None
    web_conversations: list[dict] | None = None
    turns: list[dict] | None = None


# 任务状态、结果模式与对话模式枚举
TaskStatus = Literal["queued", "running", "done", "failed", "interrupted", "cancelled"]
ResultMode = Literal["code", "markdown"]
ChatMode = Literal["chat", "task"]


# 提交子任务请求体
class TaskSubmitRequest(BaseModel):
    prompt: str = Field(min_length=1)
    model_tier: str | None = None
    thread_id: str | None = Field(default=None, description="复用已有会话续聊；为空则新建对话")
    topic: str | None = Field(
        default=None,
        description="可选会话主题标签；未传 thread_id 时优先复用同 topic 的未关闭会话",
    )
    mode: ResultMode = "markdown"
    attachments: list[str] | None = Field(
        default=None, description="本地待上传附件路径列表（图片/文档/压缩包）"
    )
    chat_mode: ChatMode | None = Field(
        default=None,
        description="可选对话模式：chat（普通对话）或 task（任务模式，支持工作区导出压缩包）",
    )
    download_dir: str | None = Field(
        default=None,
        description="可选下载保存目录（未指定时默认保存到 data/downloads/<task_id>/）",
    )


# 提交子任务响应体（异步受理后立即返回）
class TaskSubmitResponse(BaseModel):
    task_id: str
    status: TaskStatus = "queued"


# 批量查询任务状态请求体
class BatchStatusRequest(BaseModel):
    task_ids: list[str] = Field(min_length=1)


# 单条任务状态摘要项
class TaskStatusItem(BaseModel):
    task_id: str
    status: TaskStatus
    thread_id: str | None = None
    error: str | None = None


# 回复中提取出的单个代码块结构
class CodeBlock(BaseModel):
    idx: int
    lang: str = ""
    code: str


# 任务模式导出的本地下载文件信息
class DownloadedFile(BaseModel):
    name: str
    file_type: str = ""
    path: str
    size: int = 0


# 已完成任务的最终结果响应体
class TaskResultResponse(BaseModel):
    task_id: str
    status: TaskStatus
    thread_id: str | None = None
    mode: ResultMode
    content: str | None = None
    code_blocks: list[CodeBlock] | None = None
    files: list[DownloadedFile] | None = None
