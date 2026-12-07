---
name: chrome-cdp-tunnel
description: >-
  本地持久化 Chrome 桥接套件（127.0.0.1:19100 统一 MCP/REST 中枢 + 127.0.0.1:19000 CDP 底座），
  提供网页版 Gemini（支持 Task 模式文件交互）、淘宝商品/SKU/评价晒图/购物车、BOSS 直聘只读查询三大能力。
  需要通过已登录的日常 Chrome 调用这三类网页能力时使用本技能。
---

# Chrome CDP Suite (`chrome-cdp-tunnel`) 使用指南

通过本机已登录的日常 Chrome 提供 **Gemini Web**、**淘宝查询与购物车**、**BOSS 直聘只读检索**三大能力，首次授权后可长期复用。

## 一、调用方式

1. **接入入口（统一连 `19100`）**：
   - **MCP（推荐）**：`http://127.0.0.1:19100/mcp`
   - **REST API**：`http://127.0.0.1:19100/api/v1/*`（健康检查：`GET /api/v1/health`）
   - 若配置了 `API_TOKEN`，请求头携带 `Authorization: Bearer <token>`；未配置则本机免鉴权。
   - **淘宝旧 CLI 兼容**：设 `$env:TAOBAO_CDP_URL="http://127.0.0.1:19000/compat/taobao"` 可零改动接入。
2. **启动检查**：
   - 先请求 `GET http://127.0.0.1:19100/api/v1/health`，`status == "ok"` 直接调用，勿重复拉起。
   - 未启动时：确保 Chrome 已在 `chrome://inspect/#remote-debugging` 开启远程调试，再运行 `chrome-cdp-tunnel.exe --no-pause`（桌面可双击；首次需在 Chrome 点一次「允许」）。
   - 常用控制：`--status --no-pause`（查状态）、`--stop --no-pause`（仅停服务保留连接，下次秒复连）、`--stop --all --no-pause`（彻底停止，绝不关闭 Chrome）。
3. **调用端注意（Windows）**：
   - 优先使用 **MCP 工具**；调用 REST API 建议用 **Python UTF-8 脚本**（写 `.py` 文件执行，明确 `utf-8` 编码），**避免直接用 PowerShell `Invoke-RestMethod` 或 `@"..."@`**（易产生中文乱码或反引号 ```` ``` ```` 转义损坏）。

---

## 二、使用场景与使用方法

### 1. 网页版 Gemini（高额度算力外包 · 优先委派主体工作）
- **核心工具**：`gemini_submit_task`、`gemini_get_task_status`、`gemini_get_task_result`、`gemini_manage_session`（对应 `/api/v1/gemini/*`）。
- **定位与原则**：网页版 Gemini 额度充裕，应**尽量将推理、架构设计、代码生成/重构、批量数据分析与图包比对等繁重任务委派给它**，本地只保留**必须在本机完成的工作**（打包材料、合并覆盖产物、执行测试/构建与最终验收）。
- **使用场景举例**：整仓重构与多文件改造、复杂 Bug/日志排查、长文档提炼与方案评审、批量商品或晒图对比、生成成套脚本或分析报告等。
- **使用规则与注意事项**：
  1. **优先采用 `task` 模式**：非简单问答一律传 `chat_mode="task"` + `model_tier="thinking"`（或 `"pro"`）。注意**只能在全新对话（不传 `thread_id`）开启 `task` 模式**，已有历史对话无法切换。
  2. **超过 3 个文件一律打 `.zip`**：待上传文件数量 `> 3` 个时先本地打包为 `.zip` 上传（仅 `task` 模式会自动解压读取目录；普通 `chat` 仅可见文件名）。源码打包务必排除 `.venv`、`node_modules`、`dist`、`build`、`__pycache__`、`.git`、`data`、`.env` 等无关目录与敏感文件。
  3. **图片上传前必须压缩**：长边建议缩至 `<= 1280px`、JPEG `<= 150 KB/张`，严禁直接上传数 MB 高清原图导致卡顿或超时。
  4. **单压缩包不超过 `45 MB`**：超限请按 `<45 MB/卷` 拆分。第 1 卷新建 `task` 会话说明“共 N 份，收到先确认”，拿到 `thread_id` 后携同一 `thread_id` 依次续传，最后一卷再发执行指令。
  5. **结果较多时要求交付 `.zip`**：产出多文件、整仓修改或批量报告时，在 Prompt 中明确要求“保持相对路径打包为 `.zip` 在工作区交付，正文勿贴完整源码”。提交后按 **20–45 秒**间隔查询状态，完成后通过 `gemini_get_task_result` 的 `files` 字段读取自动下载的本地路径（默认 `data/downloads/<task_id>/`）。
  6. **会话习惯**：重任务优先新开会话，避免超长对话触发网页端上下文回收；误提交可取消单任务，完结不再续聊时调用 `close` 释放页签。附件与下载路径限工作目录、`data/` 或系统临时目录。

### 2. 淘宝查询与购物车（选品比价 / 核价 / 抓晒图 / 订单）
- **核心工具**：`taobao_search`、`taobao_specs`、`taobao_detail`、`taobao_shop_search`、`taobao_orders`、`taobao_cart_list`、`taobao_cart_add`、`taobao_cart_remove`、`taobao_review_pictures`（对应 `/api/v1/taobao/*`）。
- **使用场景举例**：关键词搜商品、按 SKU 核实真实到手价、店内搜、查历史订单、管理购物车、抓取买家实拍晒图并压缩打包交给 Gemini 分析。
- **注意事项**：
  - **列表价 ≠ 实价**：`search` 仅作初筛，报价或选品前必须调 `taobao_detail` 按指定规格核价。
  - **严格串行、勿关专用窗口**：操作会在独立可见 Chrome 窗口真实交互并置前以规避风控，请勿并发请求、手动关窗或频繁最小化。
  - **写操作红线**：`taobao_cart_add` / `taobao_cart_remove` 仅在用户明确确认目标条目后逐条执行，严禁自动批量操作或代下单。
  - **风控处理**：遇到滑块或人机验证立即停止，由用户在 Chrome 手动过验证并静置 1–2 分钟后再继续，禁止自动重试。
  - **晒图联动 Gemini**：调用 `taobao_review_pictures(..., download=True, compress=True, pack_zip=True)` 可一键产出压缩后的 `review_pictures.zip`，直接传给 Gemini `task` 模式对比成分表或实物图。

### 3. BOSS 直聘只读查询（岗位搜集 / JD 获取）
- **核心工具**：`boss_get_status`、`boss_search_jobs`、`boss_get_job_detail`、`boss_clear_risk_lock`（对应 `/api/v1/boss/*`）。
- **使用场景举例**：按城市、薪资、经验、福利与 HR 活跃度筛选在招岗位，只读提取完整 JD（不支持投递或打招呼）。
- **注意事项**：
  - **优先带列表上下文查详情**：调 `boss_get_job_detail` 时尽量传入搜索返回的 `security_id` + `lid`（或传 `card_only=True`），减少高频直击详情页触发风控；翻页 `max_scan_pages` 建议控制在 1–3。
  - **风控锁定不可自动解除**：触发安全验证或风控锁后须立即停止，由用户在日常 Chrome 手动验证确认恢复后，再根据用户指令调用 `boss_clear_risk_lock` 解锁。
