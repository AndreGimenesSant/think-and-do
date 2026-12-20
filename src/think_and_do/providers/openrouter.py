"""OpenRouter Chat Completions SSE adapter (`openrouter:<model>`)."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx

from think_and_do.config import validate_base_url
from think_and_do.grammar import model_space
from think_and_do.protocol import ErrorCode
from think_and_do.providers.base import (
    CallTelemetry,
    PlanRequest,
    ProviderFailure,
    classify_error,
)
from think_and_do.providers.http_client import build_async_client, iter_sse_events, resolve_api_key

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"


def build_chat_messages(req: PlanRequest) -> list[dict[str, Any]]:
    payload: list[dict[str, Any]] = []
    if req.system_prompt.strip():
        payload.append({"role": "system", "content": req.system_prompt})
    for entry in req.history:
        if entry.text:
            payload.append({"role": entry.role, "content": entry.text})
    if req.screenshots:
        parts: list[dict[str, Any]] = [
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:image/jpeg;base64,{base64.b64encode(s.jpeg).decode('ascii')}"
                },
            }
            for s in req.screenshots
        ]
        if payload and payload[-1]["role"] == "user":
            text = payload[-1]["content"]
            payload[-1]["content"] = parts + [{"type": "text", "text": text}]
        else:
            payload.append({"role": "user", "content": parts})
    return payload


class OpenRouterAdapter:
    supports_images = True
    requires_key = True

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
                "openrouter provider requires a model ID",
                code=ErrorCode.PROVIDER_MODEL_NOT_FOUND,
                recoverable=False,
            )
        self.model = clean_model
        self.name = f"openrouter:{clean_model}"
        self.coordinate_space = model_space(clean_model)
        self.base_url = validate_base_url(base_url, "providers.base_urls.openrouter")
        self._env = env
        self._transport = transport
        self.telemetry = CallTelemetry()

    async def stream_plan(self, req: PlanRequest) -> AsyncIterator[str]:
        self.telemetry = CallTelemetry()
        api_key = resolve_api_key(("OPENROUTER_API_KEY",), env=self._env, provider_label=self.name)
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "x-title": "Think and Do",
            "content-type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": build_chat_messages(req),
            "max_tokens": req.output_token_limit,
            "stream": True,
            "stream_options": {"include_usage": True},
            "reasoning": {"enabled": False},
            "usage": {"include": True},
        }
        if req.sampling_temp is not None:
            payload["temperature"] = req.sampling_temp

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
                    async for _ev, data in iter_sse_events(resp):
                        if not data or data == "[DONE]":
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
                        if isinstance(obj.get("error"), dict):
                            err = obj["error"]
                            code = err.get("code") if isinstance(err.get("code"), int) else None
                            raise classify_error(
                                str(err.get("message") or err),
                                status_code=code,
                                provider_label=self.name,
                                env=self._env,
                            )
                        usage = obj.get("usage") or {}
                        if isinstance(usage.get("prompt_tokens"), int):
                            self.telemetry.prompt_tokens = usage["prompt_tokens"]
                        if isinstance(usage.get("completion_tokens"), int):
                            self.telemetry.completion_tokens = usage["completion_tokens"]
                        for choice in obj.get("choices") or ():
                            delta = (choice or {}).get("delta") or {}
                            txt = delta.get("content")
                            if isinstance(txt, str) and txt:
                                self.telemetry.on_first_chunk()
                                yield txt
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
) -> OpenRouterAdapter:
    base_url = DEFAULT_BASE_URL
    if config is not None and hasattr(config, "providers"):
        base_url = config.providers.base_urls.get("openrouter", DEFAULT_BASE_URL)
    return OpenRouterAdapter(model, base_url=base_url, env=env, transport=transport)


__all__ = ["DEFAULT_BASE_URL", "OpenRouterAdapter", "build_chat_messages", "create"]
