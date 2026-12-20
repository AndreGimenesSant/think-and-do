"""Local/custom OpenAI-compatible SSE adapter (`ollama:`, `lmstudio:`, `openai-compatible:`)."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx

from think_and_do.config import DEFAULT_BASE_URLS, is_loopback_url, validate_base_url
from think_and_do.grammar import model_space
from think_and_do.protocol import ErrorCode
from think_and_do.providers.base import (
    CallTelemetry,
    PlanRequest,
    ProviderFailure,
    classify_error,
)
from think_and_do.providers.http_client import build_async_client, iter_sse_events
from think_and_do.providers.openrouter import build_chat_messages


def _ollama_keep_thinking(model: str, setting: bool | tuple[str, ...]) -> bool:
    if isinstance(setting, bool):
        return setting
    low = model.strip().lower()
    return any(low == item.strip().lower() for item in setting)


class OpenAICompatAdapter:
    supports_images = True

    def __init__(
        self,
        vendor: str,
        model: str,
        *,
        base_url: str,
        ollama_think: bool | tuple[str, ...] = False,
        reasoning_effort: str = "",
        env: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        clean_model = model.strip()
        if not clean_model:
            raise ProviderFailure(
                f"{vendor} provider requires a model ID",
                code=ErrorCode.PROVIDER_MODEL_NOT_FOUND,
                recoverable=False,
            )
        allow_cleartext = (os.environ if env is None else env).get(
            "THINK_AND_DO_ALLOW_CLEARTEXT_BASE_URL", ""
        ) == "1"
        self.vendor = vendor
        self.model = clean_model
        self.name = f"{vendor}:{clean_model}"
        self.coordinate_space = model_space(clean_model)
        self.base_url = validate_base_url(
            base_url,
            f"providers.base_urls.{vendor}",
            allow_cleartext=allow_cleartext,
        )
        self.requires_key = vendor == "openai-compatible" and not is_loopback_url(self.base_url)
        self._ollama_think = ollama_think
        self._reasoning_effort = reasoning_effort.strip()
        self._env = env
        self._transport = transport
        self.telemetry = CallTelemetry()

    def _build_payload(self, req: PlanRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": build_chat_messages(req),
            "max_tokens": req.output_token_limit,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if req.sampling_temp is not None:
            payload["temperature"] = req.sampling_temp
        if self.vendor == "ollama" and not _ollama_keep_thinking(self.model, self._ollama_think):
            payload["think"] = False
            payload["reasoning_effort"] = "none"
        elif self._reasoning_effort:
            payload["reasoning_effort"] = self._reasoning_effort
        return payload

    async def stream_plan(self, req: PlanRequest) -> AsyncIterator[str]:
        self.telemetry = CallTelemetry()
        source_env = os.environ if self._env is None else self._env
        headers = {"content-type": "application/json"}
        if self.vendor == "openai-compatible":
            api_key = source_env.get("OPENAI_COMPATIBLE_API_KEY", "").strip()
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

        url = f"{self.base_url}/chat/completions"
        payload = self._build_payload(req)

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
                            raise classify_error(
                                str(err.get("message") or err),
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
                    f"{self.name}: local server unreachable ({exc})",
                    code=ErrorCode.PROVIDER_UNREACHABLE,
                    recoverable=True,
                    env=self._env,
                ) from exc


def create(
    vendor: str,
    model: str,
    config: Any = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatAdapter:
    base_url = DEFAULT_BASE_URLS.get(vendor, "")
    ollama_think: bool | tuple[str, ...] = False
    reasoning_effort = ""
    if config is not None and hasattr(config, "providers"):
        base_url = config.providers.base_urls.get(vendor, base_url)
        ollama_think = config.providers.ollama.think
        reasoning_effort = config.providers.reasoning_effort
    if not base_url:
        raise ProviderFailure(
            f"{vendor}: configure providers.base_urls.{vendor} in config.toml",
            code=ErrorCode.PROVIDER_UNCONFIGURED,
            recoverable=False,
        )
    return OpenAICompatAdapter(
        vendor,
        model,
        base_url=base_url,
        ollama_think=ollama_think,
        reasoning_effort=reasoning_effort,
        env=env,
        transport=transport,
    )


__all__ = ["OpenAICompatAdapter", "create"]
