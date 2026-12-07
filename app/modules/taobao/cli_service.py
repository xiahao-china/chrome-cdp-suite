# 淘宝能力内置服务层：封装编译后零依赖的 taobao_cli（bin/taobao.js），
# 通过共享隧道 http://127.0.0.1:19000/compat/taobao 在真实 Chrome 上下文安全执行淘宝查询，
# 支持 PyInstaller sys._MEIPASS 打包定位与本地源码目录回退。

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.client.tunnel_client import TunnelClient, TunnelClientError


# 解析内置 taobao_cli 目录路径（优先 PyInstaller _MEIPASS，再查 exe 同级及项目根目录）
def resolve_taobao_cli_dir() -> Path:
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "taobao_cli")
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "taobao_cli")
    candidates.append(Path(__file__).resolve().parents[3] / "taobao_cli")
    for p in candidates:
        if (p / "bin" / "taobao.js").is_file():
            return p
    return candidates[-1]


# 通过共享隧道 /compat/taobao 驱动内置 Node ESM taobao_cli 的服务类
class TaobaoCliService:
    # 注入共享隧道地址、可选客户端、Node 可执行路径、taobao_cli 目录与运行时目录
    def __init__(
        self,
        *,
        tunnel_url: str = "http://127.0.0.1:19000",
        tunnel_client: TunnelClient | None = None,
        cli_dir: Path | None = None,
        runtime_dir: Path | None = None,
        node_bin: str | None = None,
        timeout_s: float = 90.0,
    ) -> None:
        self.tunnel_url = tunnel_url.rstrip("/")
        self.tunnel_client = tunnel_client
        self.cli_dir = cli_dir or resolve_taobao_cli_dir()
        self.runtime_dir = (runtime_dir or (Path("data") / "taobao_runtime")).resolve()
        self.node_bin = node_bin or shutil.which("node") or "node"
        self.timeout_s = timeout_s

    @property
    def cli_entry(self) -> Path:
        return self.cli_dir / "bin" / "taobao.js"

    def is_cli_available(self) -> bool:
        has_node = bool(shutil.which(self.node_bin) or Path(self.node_bin).is_file())
        return self.cli_entry.is_file() and has_node

    # 查询底层 19000 /compat/taobao/health 状态并附带 CLI 就绪度
    async def health(self) -> dict[str, Any]:
        compat_health: dict[str, Any] = {}
        if self.tunnel_client is not None:
            try:
                compat_health = await self.tunnel_client._request("GET", "/compat/taobao/health")
            except TunnelClientError as exc:
                compat_health = {"ok": False, "error": str(exc)}
        return {
            "ok": bool(compat_health.get("ok", False)) and self.cli_entry.is_file(),
            "cli_ready": self.cli_entry.is_file(),
            "node_found": bool(shutil.which(self.node_bin) or Path(self.node_bin).is_file()),
            "compat_url": f"{self.tunnel_url}/compat/taobao",
            "compat": compat_health,
        }

    # 以子进程执行 node taobao.js <args> 并解析 JSON envelope
    async def run_cli(self, *args: str, timeout_s: float | None = None) -> dict[str, Any]:
        if not self.cli_entry.is_file():
            raise HTTPException(
                status_code=503,
                detail=f"内置 taobao_cli 缺失: {self.cli_entry}",
            )
        if not (shutil.which(self.node_bin) or Path(self.node_bin).is_file()):
            raise HTTPException(
                status_code=503,
                detail="未在系统 PATH 中找到 Node.js (>=22)，请安装 Node.js 后使用淘宝能力。",
            )

        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["TAOBAO_CDP_URL"] = f"{self.tunnel_url}/compat/taobao"
        env["TAOBAO_TRANSPORT"] = "cdp"

        cmd = [
            self.node_bin,
            str(self.cli_entry),
            *args,
            "--runtime-dir",
            str(self.runtime_dir),
        ]
        extra_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            extra_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            extra_kwargs["startupinfo"] = si

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self.cli_dir),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **extra_kwargs,
        )
        eff_timeout = timeout_s or self.timeout_s
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=eff_timeout)
        except TimeoutError as exc:
            with suppress(ProcessLookupError):
                proc.kill()
            raise HTTPException(
                status_code=504,
                detail=f"taobao_cli 执行超时（{eff_timeout}s）: {' '.join(args)}",
            ) from exc

        out_text = stdout_b.decode("utf-8", errors="replace").strip()
        err_text = stderr_b.decode("utf-8", errors="replace").strip()
        payload: dict[str, Any] | None = None
        if out_text:
            with suppress(Exception):
                payload = json.loads(out_text)

        if proc.returncode != 0:
            detail_msg = (
                payload.get("error")
                if isinstance(payload, dict) and payload.get("error")
                else (err_text or out_text or f"exit code {proc.returncode}")
            )
            raise HTTPException(status_code=502, detail=detail_msg)

        if payload is None:
            raise HTTPException(
                status_code=502,
                detail=f"taobao_cli 未返回有效 JSON: {out_text[:300] or err_text[:300]}",
            )
        return payload

    async def search(
        self,
        *,
        keyword: str,
        limit: int = 20,
        page: int = 1,
        sort: str = "default",
    ) -> dict[str, Any]:
        return await self.run_cli(
            "search",
            keyword,
            "--limit",
            str(limit),
            "--page",
            str(page),
            "--sort",
            sort,
        )

    async def specs(self, item_id: str) -> dict[str, Any]:
        return await self.run_cli("specs", item_id)

    async def detail(
        self,
        *,
        item_id: str,
        spec_id: str | None = None,
        labels: list[str] | None = None,
        use_default: bool = True,
        reviews: bool = False,
    ) -> dict[str, Any]:
        cli_args = ["detail", item_id]
        if spec_id:
            cli_args.extend(["--spec-id", spec_id])
        elif labels:
            cli_args.extend(["--labels", json.dumps(labels, ensure_ascii=False)])
        elif use_default:
            cli_args.append("--default")
        if reviews:
            cli_args.append("--reviews")
        return await self.run_cli(*cli_args)

    async def shop_search(
        self,
        *,
        shop_ref: str,
        keyword: str,
        page: int = 1,
        pages: int = 1,
    ) -> dict[str, Any]:
        return await self.run_cli(
            "shop-search",
            keyword,
            shop_ref,
            "--page",
            str(page),
            "--pages",
            str(pages),
        )

    async def orders(self, *, page: int = 1, pages: int = 1, tab: str = "all") -> dict[str, Any]:
        return await self.run_cli(
            "orders",
            "--page",
            str(page),
            "--pages",
            str(pages),
            "--tab",
            tab,
        )

    async def cart_list(self) -> dict[str, Any]:
        return await self.run_cli("cart-list")

    async def cart_add(
        self, *, item_id: str, sku_id: str | None = None, quantity: int = 1
    ) -> dict[str, Any]:
        cli_args = ["cart-add", item_id, "--quantity", str(quantity)]
        if sku_id:
            cli_args.extend(["--sku-id", sku_id])
        return await self.run_cli(*cli_args)

    async def cart_remove(self, cart_id: str) -> dict[str, Any]:
        return await self.run_cli("cart-remove", cart_id)
