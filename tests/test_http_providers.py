"""Mock-HTTP tests for API/local providers, error classification, and `doctor --ping`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from think_and_do.config import load_config_from_mapping
from think_and_do.doctor import run_doctor_async
from think_and_do.protocol import ErrorCode
from think_and_do.providers import (
    PlanRequest,
    ProviderFailure,
    ScreenShot,
    TurnEntry,
    classify_error,
)
from think_and_do.providers.anthropic import AnthropicAdapter
from think_and_do.providers.gemini import GeminiAdapter, thinking_config_for_model
from think_and_do.providers.openai_compatible import OpenAICompatAdapter
from think_and_do.providers.openai_responses import OpenAIResponsesAdapter
from think_and_do.providers.openrouter import OpenRouterAdapter


class _SSEStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for c in self._chunks:
            yield c


def test_quota_exhausted_classified_before_rate_limit() -> None:
    q1 = classify_error("HTTP 402 Payment Required", status_code=402)
    assert q1.code is ErrorCode.PROVIDER_QUOTA_EXCEEDED
    assert q1.recoverable is False

    q2 = classify_error("You exceeded your current quota, check billing", status_code=429)
    assert q2.code is ErrorCode.PROVIDER_QUOTA_EXCEEDED

    rl = classify_error("Too many requests per minute, try again in 5s", status_code=429)
    assert rl.code is ErrorCode.PROVIDER_RATE_LIMITED
    assert rl.recoverable is True

    auth = classify_error("Invalid API key sk-fakeKey00001111222233", status_code=401)
    assert auth.code is ErrorCode.PROVIDER_AUTH_FAILED
    assert "sk-fakeKey" not in auth.message

    nf = classify_error("Model not found", status_code=404)
    assert nf.code is ErrorCode.PROVIDER_MODEL_NOT_FOUND


def test_gemini_headers_image_order_and_thinking_retry() -> None:
    assert thinking_config_for_model("gemini-2.5-flash") == {"thinkingBudget": 0}
    assert thinking_config_for_model("gemini-3.0-flash") == {"thinkingLevel": "minimal"}
    assert thinking_config_for_model("gemini-4-preview") == {"thinkingLevel": "low"}

    calls: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("x-goog-api-key") == "AIzaFakeKey"
        assert "AIzaFakeKey" not in str(req.url)
        body = json.loads(req.content)
        calls.append(body)
        if len(calls) == 1:
            assert "thinkingConfig" in body["generationConfig"]
            assert "inline_data" in body["contents"][-1]["parts"][0]
            return httpx.Response(400, json={"error": {"message": "thinkingConfig unsupported"}})
        assert "thinkingConfig" not in body["generationConfig"]
        sse = (
            'data: {"candidates":[{"content":{"parts":[{"text":"thought","thought":true},'
            '{"text":"click 10 20\\n"}]}}],'
            '"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":3}}\n\n'
        )
        return httpx.Response(200, stream=_SSEStream([sse.encode()]))

    async def run() -> str:
        p = GeminiAdapter(
            "gemini-2.5-flash",
            env={"GEMINI_API_KEY": "AIzaFakeKey"},
            transport=httpx.MockTransport(handler),
        )
        shot = ScreenShot(seq=1, width=100, height=100, jpeg=b"\xff\xd8\xff", captured_ms=1000)
        req = PlanRequest(history=(TurnEntry("user", "go"),), screenshots=(shot,))
        parts = [c async for c in p.stream_plan(req)]
        assert p.telemetry.prompt_tokens == 5 and p.telemetry.completion_tokens == 3
        return "".join(parts)

    assert asyncio.run(run()) == "click 10 20\n"
    assert len(calls) == 2


def test_openai_responses_anthropic_and_openrouter_sse() -> None:
    def openai_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer sk-fake"
        body = json.loads(req.content)
        assert body["store"] is False
        sse = (
            "event: response.output_text.delta\n"
            'data: {"type":"response.output_text.delta","delta":"ok"}\n\n'
            "event: response.completed\n"
            'data: {"type":"response.completed",'
            '"response":{"usage":{"input_tokens":8,"output_tokens":1}}}\n\n'
        )
        return httpx.Response(200, stream=_SSEStream([sse.encode()]))

    async def run_openai() -> str:
        p = OpenAIResponsesAdapter(
            "gpt-fake",
            env={"OPENAI_API_KEY": "sk-fake"},
            transport=httpx.MockTransport(openai_handler),
        )
        return "".join(
            [c async for c in p.stream_plan(PlanRequest(history=(TurnEntry("user", "hi"),)))]
        )

    assert asyncio.run(run_openai()) == "ok"

    def ant_handler_truncated(_req: httpx.Request) -> httpx.Response:
        sse = 'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}\n\n'
        return httpx.Response(200, stream=_SSEStream([sse.encode()]))

    async def run_ant_truncated() -> None:
        p = AnthropicAdapter(
            "claude-fake",
            env={"ANTHROPIC_API_KEY": "sk-ant-fake"},
            transport=httpx.MockTransport(ant_handler_truncated),
        )
        with pytest.raises(ProviderFailure, match="message_stop"):
            async for _ in p.stream_plan(PlanRequest(history=(TurnEntry("user", "hi"),))):
                pass

    asyncio.run(run_ant_truncated())

    def or_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-title"] == "Think and Do"
        body = json.loads(req.content)
        assert body["reasoning"] == {"enabled": False}
        sse = 'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, stream=_SSEStream([sse.encode()]))

    async def run_or() -> str:
        p = OpenRouterAdapter(
            "vendor/fake",
            env={"OPENROUTER_API_KEY": "sk-or-fake"},
            transport=httpx.MockTransport(or_handler),
        )
        return "".join(
            [c async for c in p.stream_plan(PlanRequest(history=(TurnEntry("user", "hi"),)))]
        )

    assert asyncio.run(run_or()) == "hi"


def test_ollama_think_toggle_and_loopback_doctor_ping() -> None:
    seen: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "vision-fake"}]})
        body = json.loads(req.content)
        seen.append(body)
        sse = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, stream=_SSEStream([sse.encode()]))

    async def run() -> None:
        p_off = OpenAICompatAdapter(
            "ollama",
            "vision-fake",
            base_url="http://127.0.0.1:11434/v1",
            transport=httpx.MockTransport(handler),
        )
        req_hi = PlanRequest(history=(TurnEntry("user", "hi"),))
        assert "".join([c async for c in p_off.stream_plan(req_hi)]) == "ok"
        assert seen[0]["think"] is False and seen[0]["reasoning_effort"] == "none"

        p_on = OpenAICompatAdapter(
            "ollama",
            "vision-fake",
            base_url="http://127.0.0.1:11434/v1",
            ollama_think=("vision-fake",),
            transport=httpx.MockTransport(handler),
        )
        assert "".join([c async for c in p_on.stream_plan(req_hi)]) == "ok"
        assert "think" not in seen[1]

        # doctor --ping on local Ollama
        cfg_ok = load_config_from_mapping({"provider": "ollama:vision-fake"}, env={})
        rep = await run_doctor_async(
            cfg_ok,
            ping=True,
            env={"XDG_RUNTIME_DIR": "/tmp"},
            transport=httpx.MockTransport(handler),
        )
        assert rep.ok is True and rep.ping is not None and rep.ping["snippet"] == "ok"

        # doctor --ping on missing key
        cfg_key = load_config_from_mapping({"provider": "openai:gpt-fake"}, env={})
        rep_key = await run_doctor_async(cfg_key, ping=True, env={"XDG_RUNTIME_DIR": "/tmp"})
        assert rep_key.ok is False and rep_key.ping["error_code"] == "provider_missing_key"

        # doctor --ping on unconfigured provider
        cfg_empty = load_config_from_mapping({"provider": ""}, env={})
        rep_empty = await run_doctor_async(cfg_empty, ping=True, env={"XDG_RUNTIME_DIR": "/tmp"})
        assert rep_empty.ok is False and rep_empty.ping["error_code"] == "provider_unconfigured"

    asyncio.run(run())
