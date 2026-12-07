---
name: chrome-cdp-tunnel
description: >-
  Three-in-one persistent Chrome CDP suite (127.0.0.1:19000 persistent CDP tunnel +
  127.0.0.1:19100 unified Gemini Web / BOSS Zhipin read-only / Taobao / Debug hub).
  Single executable runs the decoupled CDP tunnel daemon and the 21-tool MCP/REST capability hub.
---

# Chrome CDP Suite (`chrome-cdp-tunnel`) — 三合一全能本地桥接器

单个可执行文件（`chrome-cdp-tunnel.exe`）集成 **持久化 CDP 隧道底座 + Gemini Web + BOSS 直聘（严格只读）+ 淘宝商品查询 + 统一调试**：

1. **持久化 CDP 隧道进程（`127.0.0.1:19000`）**：唯一持锁 Chrome `DevToolsActivePort`（Patchright 内核），提供 `/api/v1/tabs/*`、`/api/v1/page/*`、`/compat/taobao/*` 与 `/api/v1/debug*`。
2. **三合一能力中枢进程（`127.0.0.1:19100`）**：通过 `19000` 隧道复用同一 Chrome 连接，统一挂载 21 个 MCP 工具（`http://127.0.0.1:19100/mcp`）与四大域 REST 接口：
   - **Gemini Web（`/api/v1/gemini/*`）**：`gemini_submit_task`、`gemini_get_task_status`、`gemini_get_task_result`、`gemini_manage_session`（SQLite 会话与附件下载）
   - **BOSS 直聘只读（`/api/v1/boss/*`）**：`boss_get_status`、`boss_search_jobs`、`boss_get_job_detail`、`boss_clear_risk_lock`（防反调试踢退 + 风控硬锁）
   - **淘宝商品查询（`/api/v1/taobao/*`）**：`taobao_health`、`taobao_search`、`taobao_specs`、`taobao_detail`、`taobao_shop_search`、`taobao_orders`、`taobao_cart_list`、`taobao_cart_add`、`taobao_cart_remove`
   - **统一调试（`/api/v1/debug*`）**：`tunnel_debug_overview`、`tunnel_list_tabs`、`tunnel_refresh_namespace`、`tunnel_probe_origin`

## 快速启动与生命周期管理

1. 在日常 Chrome 地址栏打开 `chrome://inspect/#remote-debugging` 并启用远程调试。
2. 双击 `chrome-cdp-tunnel.exe`（或运行 `python -m app.launcher`）：
   - 首次冷启动时自动以独立后台进程拉起 `19000` CDP 隧道（仅首连时 Chrome 弹一次“允许远程调试？”），就绪后启动 `19100` 三合一能力中枢。
   - **断开重连零弹窗**：执行 `--stop` 默认只停止 `19100` 能力中枢并清理业务页签，`19000` 持久隧道继续常驻；再次双击 `exe` 检测到 `19000` 在线直接复用！
   - 若需连同 `19000` 隧道一起停止：运行 `--stop --all`（仍绝不关闭你的日常 Chrome）。
   - 查看状态：`--status`；前台调试运行：`--foreground`；仅启隧道：`--tunnel-only`。
3. 淘宝外部 CLI 零代码兼容：外部脚本设置 `$env:TAOBAO_CDP_URL="http://127.0.0.1:19000/compat/taobao"` 仍可继续直连复用。
