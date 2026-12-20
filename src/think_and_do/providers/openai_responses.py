"""OpenAI Responses API SSE adapter (`openai:<model>`)."""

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

DEFAULT_BASE_URL = "https://api.openai.com/v1"


class OpenAIResponsesAdapter:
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
                "openai provider requires a model ID",
                code=ErrorCode.PROVIDER_MODEL_NOT_FOUND,
                recoverable=False,
            )
        self.model = clean_model
        self.name = f"openai:{clean_model}"
        self.base_url = validate_base_url(base_url, "providers.base_urls.openai")
        self._env = env
        self._transport = transport
        self.telemetry = CallTelemetry()

    async def stream_plan(self, req: PlanRequest) -> AsyncIterator[str]:
        self.telemetry = CallTelemetry()
        api_key = resolve_api_key(("OPENAI_API_KEY",), env=self._env, provider_label=self.name)
        url = f"{self.base_url}/responses"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "content-type": "application/json",
        }

        input_items: list[dict[str, Any]] = []
        if req.system_prompt.strip():
            input_items.append(
                {
                    "role": "system",
                    "content": [{"type": "input_text", "text": req.system_prompt}],
                }
            )
        for entry in req.history:
            role = entry.role if entry.role in ("user", "assistant", "developer") else "user"
            input_items.append(
                {"role": role, "content": [{"type": "input_text", "text": entry.text}]}
            )
        if req.screenshots:
            img_parts = [
                {
                    "type": "input_image",
                    "image_url": (
                        f"data:image/jpeg;base64,{base64.b64encode(s.jpeg).decode('ascii')}"
                    ),
                }
                for s in req.screenshots
            ]
            if input_items and input_items[-1]["role"] == "user":
                input_items[-1]["content"] = img_parts + input_items[-1]["content"]
            else:
                input_items.append({"role": "user", "content": img_parts})

        payload: dict[str, Any] = {
            "model": self.model,
            "input": input_items,
            "max_output_tokens": req.output_token_limit,
            "stream": True,
            "store": False,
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
                    async for event_name, data in iter_sse_events(resp):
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
                        etype = str(obj.get("type") or event_name or "")
                        if etype == "response.output_text.delta":
                            delta = obj.get("delta")
                            if isinstance(delta, str) and delta:
                                self.telemetry.on_first_chunk()
                                yield delta
                        elif etype == "response.completed":
                            usage = (obj.get("response") or {}).get("usage") or {}
                            if isinstance(usage.get("input_tokens"), int):
                                self.telemetry.prompt_tokens = usage["input_tokens"]
                            if isinstance(usage.get("output_tokens"), int):
                                self.telemetry.completion_tokens = usage["output_tokens"]
                        elif etype in (
                            "error",
                            "response.failed",
                            "response.incomplete",
                            "response.refusal.done",
                        ):
                            detail = (
                                obj.get("error")
                                or (obj.get("response") or {}).get("error")
                                or obj.get("refusal")
                                or etype
                            )
                            raise classify_error(
                                str(detail), provider_label=self.name, env=self._env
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
) -> OpenAIResponsesAdapter:
    base_url = DEFAULT_BASE_URL
    if config is not None and hasattr(config, "providers"):
        base_url = config.providers.base_urls.get("openai", DEFAULT_BASE_URL)
    return OpenAIResponsesAdapter(model, base_url=base_url, env=env, transport=transport)


__all__ = ["DEFAULT_BASE_URL", "OpenAIResponsesAdapter", "create"]
