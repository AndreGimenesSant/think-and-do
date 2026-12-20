"""Deterministic stub tests for the optional Codex CLI provider (no codex binary required)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from think_and_do.protocol import ErrorCode
from think_and_do.providers import get_provider
from think_and_do.providers.base import (
    IndexedDelta,
    PlanRequest,
    ProviderFailure,
    ScreenShot,
    TurnEntry,
)
from think_and_do.providers.codex import (
    DYNAMIC_TOOL_NAME,
    CodexCliAdapter,
    build_disabled_feature_args,
    build_disabled_mcp_args,
    extract_dynamic_tool_lines,
    verify_no_active_mcp,
)


def test_codex_feature_and_mcp_fail_closed_helpers() -> None:
    with pytest.raises(ProviderFailure) as exc:
        build_disabled_feature_args("browser enabled\nweb_search enabled\n")
    assert exc.value.code is ErrorCode.PROVIDER_TOOL_VIOLATION

    args = build_disabled_feature_args("shell_tool enabled\nweb_search enabled\ncustom_safe off\n")
    assert "--disable" in args and "shell_tool" in args and "web_search" in args
    assert "custom_safe" not in args

    mcp_args = build_disabled_mcp_args('[{"name":"fs"},{"name":"github"}]')
    assert mcp_args == [
        "-c",
        "mcp_servers.fs.enabled=false",
        "-c",
        "mcp_servers.github.enabled=false",
    ]

    verify_no_active_mcp({"data": [{"name": "fs", "enabled": False, "tools": []}]})
    with pytest.raises(ProviderFailure):
        verify_no_active_mcp({"data": [{"name": "fs", "enabled": True, "tools": ["read"]}]})

    assert extract_dynamic_tool_lines(
        {"tool": DYNAMIC_TOOL_NAME, "arguments": {"lines": ["click 10 20"]}}
    ) == ["click 10 20"]
    with pytest.raises(ProviderFailure) as exc2:
        extract_dynamic_tool_lines({"tool": "shell_exec", "arguments": {"cmd": "id"}})
    assert exc2.value.code is ErrorCode.PROVIDER_TOOL_VIOLATION


def test_codex_stub_stdio_jsonrpc_stream_and_mcp_verification(tmp_path: Path) -> None:
    p_reg = get_provider("chatgpt:")
    assert isinstance(p_reg, CodexCliAdapter)

    stub = tmp_path / "fake-codex"
    stub_body = """#!/usr/bin/env python3
import json, sys
if sys.argv[1:3] == ['features', 'list']:
    print('shell_tool enabled\\nbrowser_tool enabled\\n')
    sys.exit(0)
if sys.argv[1:4] == ['mcp', 'list', '--json']:
    print('[{"name":"demo"}]')
    sys.exit(0)
for line in sys.stdin:
    msg = json.loads(line)
    m = msg.get('method')
    if m == 'initialize':
        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {}}), flush=True)
    elif m == 'mcpServerStatus/list':
        res = {'data': [{'name': 'demo', 'enabled': False, 'tools': []}]}
        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': res}), flush=True)
    elif m == 'turn/start':
        p1 = {
            'callId': 'c1',
            'tool': 'emit_commands',
            'arguments': {'lines': ['click 10 20', 'done "ok"']},
        }
        p2 = {'callId': 'c1', 'tool': 'emit_commands', 'arguments': {'lines': ['click 10 20']}}
        print(json.dumps({'jsonrpc': '2.0', 'method': 'item/toolCall', 'params': p1}), flush=True)
        print(json.dumps({'jsonrpc': '2.0', 'method': 'item/toolCall', 'params': p2}), flush=True)
        print(json.dumps({'jsonrpc': '2.0', 'method': 'turn/completed', 'params': {}}), flush=True)
        sys.exit(0)
"""
    stub.write_text(stub_body, encoding="utf-8")
    stub.chmod(0o755)
    rt = tmp_path / "rt"

    async def run() -> list[IndexedDelta]:
        p = CodexCliAdapter("test-model", codex_bin=str(stub), runtime_dir=rt)
        shot = ScreenShot(seq=1, width=100, height=100, jpeg=b"\xff\xd8\xff", captured_ms=1000)
        req = PlanRequest(history=(TurnEntry("user", "hi"),), screenshots=(shot,))
        return [d async for d in p.stream_plan(req) if isinstance(d, IndexedDelta)]

    deltas = asyncio.run(run())
    assert len(deltas) == 1
    assert isinstance(deltas[0], IndexedDelta)
    assert deltas[0].offset == 0
    assert "click 10 20" in deltas[0].text
    assert list((rt / "ephemeral-frames").iterdir()) == []
