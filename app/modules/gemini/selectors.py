# 集中管理 gemini.google.com 的 DOM 选择器与降级备用规则。
# 约定：
# - 中英文界面选择器统一在此维护，避免散落在驱动与业务代码中
# - 每个语义键为有序候选列表 [主选择器, 备用1, ...]，驱动层按顺序降级尝试
# - 全部失效时 driver 抛出 DomError，由 services 层记录到 dom_events 便于排查改版

from __future__ import annotations

# Gemini 网页端各交互区域与状态节点的有序 CSS 选择器表
SELECTORS: dict[str, list[str]] = {
    # 输入与发送
    "prompt_input": [
        "rich-textarea .ql-editor",
        'div[contenteditable="true"][role="textbox"]',
    ],
    "send_button": [
        ".input-area-container button.send-button",
        "input-area-v2 button.send-button",
        '.input-area-container button[aria-label*="发送"]',
        '.input-area-container button[aria-label*="Send"]',
        'input-area-v2 button[aria-label*="发送"]',
        'input-area-v2 button[aria-label*="Send"]',
        "button.send-button",
    ],
    "stop_button": [
        ".input-area-container button.stop",
        "input-area-v2 button.stop",
        '.input-area-container button[aria-label*="停止"]',
        '.input-area-container button[aria-label*="Stop"]',
        '.input-area-container button[aria-label*="取消"]',
        '.input-area-container button[aria-label*="Cancel"]',
        'input-area-v2 button[aria-label*="停止"]',
        'input-area-v2 button[aria-label*="Stop"]',
        'button[aria-label="停止回答"]',
        'button[aria-label="停止生成"]',
        'button[aria-label="Stop response"]',
        'button[aria-label="Stop generating"]',
        '.input-area-container mat-icon[data-mat-icon-name="stop"]',
        '.input-area-container mat-icon[data-mat-icon-name="stop_circle"]',
        '.input-area-container mat-icon[fonticon="stop"]',
        '.input-area-container mat-icon[fonticon="stop_circle"]',
        'input-area-v2 mat-icon[data-mat-icon-name="stop"]',
        'input-area-v2 mat-icon[fonticon="stop"]',
        'mat-icon[data-mat-icon-name="stop"]',
        'mat-icon[data-mat-icon-name="stop_circle"]',
    ],
    # 回复提取
    "user_queries": ["user-query"],
    "user_query_text": [".query-text", ".query-text-line"],
    "reply_blocks": ["model-response"],
    "reply_markdown": [".markdown", "message-content"],
    "code_block": ["code-block"],
    "code_text": ["pre code", "code", "pre"],
    "code_lang": [".code-block-decoration span", ".header span"],
    # 模型选择
    "model_switcher": [
        '[data-test-id="bard-mode-menu-button"]',
        'button[aria-label*="模式选择器"]',
        'button[aria-label*="model"]',
    ],
    "model_menu": [
        '[data-test-id="gem-mode-menu"]',
        '[data-test-id="bard-mode-desktop-gem-menu"]',
    ],
    "model_option": [
        'gem-menu-item[role="menuitemradio"][data-test-id^="bard-mode-option-"]',
        '[data-test-id="gem-mode-menu"] gem-menu-item[role="menuitemradio"]',
    ],
    # 对话 / 任务模式切换（新对话页面可用）与任务态标识
    "mode_segmented_button": [
        ".gem-segmented-button-action",
        "gem-segmented-button button",
    ],
    "task_mode_markers": [
        '[data-test-id="remy-vm-command-execution-button"]',
        '[data-test-id="remy-goal-status-footer"]',
        ".remy-plan-pill",
    ],
    # 附件上传
    "upload_menu_button": [
        '.input-area-container button[aria-label*="上传和工具"]',
        '.input-area-container button[aria-label*="Upload"]',
        '.input-area-container button[aria-label*="上传"]',
        'input-area-v2 button[aria-label*="上传和工具"]',
        'input-area-v2 button[aria-label*="Upload"]',
        'input-area-v2 button[aria-label*="上传"]',
        'button[aria-label="上传和工具"]',
        'button[aria-label="Upload files"]',
    ],
    "file_input_image": [
        'input[type="file"][accept*="image"]',
    ],
    "file_input_file": [
        'input[type="file"][accept*=".zip"]',
        'input[type="file"][accept*=".pdf"]',
        'input[type="file"]:not([accept*="image"])',
    ],
    "attachment_preview": [
        "uploader-file-preview",
    ],
    "attachment_loading": [
        "uploader-file-preview .gem-attachment-content.loading",
        "uploader-file-preview mat-spinner",
    ],
    # 侧边栏与历史会话
    "sidebar_open_button": [
        'button[aria-label="打开边栏"]',
        'button[aria-label*="打开边栏"]',
        'button[aria-label*="主菜单"]',
        'button[aria-label*="Open menu"]',
        'button[aria-label*="Expand"]',
    ],
    "sidebar_close_button": [
        'button[aria-label="关闭边栏"]',
        'button[aria-label*="Close menu"]',
    ],
    "conversation_item": [
        '[data-test-id="conversation"]',
    ],
    "new_chat_button": [
        '[data-test-id="new-chat-button"] a',
        '[data-test-id="new-chat-button"]',
        'a[aria-label*="发起新对话"]',
        'a[aria-label*="New chat"]',
    ],
    # 回复产物下载与任务状态（任务模式）
    "generated_file": [
        "generated-file",
    ],
    "generated_file_name": [
        ".file-name-lr",
    ],
    "generated_file_type": [
        ".file-type-lr",
    ],
    "generated_file_download": [
        ".download-icon-button button",
        'gem-icon-button[fonticonname="download"] button',
        'button[aria-label*="下载"]',
        'button[aria-label*="Download"]',
    ],
    "task_status_footer": [
        '[data-test-id="status-footer"]',
        'remy-goal-status-footer [role="status"]',
    ],
    # 未登录状态检测节点
    "sign_in": [
        'a[href*="ServiceLogin"]',
        'button[aria-label*="登录"]',
        'button[aria-label*="Sign in"]',
    ],
}
