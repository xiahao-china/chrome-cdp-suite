# Gemini Web DOM 交互与数据提取 JS 脚本资产 Facade（实体脚本位于 app/assets/js/gemini/）。

from __future__ import annotations

from app.core.assets import load_js

CHECK_STATE_JS = load_js("gemini/check_state.js")
WRITE_PROMPT_JS = load_js("gemini/write_prompt.js")
CLICK_FIRST_JS = load_js("gemini/click_first.js")
POLL_PROGRESS_JS = load_js("gemini/poll_progress.js")
EXTRACT_CODE_JS = load_js("gemini/extract_code.js")
EXTRACT_MARKDOWN_JS = load_js("gemini/extract_markdown.js")
EXTRACT_CONVERSATION_JS = load_js("gemini/extract_conversation.js")
LIST_CONVERSATIONS_JS = load_js("gemini/list_conversations.js")
GET_MODE_JS = load_js("gemini/get_mode.js")
READ_MODEL_MENU_JS = load_js("gemini/read_model_menu.js")
SELECT_MODEL_OPTION_JS = load_js("gemini/select_model_option.js")
ATTACHMENTS_STATE_JS = load_js("gemini/attachments_state.js")
CLEAR_ATTACHMENTS_JS = load_js("gemini/clear_attachments.js")
CHECK_UPLOAD_ERROR_JS = load_js("gemini/check_upload_error.js")
VIEWPORT_SNAPSHOT_JS = load_js("gemini/viewport_snapshot.js")
LIST_GENERATED_FILES_JS = load_js("gemini/list_generated_files.js")

__all__ = [
    "CHECK_STATE_JS",
    "WRITE_PROMPT_JS",
    "CLICK_FIRST_JS",
    "POLL_PROGRESS_JS",
    "EXTRACT_CODE_JS",
    "EXTRACT_MARKDOWN_JS",
    "EXTRACT_CONVERSATION_JS",
    "LIST_CONVERSATIONS_JS",
    "GET_MODE_JS",
    "READ_MODEL_MENU_JS",
    "SELECT_MODEL_OPTION_JS",
    "ATTACHMENTS_STATE_JS",
    "CLEAR_ATTACHMENTS_JS",
    "CHECK_UPLOAD_ERROR_JS",
    "VIEWPORT_SNAPSHOT_JS",
    "LIST_GENERATED_FILES_JS",
]
