# CDP 地址解析与脱敏摘要单测

from __future__ import annotations

from pathlib import Path

import pytest

from app.tunnel.engine.cdp import (
    parse_devtools_active_port,
    resolve_cdp_endpoint,
    summarize_cdp_target,
)


# 验证 DevToolsActivePort 正常解析与异常拦截
def test_parse_devtools_active_port(tmp_path: Path) -> None:
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("9222\n/devtools/browser/12345678-90ab-cdef\n", encoding="utf-8")
    ws = parse_devtools_active_port(port_file)
    assert ws == "ws://127.0.0.1:9222/devtools/browser/12345678-90ab-cdef"

    port_file.write_text("99999\n/devtools/browser/bad\n", encoding="utf-8")
    with pytest.raises(ValueError, match="超出范围"):
        parse_devtools_active_port(port_file)


# 验证 endpoint 与 active_port 双模式解析及目标摘要脱敏
def test_resolve_and_summarize(tmp_path: Path) -> None:
    assert resolve_cdp_endpoint("endpoint", "http://127.0.0.1:9222") == "http://127.0.0.1:9222"
    summary = summarize_cdp_target("ws://127.0.0.1:9222/devtools/browser/12345678-90ab-cdef-1111")
    assert summary is not None
    assert "123456...1111" in summary
    assert "90ab" not in summary
