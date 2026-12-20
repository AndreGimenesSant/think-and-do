"""Anthropic Messages API SSE adapter (`anthropic:<model>`)."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx

from think_and_do.config import validate_base_url
from think_and_do.grammar import PIXELS
from think_and_do.protocol import ErrorCode
from think_and_do.providers.base import (
    CallTelemetry,
    PlanRequest,
    ProviderFailure,
    classify_error,
)
from think_and_do.providers.http_client import build_async_client, iter_sse_events, resolve_api_key

DEFAULT_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"


class AnthropicAdapter:
    supports_images = True
    requires_key = True
    coordinate_space = PIXELS

    def __init__(
        self,
        model: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        env: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        clean_model = model.strip()
        if not clean_model:
            raise ProviderFailure(
                "anthropic provider requires a model ID",
                code=ErrorCode.PROVIDER_MODEL_NOT_FOUND,
                recoverable=False,
            )
        self.model = clean_model
        self.name = f"anthropic:{clean_model}"
        self.base_url = validate_base_url(base_url, "providers.base_urls.anthropic")
        self._env = env
        self._transport = transport
        self.telemetry = CallTelemetry()

    async def stream_plan(self, req: PlanRequest) -> AsyncIterator[str]:
        self.telemetry = CallTelemetry()
        api_key = resolve_api_key(("ANTHROPIC_API_KEY",), env=self._env, provider_label=self.name)
        url = f"{self.base_url}/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

        convo: list[dict[str, Any]] = [
            {
                "role": "assistant" if entry.role == "assistant" else "user",
                "content": [{"type": "text", "text": entry.text}],
            }
            for entry in req.history
        ]
        if req.screenshots:
            img_blocks = [
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": base64.b64encode(s.jpeg).decode("ascii"),
                    },
                }
                for s in req.screenshots
            ]
            if convo and convo[-1]["role"] == "user":
                convo[-1]["content"] = img_blocks + convo[-1]["content"]
            else:
                convo.append({"role": "user", "content": img_blocks})

        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": req.output_token_limit,
            "stream": True,
            "messages": convo,
        }
        if req.system_prompt.strip():
            payload["system"] = req.system_prompt
        if req.sampling_temp is not None:
            payload["temperature"] = req.sampling_temp

        saw_stop = False
        async with build_async_client(self.base_url, transport=self._transport) as client:
            try:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    if resp.status_code >= 400:
                        raw_err = (await resp.aread()).decode("utf-8", errors="replace")
                        raise classify_error(
                            raw_err,
                            status_code=resp.status_code,
                            provider_label=self.name,
                            env=self._env,
                        )
                    async for event_name, data in iter_sse_events(resp):
                        if not data:
                            continue
                        try:
                            obj = json.loads(data)
                        except json.JSONDecodeError as exc:
                            raise ProviderFailure(
                                f"{self.name}: invalid SSE JSON: {exc}",
                                code=ErrorCode.PROVIDER_BAD_OUTPUT,
                                recoverable=True,
                                env=self._env,
                            ) from exc
                        etype = str(obj.get("type") or event_name or "")
                        if etype == "message_start":
                            usage = (obj.get("message") or {}).get("usage") or {}
                            if isinstance(usage.get("input_tokens"), int):
                                self.telemetry.prompt_tokens = usage["input_tokens"]
                        elif etype == "content_block_delta":
                            delta = obj.get("delta") or {}
                            if delta.get("type") == "text_delta":
                                txt = delta.get("text")
                                if isinstance(txt, str) and txt:
                                    self.telemetry.on_first_chunk()
                                    yield txt
                        elif etype == "message_delta":
                            usage = obj.get("usage") or {}
                            if isinstance(usage.get("output_tokens"), int):
                                self.telemetry.completion_tokens = usage["output_tokens"]
                        elif etype == "error":
                            err = obj.get("error") or {}
                            raise classify_error(
                                str(err.get("message") or err),
                                provider_label=self.name,
                                env=self._env,
                            )
                        elif etype == "message_stop":
                            saw_stop = True
                    if not saw_stop:
                        raise ProviderFailure(
                            f"{self.name}: stream closed before message_stop",
                            code=ErrorCode.PROVIDER_BAD_OUTPUT,
                            recoverable=True,
                            env=self._env,
                        )
                    self.telemetry.on_finish()
            except httpx.TimeoutException as exc:
                raise ProviderFailure(
                    f"{self.name}: request timed out ({exc})",
                    code=ErrorCode.PROVIDER_TIMEOUT,
                    recoverable=True,
                    env=self._env,
                ) from exc
            except httpx.RequestError as exc:
                raise ProviderFailure(
                    f"{self.name}: connection error ({exc})",
                    code=ErrorCode.PROVIDER_UNREACHABLE,
                    recoverable=True,
                    env=self._env,
                ) from exc


def create(
    model: str,
    config: Any = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AnthropicAdapter:
    base_url = DEFAULT_BASE_URL
    if config is not None and hasattr(config, "providers"):
        base_url = config.providers.base_urls.get("anthropic", DEFAULT_BASE_URL)
    return AnthropicAdapter(model, base_url=base_url, env=env, transport=transport)


__all__ = ["ANTHROPIC_VERSION", "DEFAULT_BASE_URL", "AnthropicAdapter", "create"]
