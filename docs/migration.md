# 迁移接入指南：将三大业务能力接入 `chrome-cdp-tunnel`

本文档说明如何让 **淘宝 (`taobao-script-search`)**、**Gemini Web (`gemini-web-bridge`)** 与 **BOSS 直聘 (`boss-zhipin-bridge`)** 共享同一个持久化 `chrome-cdp-tunnel`（默认 `http://127.0.0.1:19000`），实现：

- 首次仅弹一次 Chrome「允许远程调试吗？」确认框，后续三大能力任意启停、重编、热插拔 **彻底零二次弹窗**；
- 三大命名空间（`gemini` / `taobao` / `boss`）各自独立互斥锁、标签页池与反爬节流，绝不互相拖慢或污染；
- 任一业务服务退出时，只释放自身命名空间标签页，共享隧道底座继续在后台常驻。

## 1. 淘宝 (`taobao-script-search`)：零代码迁移

现有 `src/core/cdp-transport.ts` 通过 `process.env.TAOBAO_CDP_URL` 定位 CDP 守护进程，**无需修改一行 TypeScript 代码**。

1. 启动 `chrome-cdp-tunnel`（双击 `chrome-cdp-tunnel.exe` 或运行 `python -m app.launcher`）。
2. 在运行淘宝 CLI/MCP 的环境中设置环境变量：

```powershell
$env:TAOBAO_CDP_URL = "http://127.0.0.1:19000/compat/taobao"
```

3. 兼容映射一览：

| 原 `cdp_daemon.py` 路由 | 隧道底座兼容路由 | 行为说明 |
| :--- | :--- | :--- |
| `GET /health` | `GET /compat/taobao/health` | 返回 `ws_connected`、`pages`、`pacing` 与 `shared_tunnel: true` |
| `POST /mtop` | `POST /compat/taobao/mtop` | 在 `taobao` 命名空间执行 `window.lib.mtop.request`（含 Baxia/et_f 就绪与 GET 重试/POST 禁重试） |
| `POST /fetch` | `POST /compat/taobao/fetch` | 支持 `page`（临时页，`alreadyDecoded: true`）与 `xhr`（Worker 同域 base64，`alreadyDecoded: false`） |
| `POST /cookie` | `POST /compat/taobao/cookie` | 读取 `taobao` / `tmall` 常驻页 `document.cookie` |
| `POST /shutdown` | `POST /compat/taobao/shutdown` | **仅清理 `taobao` 命名空间自建标签页**，底座继续常驻运行 |

> 若未配置 `API_TOKEN`（默认），本机直连零配置即可工作；若配置了 `API_TOKEN`，需确保调用端携带 `Authorization: Bearer <token>`。

## 2. BOSS 直聘 (`boss-zhipin-bridge`)：复用 `TunnelClient`

将 `BossBrowserManager` 的底层执行切换为调用 `TunnelClient` 的 `boss` 命名空间（内置单常驻页 `https://www.zhipin.com/`、3.5–6.5s 间隔、10–12 次冷却 15–25s、35 次/45 分钟换血与 `about:blank` 防踢熔断）：

```python
from app.suite.client.tunnel_client import TunnelClient

client = TunnelClient(
    base_url="http://127.0.0.1:19000",
    token=os.environ.get("CDP_TUNNEL_API_TOKEN"),
    auto_start=True,
    tunnel_cwd="../chrome-cdp-tunnel",
)

# 启动自检：若底座已在线直接复用，否则自动后台拉起
await client.ensure_running()

# 检查脱敏 Cookie（如 __zp_stoken__ 是否存在）
cookies = await client.cookies(
    namespace="boss",
    urls=["https://www.zhipin.com"],
    names=["__zp_stoken__"],
    include_values=False,
)

# 在 boss 命名空间常驻页执行同域只读 fetch
resp = await client.fetch(
    namespace="boss",
    session_key="default",
    url="https://www.zhipin.com/wapi/zpgeek/search/joblist.json?query=Python&city=101010100&page=1",
    mode="xhr",
    seed_url="https://www.zhipin.com/",
)
```

- 当 `boss-zhipin-bridge` 退出时，只需调用 `await client.refresh_tab(namespace="boss")`（可选）并关闭客户端连接，**绝不停止 `chrome-cdp-tunnel`**。
- 若触发 `WORKER_KICK_LOOP`（HTTP 503），用户在 Chrome 排查后可调用 `await client.reset_breaker(namespace="boss")`。

## 3. Gemini Web (`gemini-web-bridge`)：多标签页会话池 + 上传下载

将 `GeminiDriver` 的页面获取、DOM 交互、附件上传与文件下载委托给 `gemini` 命名空间（支持多 `session_key` 绑定、LRU 回收池与 `ScopedCdpDownloadSession` 双保险下载）：

```python
from app.suite.client.tunnel_client import TunnelClient

async with TunnelClient(
    base_url="http://127.0.0.1:19000",
    auto_start=True,
    tunnel_cwd="../chrome-cdp-tunnel",
) as client:
    await client.ensure_running()

    # 1. 为某个对话 thread_id 确保独立标签页
    await client.ensure_tab(
        namespace="gemini",
        session_key="thread-001",
        url="https://gemini.google.com/app",
        wait_selector="rich-textarea .ql-editor",
    )

    # 2. 执行高层交互：上传附件、填写提示词并点击发送/下载
    res = await client.interact(
        namespace="gemini",
        session_key="thread-001",
        actions=[
            {"type": "upload_files", "selector": "input[type='file']", "files": ["D:/docs/spec.pdf"]},
            {"type": "fill", "selector": "rich-textarea .ql-editor", "text": "请总结核心架构"},
            {"type": "press", "selector": "rich-textarea .ql-editor", "key": "Enter"},
        ],
    )

    # 3. 释放会话（默认重置回 /app 回收进空闲池复用，不关闭标签页）
    await client.release_tab(namespace="gemini", session_key="thread-001", close=False)
```

## 4. 统一调试与排障

无需分别登录三个服务查日志，统一通过底座调试面查看全景：

- REST：`GET http://127.0.0.1:19000/api/v1/debug`
- MCP：配置 `http://127.0.0.1:19000/mcp`，调用 `tunnel_debug_overview`、`tunnel_list_tabs`、`tunnel_refresh_namespace`、`tunnel_probe_origin`。
