taobao-script-search 交付说明（2026-12-07）
==========================================
本包为持久化 CDP 混合传输升级版（v4 风控加固）：
- 分段冷却限速：常规读 3–5.5s，写操作（addBag/update.bag）与 orders 翻页 5–9s，每连续 12–15 次请求自动插入 15–30s 可中断冷却休息（自然长停顿自动归零计数）；不伪造假鼠标轨迹，依托真实 Chrome 会话与合理节奏兜底；
- Worker 页定期自然换血：单 worker 页累计满 40 次请求或存活超 50 分钟后自动关闭并重建种子页，刷新 et_f.js/baxia/isg 状态，/health 新增各页 requests/age_s 与 pacing/worker_refreshes 诊断；
- 继承 v3 全部能力：
- 参考 gemini-web-bridge 完成无锁防重（含 Windows venv shim 适配）、后台无窗口常驻、
  CDP 双模式自适应（active_port / endpoint）+ 断线自动重连；
- 修复 shop-search 下 asynSearch.htm 分流；
- cart-add 切换为 mtop.trade.addBag v3.1 (POST)，完整支持单品与多 SKU 加购并返回 cartId，
  同时修补旧 parseAddCartResult 拦截 error/errorCode 杜绝假阳性；
- 补全 CDP 传输层与 MTOP cart-add 离线单元测试。

## 快速开始
1. 启动守护进程（默认无锁防重 + 后台无窗口常驻，需带 Playwright 的 Python）：
   "D:/项目/ai-guidance-packs/AI热插拔skill/gemini-web-bridge/.venv/Scripts/python.exe" tools/cdp_daemon.py
   - 首次如弹出「允许远程调试吗？」，在 Chrome 点一次「允许 / Allow」，之后常驻零弹窗；
   - 后台日志写入 `.runtime/cdp-daemon.log`（超 5MiB 自动轮转为 `.log.1`），PID 标记写入 `.runtime/cdp-daemon.pid`；
   - 常用管理：`--status` 查看状态与诊断 / `--stop` 优雅停止（绝不关闭 Chrome） / `--foreground` 前台排障 / `--no-pause`。
2. 健康检查：curl http://127.0.0.1:19222/health（含 pid / cdp_mode / ws_connected / pages）
3. 使用：node bin/taobao.js search <关键词>（或通过 WorkBuddy skill taobao-product-search）
4. 纯 HTTP 回退：设 `TAOBAO_TRANSPORT=http`（需在仓库根目录配置 `cookie.json`）。

## CDP 环境变量
- `TAOBAO_CDP_MODE`：`auto`（默认，自动探测 active_port / endpoint）| `active_port` | `endpoint`
- `TAOBAO_CDP_ENDPOINT`：默认 `http://127.0.0.1:9222`
- `TAOBAO_CHROME_USER_DATA_DIR`：可选，覆盖默认 Chrome User Data 目录
- `TAOBAO_CDP_URL`：CLI 连接守护进程地址，默认 `http://127.0.0.1:19222`
- `TAOBAO_PACE_MIN` / `TAOBAO_PACE_JITTER`：常规读间隔（默认 `3.0` + `2.5`s）
- `TAOBAO_PACE_MIN_SENSITIVE` / `TAOBAO_PACE_JITTER_SENSITIVE`：写操作与 orders 间隔（默认 `5.0` + `4.0`s）
- `TAOBAO_COOLDOWN_MIN_REQS` / `TAOBAO_COOLDOWN_MAX_REQS` / `TAOBAO_COOLDOWN_MIN_S` / `TAOBAO_COOLDOWN_MAX_S`：分段冷却阈值与时长（默认 `12–15` 次 / `15–30`s）
- `TAOBAO_WORKER_MAX_REQUESTS` / `TAOBAO_WORKER_MAX_AGE_S`：Worker 页自然换血阈值（默认 `40` 次 / `3000`s）

## 目录
- src/                     TypeScript 源码（core/cdp-transport.ts 为 CDP 传输层）
- tools/cdp_daemon.py      常驻守护进程主入口（/mtop /fetch /cookie /health /shutdown + capture 通道）
- tools/cdp_instance.py    无锁 PID 标记（含 create_time 防复用）+ Win32 进程扫描兜底
- tools/cdp_endpoint.py    CDP 双模式（active_port / endpoint）自适应解析与探测
- tools/cdp-transport.test.ts  CDP 传输层离线单元测试（已接入 npm test）
- tools/archive/           一次性协议探针脚本（留档参考）
- skill/SKILL.md           AI 客户端使用说明（持久化 CDP 语义 + 管理命令 + 错误恢复速查表）

## 测试
- npm test（包含原 53 项 HTTP/核心逻辑测试 + 新增 tools/cdp-transport.test.ts 离线单测）
- python -m py_compile tools/cdp_daemon.py tools/cdp_instance.py tools/cdp_endpoint.py tools/test_cdp_daemon_hardening.py
- python -m unittest tools/test_cdp_daemon_hardening.py

## 真机验收清单
- 启动守护进程（首次拉起 → 重复启动防重退出码 0 → --status → /health → --stop）
- 业务全链路：search → detail → shop-search → cart-list → cart-add → cart-remove
