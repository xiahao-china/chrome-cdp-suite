# 配置模型与本地安全防线单元测试（端口默认值、Bearer Token 校验、Host/Origin 防 DNS 重绑定）

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings, settings
from app.core.security import _matches_host, _matches_origin, is_valid_token
from app.tunnel.app import create_app


# 验证默认端口为 19000 且与 8765 / 8766 / 19222 不冲突
def test_default_port_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CDP_TUNNEL_PORT", raising=False)
    monkeypatch.delenv("PORT", raising=False)
    cfg = Settings(_env_file=None)
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 19000
    assert cfg.cdp_mode == "active_port"

    monkeypatch.setenv("CDP_TUNNEL_PORT", "19011")
    cfg2 = Settings(_env_file=None)
    assert cfg2.port == 19011


# 验证 Host/Origin 本机白名单严防 DNS 重绑定与跨站调用
def test_host_and_origin_whitelist() -> None:
    hosts = ["127.0.0.1:*", "localhost:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*"]

    assert _matches_host("127.0.0.1:19000", hosts) is True
    assert _matches_host("localhost:19000", hosts) is True
    assert _matches_host("evil.com:19000", hosts) is False
    assert _matches_host("127.0.0.1.evil.com:19000", hosts) is False

    assert _matches_origin(None, origins) is True
    assert _matches_origin("http://127.0.0.1:19000", origins) is True
    assert _matches_origin("https://evil.com", origins) is False


# 验证静态 Bearer Token 校验
def test_bearer_token_validation() -> None:
    assert is_valid_token(None, expected=None) is True
    assert is_valid_token(None, expected="secret-123") is False
    assert is_valid_token("Bearer wrong", expected="secret-123") is False
    assert is_valid_token("Bearer secret-123", expected="secret-123") is True


# 验证中间件拦截非法 Host/Origin 与未授权访问
async def test_middleware_rejects_evil_host_and_missing_token(
    fake_tunnel, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, _ = fake_tunnel
    monkeypatch.setattr(settings, "api_token", "top-secret-token")
    app = create_app(enable_services=True, engine_override=engine, cold_start_sleep_s=0.0)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19000") as client:
            # 非法 Host 返回 403
            r_evil = await client.get("/api/v1/health", headers={"Host": "evil.com:19000"})
            assert r_evil.status_code == 403

            # /api/v1/health 免鉴权放行
            r_health = await client.get("/api/v1/health")
            assert r_health.status_code == 200

            # /api/v1/debug 缺 Token 返回 401
            r_unauth = await client.get("/api/v1/debug")
            assert r_unauth.status_code == 401

            # 携带正确 Bearer Token 返回 200
            r_ok = await client.get(
                "/api/v1/debug",
                headers={"Authorization": "Bearer top-secret-token"},
            )
            assert r_ok.status_code == 200
