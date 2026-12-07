# chrome-cdp-tunnel

独立持久化 Chrome CDP 隧道底座（**1 个常驻 CDP 底座 + 3 大热插拔业务客户端 + 统一调试能力**）。

## 核心架构

```text
日常 Chrome (DevToolsActivePort / endpoint)
        │  唯一持久 Patchright CDP 长连接（首次允许一次，后续零弹窗）
        ▼
┌──────────────────────────────────────────────────────────┐
│ chrome-cdp-tunnel (127.0.0.1:19000, 独立后台常驻守护进程)  │
│  ├─ namespace: gemini (多页签会话绑定 + LRU 回收 + 双保险下载)│
│  ├─ namespace: taobao (MTOP + page/xhr + 12-15次冷却 + 换血)│
│  ├─ namespace: boss   (单常驻页 + 10-12次冷却 + 防踢熔断)  │
│  └─ 统一调试面: GET /api/v1/debug + MCP /mcp (4 个调试工具) │
└──────────────────────────────────────────────────────────┘
        ▲                  ▲                  ▲
   gemini-web-bridge  taobao-script-search  boss-zhipin-bridge
   (独立启停/热插拔)     (零代码改 URL 接入)     (独立启停/热插拔)
```

## 关键特性

- **唯一持锁 CDP 连接**：基于 `patchright>=1.45` 附着日常 Chrome，规避标准 Playwright 的 `Runtime.enable` 特征；支持断线自动重连；优雅退出时仅关闭自建标签页，**绝不调用 `browser.close()`**。
- **无锁防重后台守护**：复用 `data/bridge.pid` + Win32 进程枚举（兼容 Windows venv shim 与 PyInstaller `--onefile`），支持双击后台启动、`--foreground`、`--status`、`--stop`、`--no-pause`，日志自动轮转写入 `data/tunnel.log`。
- **命名空间强隔离**：`gemini` / `taobao` / `boss` 及任意自定义命名空间拥有独立 `asyncio.Lock`、标签页池、分段冷却限速器与换血/熔断策略，绝不互相阻塞或污染。
- **开箱即用淘宝兼容层**：`/compat/taobao/{health,mtop,fetch,cookie,shutdown}` 与现有 `taobao-script-search` 协议完全对齐；配置 `TAOBAO_CDP_URL=http://127.0.0.1:19000/compat/taobao` 即可零代码接入，且 `/shutdown` 只清淘宝标签页、不杀共享底座。
- **统一调试与本机安全**：提供 `GET /api/v1/debug` 与 `/mcp` 四个只读/诊断工具；内置 `LocalOnlyMiddleware`（Host/Origin 本机白名单防 DNS 重绑定）与可选静态 Bearer `API_TOKEN`。

## 快速开始

```powershell
# 1. 安装依赖（推荐使用 uv）
uv sync --group dev

# 2. 启动后台隧道底座（默认监听 127.0.0.1:19000）
uv run python -m app.launcher

# 3. 查看状态 / 停止底座
uv run python -m app.launcher --status
uv run python -m app.launcher --stop

# 4. 前台调试模式
uv run python -m app.launcher --foreground
```

## 开发验证与打包

```powershell
# 代码规范检查与离线全量单元测试
uv run ruff check .
uv run pytest -v

# 打包 Windows 单文件可执行程序（产出 dist/chrome-cdp-tunnel/）
.\scripts\build_exe.ps1
```

更多接入细节与 SDK 示例请参见 [`docs/migration.md`](docs/migration.md) 与 [`skill/SKILL.md`](skill/SKILL.md)。
