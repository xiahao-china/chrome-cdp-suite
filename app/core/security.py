# 本地服务安全：静态 API Token + 严格本机 Host/Origin 白名单防 DNS 重绑定。
# 威胁模型：隧道底座仅监听 127.0.0.1:19000，唯一持锁日常 Chrome CDP 连接，
# 必须严防任意网页通过 DNS 重绑定或跨站请求操控用户已登录标签页：
# 1. LocalOnlyMiddleware：通过 urlparse 严格解析 Host 与 Origin，强制限定环回地址与白名单端口
# 2. 静态 Bearer Token：当 settings.api_token 非空时，除健康探活外，REST 与 /mcp 均校验
#    Authorization: Bearer <token>（使用 secrets.compare_digest 防时序攻击）
# 3. MCP Streamable HTTP 额外启用 TransportSecuritySettings DNS 重绑定防护

from __future__ import annotations

import json
import secrets
from urllib.parse import urlparse

from fastapi import Header, HTTPException
from mcp.server.transport_security import TransportSecuritySettings

from app.core.config import settings

# 允许访问本地隧道服务的环回主机名集合
_LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


# 从 Authorization 请求头中提取 Bearer Token 原文
def _extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


# 校验 Authorization: Bearer <token>；expected 为空时放行
def is_valid_token(authorization: str | None, expected: str | None = None) -> bool:
    target = settings.api_token if expected is None else expected
    if not target:
        return True
    provided = _extract_bearer_token(authorization)
    if provided is None:
        return False
    # 常量时间比对，避免侧信道枚举 Token
    return secrets.compare_digest(provided, target)


# FastAPI 鉴权依赖：settings.api_token 非空时校验 Bearer Token，失败返回 401
def verify_token(authorization: str | None = Header(default=None)) -> None:
    if not settings.api_token:
        return
    if not is_valid_token(authorization, settings.api_token):
        raise HTTPException(
            status_code=401,
            detail="无效或缺失 Bearer Token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# 严格解析 Host 头为 (hostname, port)，拒绝含路径、凭据或非法端口的值
def _parse_host_value(value: str) -> tuple[str, int | None] | None:
    raw = value.strip()
    if not raw or any(ch in raw for ch in ("/", "\\", "@", " ", "\t", "\r", "\n")):
        return None
    try:
        parsed = urlparse(f"http://{raw}")
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
        or not parsed.hostname
    ):
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    return parsed.hostname.lower(), port


# 严格解析 Origin 头为 (scheme, hostname, port)，仅允许 http/https 且不含路径参数
def _parse_origin_value(value: str) -> tuple[str, str, int | None] | None:
    raw = value.strip()
    if not raw or any(ch in raw for ch in ("\\", " ", "\t", "\r", "\n")):
        return None
    try:
        parsed = urlparse(raw)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme not in ("http", "https")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
        or not parsed.hostname
    ):
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    return parsed.scheme.lower(), parsed.hostname.lower(), port


# 解析白名单 Host 规则（支持末尾 :* 通配任意端口）
def _parse_host_pattern(pattern: str) -> tuple[str, int | None, bool] | None:
    raw = pattern.strip().lower()
    if not raw:
        return None
    wildcard_port = raw.endswith(":*")
    base = raw[:-2] if wildcard_port else raw
    parsed = _parse_host_value(base)
    if parsed is None:
        return None
    hostname, port = parsed
    return hostname, port, wildcard_port


# 解析白名单 Origin 规则（支持末尾 :* 通配任意端口）
def _parse_origin_pattern(pattern: str) -> tuple[str, str, int | None, bool] | None:
    raw = pattern.strip().lower()
    if not raw:
        return None
    wildcard_port = raw.endswith(":*")
    base = raw[:-2] if wildcard_port else raw
    parsed = _parse_origin_value(base)
    if parsed is None:
        return None
    scheme, hostname, port = parsed
    return scheme, hostname, port, wildcard_port


# 判断请求 Host 是否为本机环回地址且命中白名单
def _matches_host(host: str | None, patterns: list[str]) -> bool:
    if not host:
        return False
    parsed = _parse_host_value(host)
    if parsed is None:
        return False
    hostname, port = parsed
    if hostname not in _LOCAL_HOSTNAMES:
        return False
    for pat in patterns:
        parsed_pat = _parse_host_pattern(pat)
        if parsed_pat is None:
            continue
        pat_host, pat_port, wildcard_port = parsed_pat
        if hostname != pat_host:
            continue
        if wildcard_port or port == pat_port:
            return True
    return False


# 判断请求 Origin 是否允许访问（无 Origin 头时放行非浏览器本机客户端）
def _matches_origin(origin: str | None, patterns: list[str]) -> bool:
    if origin is None:
        return True
    parsed = _parse_origin_value(origin)
    if parsed is None:
        return False
    scheme, hostname, port = parsed
    if hostname not in _LOCAL_HOSTNAMES:
        return False
    for pat in patterns:
        parsed_pat = _parse_origin_pattern(pat)
        if parsed_pat is None:
            continue
        pat_scheme, pat_host, pat_port, wildcard_port = parsed_pat
        if scheme != pat_scheme or hostname != pat_host:
            continue
        if wildcard_port or port == pat_port:
            return True
    return False


# 从 ASGI scope.headers 中按小写名称读取请求头
def _get_header(scope: dict, name: bytes) -> str | None:
    for key, val in scope.get("headers") or ():
        if key.lower() == name:
            return val.decode("latin-1")
    return None


# 直接通过 ASGI send 返回 UTF-8 JSON 错误响应
async def _send_json_error(
    send,
    status: int,
    detail: str,
    headers: list[tuple[bytes, bytes]] | tuple[tuple[bytes, bytes], ...] = (),
):
    body = json.dumps({"detail": detail}, ensure_ascii=False).encode("utf-8")
    resp_headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
        *headers,
    ]
    await send({"type": "http.response.start", "status": status, "headers": resp_headers})
    await send({"type": "http.response.body", "body": body})


# ASGI 中间件：统一为 /mcp 提供与 /api/v1 一致的 Bearer Token 校验
class BearerAuthASGIMiddleware:
    # 保存被包裹的下游 ASGI 应用
    def __init__(self, app) -> None:
        self.app = app

    # 拦截 HTTP/WebSocket 请求并校验 Bearer Token，未通过时返回 401 或关闭连接
    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] in ("http", "websocket") and settings.api_token:
            auth = _get_header(scope, b"authorization")
            if not is_valid_token(auth, settings.api_token):
                if scope["type"] == "http":
                    await _send_json_error(
                        send,
                        401,
                        "无效或缺失 Bearer Token",
                        headers=[(b"www-authenticate", b"Bearer")],
                    )
                else:
                    await send({"type": "websocket.close", "code": 4401})
                return
        await self.app(scope, receive, send)


# ASGI 中间件：校验 Host 与 Origin 白名单，防御 DNS 重绑定与跨站调用
class LocalOnlyMiddleware:
    # 保存被包裹的下游 ASGI 应用
    def __init__(self, app) -> None:
        self.app = app

    # 拦截 HTTP/WebSocket 请求并校验 Host/Origin，未通过时返回 403 或关闭连接
    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] in ("http", "websocket"):
            host = _get_header(scope, b"host")
            origin = _get_header(scope, b"origin")
            host_ok = _matches_host(host, settings.allowed_hosts)
            origin_ok = _matches_origin(origin, settings.allowed_origins)
            if not host_ok or not origin_ok:
                if scope["type"] == "http":
                    await _send_json_error(send, 403, "拒绝非本机白名单 Host/Origin 请求")
                else:
                    await send({"type": "websocket.close", "code": 4403})
                return
        await self.app(scope, receive, send)


# 生成 MCP Streamable HTTP 使用的 DNS 重绑定防护配置
def mcp_transport_security() -> TransportSecuritySettings:
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
    )
