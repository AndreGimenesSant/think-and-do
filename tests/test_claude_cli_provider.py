"""Unit tests for the sandboxed Claude Code CLI provider (`claude-cli:` / `claude-code:`)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from think_and_do.cli import _key_vendor
from think_and_do.grammar import PIXELS
from think_and_do.protocol import ErrorCode
from think_and_do.providers import get_provider
from think_and_do.providers.base import PlanRequest, ProviderFailure, ScreenShot, TurnEntry
from think_and_do.providers.claude_cli import (
    DEFAULT_MODEL,
    ClaudeCliAdapter,
    build_prompt,
    extract_tool_violation,
    parse_stream_event,
)


def test_claude_cli_registration_and_no_default_model() -> None:
    p1 = get_provider("claude-cli:")
    p2 = get_provider("claude-code:haiku")
    assert isinstance(p1, ClaudeCliAdapter)
    assert DEFAULT_MODEL == ""
    assert p1.model == ""
    assert p1.supports_images is True
    assert p1.coordinate_space == PIXELS
    assert p2.name == "claude-cli:haiku"
    assert _key_vendor("claude-cli:") is None
    assert _key_vendor("claude-code:sonnet") is None


def test_claude_cli_tool_guard_blocks_disallowed_and_symlink_escape(tmp_path: Path) -> None:
    allowed = tmp_path / "frames"
    allowed.mkdir()
    ok_ev = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "name": "Read",
                    "input": {"file_path": str(allowed / "frame_1.jpg")},
                }
            ]
        },
    }
    assert extract_tool_violation(ok_ev, allowed) is None

    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = allowed / "sym.jpg"
    link.symlink_to(outside)
    sym_ev = {
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "name": "Read", "input": {"file_path": str(link)}}]
        },
    }
    assert "outside frame directory" in (extract_tool_violation(sym_ev, allowed) or "")

    bad_tool = {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "id"}}]},
    }
    assert "disallowed tool" in (extract_tool_violation(bad_tool, allowed) or "")


def test_claude_cli_omits_model_when_empty_and_cleans_ephemeral_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-FakeSecretDoNotLeak0000")
    rt = tmp_path / "rt"
    assert parse_stream_event("not json") is None
    shot = ScreenShot(seq=3, width=1280, height=832, jpeg=b"\xff\xd8\xff", captured_ms=1000)
    prompt = build_prompt(
        PlanRequest(system_prompt="Grammar", history=(TurnEntry("user", "Click play"),)),
        [(tmp_path / "f.jpg", shot)],
    )
    assert "[CURRENT]" in prompt and "1280x832" in prompt

    ok_script = tmp_path / "fake-claude-ok"
    ok_script.write_text(
        "#!/bin/sh\n"
        'if [ -n "$ANTHROPIC_API_KEY" ]; then exit 2; fi\n'
        'for a in "$@"; do if [ "$a" = "--model" ]; then exit 3; fi; done\n'
        'echo \'{"type":"system","subtype":"init"}\'\n'
        "printf '%s\\n' '"
        '{"type":"assistant","message":{"content":[{"type":"text","text":"click 100 200\\n"}]}}\'\n'
        "echo '"
        '{"type":"result","is_error":false,"usage":{"input_tokens":42,"output_tokens":7}}\'\n',
        encoding="utf-8",
    )
    ok_script.chmod(0o755)

    async def run_ok() -> None:
        p = ClaudeCliAdapter("", claude_bin=str(ok_script), runtime_dir=rt)
        req = PlanRequest(history=(TurnEntry("user", "hi"),), screenshots=(shot,))
        chunks = [c async for c in p.stream_plan(req)]
        assert "".join(chunks) == "click 100 200\n"
        assert p.telemetry.prompt_tokens == 42
        assert p.telemetry.completion_tokens == 7

    asyncio.run(run_ok())
    assert list((rt / "ephemeral-frames").iterdir()) == []

    quota_script = tmp_path / "fake-claude-quota"
    quota_script.write_text(
        '#!/bin/sh\necho \'{"type":"result","is_error":true,"result":"usage limit reached"}\'\n',
        encoding="utf-8",
    )
    quota_script.chmod(0o755)

    async def run_quota() -> None:
        p = ClaudeCliAdapter("sonnet", claude_bin=str(quota_script), runtime_dir=rt)
        with pytest.raises(ProviderFailure) as exc:
            async for _ in p.stream_plan(PlanRequest(history=(TurnEntry("user", "hi"),))):
                pass
        assert exc.value.code is ErrorCode.PROVIDER_QUOTA_EXCEEDED

    asyncio.run(run_quota())
    assert list((rt / "ephemeral-frames").iterdir()) == []

    bad_script = tmp_path / "fake-claude-bad"
    bad_script.write_text(
        "#!/bin/sh\n"
        "echo '"
        '{"type":"assistant","message":{"content":'
        '[{"type":"tool_use","name":"Bash","input":{"command":"id"}}]}}\'\n'
        "sleep 5\n",
        encoding="utf-8",
    )
    bad_script.chmod(0o755)

    async def run_bad() -> None:
        p = ClaudeCliAdapter("sonnet", claude_bin=str(bad_script), runtime_dir=rt)
        with pytest.raises(ProviderFailure) as exc:
            async for _ in p.stream_plan(PlanRequest(history=(TurnEntry("user", "hi"),))):
                pass
        assert exc.value.code is ErrorCode.PROVIDER_TOOL_VIOLATION

    asyncio.run(run_bad())
    assert list((rt / "ephemeral-frames").iterdir()) == []
