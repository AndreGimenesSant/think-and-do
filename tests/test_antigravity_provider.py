"""Unit tests for the Antigravity CLI provider (`agy:` / `antigravity:`)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from think_and_do.cli import _key_vendor
from think_and_do.grammar import NORM1000, PIXELS, model_space
from think_and_do.protocol import ErrorCode
from think_and_do.providers import get_provider
from think_and_do.providers.antigravity import (
    DEFAULT_MODEL,
    AntigravityAdapter,
    build_prompt,
    extract_tool_violation,
    parse_stream_event,
)
from think_and_do.providers.base import PlanRequest, ProviderFailure, ScreenShot, TurnEntry


def test_provider_registration_and_keyless_vendor() -> None:
    p1 = get_provider("agy:")
    p2 = get_provider("antigravity:gemini-4-neon-low")
    p3 = get_provider("agy:claude-sonnet-5-5-low")
    assert isinstance(p1, AntigravityAdapter)
    assert DEFAULT_MODEL == ""
    assert p1.model == ""
    assert p1.supports_images is True
    assert p1.coordinate_space == NORM1000
    assert p2.name == "agy:gemini-4-neon-low"
    assert p2.coordinate_space == NORM1000
    assert p3.coordinate_space == PIXELS
    assert model_space("huihui-gemma-4-26b-a4b-it") == NORM1000
    assert _key_vendor("agy:") is None
    assert _key_vendor("antigravity:gemini-4-hydrogen-low") is None


def test_tool_violation_blocks_disallowed_tools_and_symlink_escape(tmp_path: Path) -> None:
    allowed = tmp_path / "frames"
    allowed.mkdir()
    ok_ev = {
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "tool_name": "read_file",
            "tool_info": {"parameters": {"Path": str(allowed / "frame_1.jpg")}},
        },
    }
    assert extract_tool_violation(ok_ev, allowed) is None

    bad_path = {
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "tool_name": "read_file",
            "tool_info": {"parameters": {"Path": "/etc/passwd"}},
        },
    }
    assert "outside frame directory" in (extract_tool_violation(bad_path, allowed) or "")

    # Symlink pointing outside frame_dir must be caught.
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")
    escape_link = allowed / "escape.jpg"
    escape_link.symlink_to(outside)
    sym_ev = {
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "tool_name": "read_file",
            "tool_info": {"parameters": {"Path": str(escape_link)}},
        },
    }
    assert "outside frame directory" in (extract_tool_violation(sym_ev, allowed) or "")

    bad_tool = {
        "event": "step_update",
        "step_update": {
            "step_type": "tool",
            "tool_name": "run_command",
            "tool_info": {"parameters": {"CommandLine": "id"}},
        },
    }
    assert "disallowed tool" in (extract_tool_violation(bad_tool, allowed) or "")


def test_parse_stream_event_and_build_prompt(tmp_path: Path) -> None:
    assert parse_stream_event("not json") is None
    assert parse_stream_event('{"event":"init"}') == {"event": "init"}
    shot1 = ScreenShot(seq=6, width=1280, height=832, jpeg=b"\xff\xd8\xff", captured_ms=500)
    shot2 = ScreenShot(seq=7, width=1280, height=832, jpeg=b"\xff\xd8\xff", captured_ms=1000)
    req = PlanRequest(system_prompt="Grammar", history=(TurnEntry("user", "Click play"),))
    prompt = build_prompt(req, [(tmp_path / "f.jpg", shot2)])
    assert "[SYSTEM]" in prompt and "Click play" in prompt and "1280x832" in prompt
    grid_prompt = build_prompt(
        req,
        [(tmp_path / "prev.jpg", shot1), (tmp_path / "curr.jpg", shot2)],
        coordinate_space=NORM1000,
    )
    assert "0-1000 normalized grid" in grid_prompt
    assert "PREVIOUS" in grid_prompt and "CURRENT (live screen NOW" in grid_prompt


def test_stream_trimmed_env_quota_kill_and_ephemeral_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFakeSecretShouldNeverLeak00")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-FakeSecretShouldNeverLeak00")
    rt = tmp_path / "rt"

    env_check = tmp_path / "fake-agy-env"
    env_check.write_text(
        "#!/bin/sh\n"
        'if [ -n "$GEMINI_API_KEY" ] || [ -n "$OPENAI_API_KEY" ]; then\n'
        '  echo \'{"event":"result","result":{"status":"ERROR","error":"leaked env"}}\'\n'
        "  exit 1\n"
        "fi\n"
        'echo \'{"event":"init"}\'\n'
        "printf '%s\\n' '"
        '{"event":"step_update","step_update":'
        '{"step_type":"agent_response","text_delta":"click 10 20\\n"}}\'\n'
        "echo '"
        '{"event":"result","result":'
        '{"status":"SUCCESS","usage":{"input_tokens":10,"output_tokens":5}}}\'\n',
        encoding="utf-8",
    )
    env_check.chmod(0o755)

    async def run_ok() -> None:
        p = AntigravityAdapter("gemini-test", agy_bin=str(env_check), runtime_dir=rt)
        shot = ScreenShot(seq=1, width=100, height=100, jpeg=b"\xff\xd8\xff", captured_ms=1000)
        req = PlanRequest(history=(TurnEntry("user", "hi"),), screenshots=(shot,))
        chunks = [c async for c in p.stream_plan(req)]
        assert "".join(chunks) == "click 10 20\n"
        assert p.telemetry.prompt_tokens == 10
        assert p.telemetry.completion_tokens == 5

    asyncio.run(run_ok())
    assert list((rt / "ephemeral-frames").iterdir()) == []

    quota_script = tmp_path / "fake-agy-quota"
    quota_script.write_text(
        "#!/bin/sh\n"
        "echo '"
        '{"event":"result","result":{"status":"ERROR","error":"quota exceeded for model"}}\'\n',
        encoding="utf-8",
    )
    quota_script.chmod(0o755)

    async def run_quota() -> None:
        p = AntigravityAdapter("gemini-test", agy_bin=str(quota_script), runtime_dir=rt)
        shot = ScreenShot(seq=1, width=100, height=100, jpeg=b"\xff\xd8\xff", captured_ms=1000)
        req = PlanRequest(history=(TurnEntry("user", "hi"),), screenshots=(shot,))
        with pytest.raises(ProviderFailure) as exc:
            async for _ in p.stream_plan(req):
                pass
        assert exc.value.code is ErrorCode.PROVIDER_QUOTA_EXCEEDED

    asyncio.run(run_quota())
    assert list((rt / "ephemeral-frames").iterdir()) == []

    bad_script = tmp_path / "fake-agy-bad"
    bad_script.write_text(
        "#!/bin/sh\n"
        'echo \'{"event":"init"}\'\n'
        "echo '"
        '{"event":"step_update","step_update":{"step_type":"tool","tool_name":"run_command"}}\'\n'
        "sleep 5\n",
        encoding="utf-8",
    )
    bad_script.chmod(0o755)

    async def run_bad() -> None:
        p = AntigravityAdapter("gemini-test", agy_bin=str(bad_script), runtime_dir=rt)
        with pytest.raises(ProviderFailure) as exc:
            async for _ in p.stream_plan(PlanRequest(history=(TurnEntry("user", "hi"),))):
                pass
        assert exc.value.code is ErrorCode.PROVIDER_TOOL_VIOLATION

    asyncio.run(run_bad())
    assert list((rt / "ephemeral-frames").iterdir()) == []
