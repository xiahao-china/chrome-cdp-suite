# 全局配置：基于 pydantic-settings 强校验，支持 .env 与环境变量覆盖。
# 核心职责：
# - 隧道监听：默认 127.0.0.1:19000（CDP_TUNNEL_PORT），与 8765 / 8766 / 19222 彻底隔离
# - CDP 接入：默认 active_port 附着日常 Chrome（DevToolsActivePort），兼容 endpoint 模式
# - 三大命名空间策略参数：gemini（多标签页 LRU 池）、taobao（双节奏冷却+40次/50分钟换血）、
#   boss（慢节奏冷却+35次/45分钟换血+防踢循环熔断）
# - 本机安全：API_TOKEN 静态 Bearer 校验 + 本机 Host/Origin 白名单防 DNS 重绑定

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# 隧道底座全局配置模型
class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # 服务监听配置（默认 127.0.0.1:19000，避免与 8765 / 8766 / 19222 冲突）
    host: str = Field(
        default="127.0.0.1",
        validation_alias=AliasChoices("CDP_TUNNEL_HOST", "HOST"),
    )
    port: int = Field(
        default=19000,
        ge=1,
        le=65535,
        validation_alias=AliasChoices("CDP_TUNNEL_PORT", "PORT"),
    )

    # Chrome CDP 接入配置
    cdp_mode: Literal["endpoint", "active_port"] = Field(
        default="active_port",
        validation_alias=AliasChoices("CDP_TUNNEL_CDP_MODE", "CDP_MODE"),
    )
    cdp_endpoint: str = Field(
        default="http://127.0.0.1:9222",
        validation_alias=AliasChoices("CDP_TUNNEL_CDP_ENDPOINT", "CDP_ENDPOINT"),
    )
    chrome_user_data_dir: str | None = Field(
        default=None,
        validation_alias=AliasChoices("CDP_TUNNEL_CHROME_USER_DATA_DIR", "CHROME_USER_DATA_DIR"),
    )
    cdp_connect_timeout_ms: float = Field(
        default=180000.0,
        ge=3000.0,
        le=600000.0,
        validation_alias=AliasChoices(
            "CDP_CONNECT_TIMEOUT_MS",
        ),
    )
    cdp_reconnect_timeout_ms: float = Field(
        default=60000.0,
        ge=3000.0,
        le=300000.0,
        validation_alias=AliasChoices(
            "CDP_RECONNECT_TIMEOUT_MS",
        ),
    )
    nav_timeout_ms: int = Field(
        default=30000,
        ge=3000,
        le=120000,
        validation_alias=AliasChoices("CDP_TUNNEL_NAV_TIMEOUT_MS", "NAV_TIMEOUT_MS"),
    )
    dedicated_window_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("CDP_TUNNEL_DEDICATED_WINDOW", "DEDICATED_WINDOW"),
    )
    ui_bring_to_front: bool = Field(
        default=False,
        validation_alias=AliasChoices("CDP_TUNNEL_UI_BRING_TO_FRONT", "UI_BRING_TO_FRONT"),
    )
    # 是否允许通过 CDP Browser.setDownloadBehavior 临时接管下载（默认关闭，避免触发 Chromium
    # DevToolsDownloadManagerDelegate 接管导致日常 Chrome 无法打开下载项或“在文件夹中显示”卡死）
    allow_cdp_download_override: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "CDP_TUNNEL_ALLOW_CDP_DOWNLOAD_OVERRIDE",
            "ALLOW_CDP_DOWNLOAD_OVERRIDE",
        ),
    )

    # ── 淘宝命名空间（taobao）限速与换血配置 ──
    taobao_pace_min: float = Field(default=4.0, ge=0.0)
    taobao_pace_jitter: float = Field(default=3.5, ge=0.0)
    taobao_pace_min_sensitive: float = Field(default=6.0, ge=0.0)
    taobao_pace_jitter_sensitive: float = Field(default=4.0, ge=0.0)
    taobao_cooldown_min_reqs: int = Field(default=6, ge=0)
    taobao_cooldown_max_reqs: int = Field(default=8, ge=0)
    taobao_cooldown_min_s: float = Field(default=20.0, ge=0.0)
    taobao_cooldown_max_s: float = Field(default=35.0, ge=0.0)
    taobao_worker_max_requests: int = Field(default=40, ge=1)
    taobao_worker_max_age_s: float = Field(default=3000.0, gt=0.0)
    taobao_max_tabs: int = Field(default=6, ge=1, le=20)

    # ── BOSS 直聘命名空间（boss）限速、换血与防踢熔断配置 ──
    boss_home_url: str = Field(default="https://www.zhipin.com/")
    boss_pace_min: float = Field(default=3.5, ge=0.0)
    boss_pace_max: float = Field(default=6.5, ge=0.0)
    boss_detail_pace_min: float = Field(default=8.0, ge=0.0)
    boss_detail_pace_max: float = Field(default=14.0, ge=0.0)
    boss_cooldown_min_reqs: int = Field(default=10, ge=0)
    boss_cooldown_max_reqs: int = Field(default=12, ge=0)
    boss_cooldown_min_s: float = Field(default=15.0, ge=0.0)
    boss_cooldown_max_s: float = Field(default=25.0, ge=0.0)
    boss_worker_max_requests: int = Field(default=35, ge=1)
    boss_worker_max_age_minutes: float = Field(default=45.0, gt=0.0)
    boss_max_unexpected_kicks: int = Field(default=2, ge=1, le=10)
    boss_kick_window_seconds: float = Field(default=180.0, gt=0.0)

    # ── Gemini 命名空间（gemini）多标签页会话池与任务队列配置 ──
    gemini_url: str = Field(default="https://gemini.google.com/app")
    gemini_max_active_tabs: int = Field(default=4, ge=1, le=20)
    gemini_max_idle_pool: int = Field(default=3, ge=0, le=10)
    gemini_db_path: str = Field(default="data/gemini.db")
    gemini_default_model_tier: str = Field(default="thinking")
    gemini_max_concurrent_tasks: int = Field(default=1, ge=1, le=8)
    gemini_poll_interval: float = Field(default=2.0, gt=0.2)
    gemini_task_timeout: float = Field(default=600.0, gt=5.0)
    gemini_task_mode_timeout: float = Field(default=1800.0, gt=10.0)
    gemini_idle_session_minutes: float = Field(default=30.0, gt=1.0)
    allowed_attachment_dirs: list[str] = []

    # ── 三合一能力中枢（Suite Hub）监听与模块配置 ──
    suite_host: str = Field(
        default="127.0.0.1",
        validation_alias=AliasChoices("CDP_SUITE_HOST", "SUITE_HOST"),
    )
    suite_port: int = Field(
        default=19100,
        ge=1,
        le=65535,
        validation_alias=AliasChoices("CDP_SUITE_PORT", "SUITE_PORT"),
    )
    boss_request_timeout_ms: int = Field(default=20000, ge=3000, le=120000)

    # 返回供客户端直连共享隧道底座的基础 URL
    @property
    def tunnel_base_url(self) -> str:
        host = (
            "127.0.0.1"
            if self.host in ("0.0.0.0", "")
            else ("::1" if self.host == "::" else self.host)
        )
        return f"http://{host}:{self.port}"

    # Gemini 模块向后兼容属性别名
    @property
    def db_path(self) -> str:
        return self.gemini_db_path

    # 向后兼容别名：返回 Gemini 默认模型档位
    @property
    def default_model_tier(self) -> str:
        return self.gemini_default_model_tier

    # 向后兼容别名：返回 Gemini 最大并发任务数
    @property
    def max_concurrent_tasks(self) -> int:
        return self.gemini_max_concurrent_tasks

    # 向后兼容别名：返回 Gemini 轮询间隔秒数
    @property
    def poll_interval(self) -> float:
        return self.gemini_poll_interval

    # 向后兼容别名：返回 Gemini 普通任务超时秒数
    @property
    def task_timeout(self) -> float:
        return self.gemini_task_timeout

    # 向后兼容别名：返回 Gemini 任务模式超时秒数
    @property
    def task_mode_timeout(self) -> float:
        return self.gemini_task_mode_timeout

    # 向后兼容别名：返回 Gemini 闲置会话清理分钟数
    @property
    def idle_session_minutes(self) -> float:
        return self.gemini_idle_session_minutes

    # 运行时数据目录与允许下载落盘根目录
    data_dir: str = Field(
        default="data",
        validation_alias=AliasChoices("CDP_TUNNEL_DATA_DIR", "DATA_DIR"),
    )
    download_dir: str | None = Field(
        default=None,
        validation_alias=AliasChoices("CDP_TUNNEL_DOWNLOAD_DIR", "DOWNLOAD_DIR"),
    )
    debug_log_capacity: int = Field(default=200, ge=20, le=2000)

    # 本机安全配置：api_token 留空时不强制 Bearer 校验，仅靠本机 Host/Origin 白名单防护
    api_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices("CDP_TUNNEL_API_TOKEN", "API_TOKEN"),
    )
    allowed_hosts: list[str] = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    allowed_origins: list[str] = [
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
    ]

    # 返回解析后的本地数据目录 Path 对象
    @property
    def data_path(self) -> Path:
        return Path(self.data_dir)

    # 返回解析后的默认下载目录 Path 对象
    @property
    def download_path(self) -> Path:
        if self.download_dir:
            return Path(self.download_dir)
        return self.data_path / "downloads"


# 进程内共享的全局配置单例
settings = Settings()
