"""Google Gemini API SSE adapter (`gemini:<model>`)."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx

from think_and_do.config import validate_base_url
from think_and_do.grammar import NORM1000
from think_and_do.protocol import ErrorCode
from think_and_do.providers.base import (
    CallTelemetry,
    PlanRequest,
    ProviderFailure,
    classify_error,
)
from think_and_do.providers.http_client import build_async_client, iter_sse_events, resolve_api_key

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_VERSION_RE = re.compile(r"gemini-(\d+)(?:\.(\d+))?", re.IGNORECASE)


def thinking_config_for_model(model: str) -> dict[str, Any] | None:
    """Choose the lowest-latency thinkingConfig supported by the Gemini model family."""
    low = model.lower()
    m = _VERSION_RE.search(low)
    if not m:
        return None
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    if major == 2 and "flash" in low:
        return {"thinkingBudget": 0}
    if major == 3 and "flash" in low and minor < 8:
        return {"thinkingLevel": "minimal"}
    if (major == 3 and minor >= 8) or major >= 4:
        return {"thinkingLevel": "low"}
    return None


class GeminiAdapter:
    supports_images = True
    requires_key = True
    coordinate_space = NORM1000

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
                "gemini provider requires a model ID",
                code=ErrorCode.PROVIDER_MODEL_NOT_FOUND,
                recoverable=False,
            )
        self.model = clean_model
        self.name = f"gemini:{clean_model}"
        self.base_url = validate_base_url(base_url, "providers.base_urls.gemini")
        self._env = env
        self._transport = transport
        self.telemetry = CallTelemetry()

    def _build_body(self, req: PlanRequest, *, include_thinking: bool) -> dict[str, Any]:
        contents: list[dict[str, Any]] = [
            {
                "role": "model" if entry.role == "assistant" else "user",
                "parts": [{"text": entry.text}],
            }
            for entry in req.history
        ]
        if req.screenshots:
            img_parts = [
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(s.jpeg).decode("ascii"),
                    }
                }
                for s in req.screenshots
            ]
            if contents and contents[-1]["role"] == "user":
                contents[-1]["parts"] = img_parts + contents[-1]["parts"]
            else:
                contents.append({"role": "user", "parts": img_parts})

        gen_cfg: dict[str, Any] = {"maxOutputTokens": req.output_token_limit}
        if req.sampling_temp is not None:
            gen_cfg["temperature"] = req.sampling_temp
        if include_thinking:
            tc = thinking_config_for_model(self.model)
            if tc is not None:
                gen_cfg["thinkingConfig"] = tc

        body: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
        if req.system_prompt.strip():
            body["systemInstruction"] = {"parts": [{"text": req.system_prompt}]}
        return body

    async def stream_plan(self, req: PlanRequest) -> AsyncIterator[str]:
        self.telemetry = CallTelemetry()
        api_key = resolve_api_key(
            ("GEMINI_API_KEY", "GOOGLE_API_KEY"), env=self._env, provider_label=self.name
        )
        url = f"{self.base_url}/models/{self.model}:streamGenerateContent?alt=sse"
        headers = {"x-goog-api-key": api_key, "content-type": "application/json"}

        allow_thinking = thinking_config_for_model(self.model) is not None
        async with build_async_client(self.base_url, transport=self._transport) as client:
            for attempt in range(2):
                body = self._build_body(req, include_thinking=allow_thinking)
                try:
                    async with client.stream("POST", url, headers=headers, json=body) as resp:
                        if resp.status_code >= 400:
                            raw_err = (await resp.aread()).decode("utf-8", errors="replace")
                            if (
                                attempt == 0
                                and allow_thinking
                                and resp.status_code == 400
                                and "thinking" in raw_err.lower()
                            ):
                                allow_thinking = False
                                continue
                            raise classify_error(
                                raw_err,
                                status_code=resp.status_code,
                                provider_label=self.name,
                                env=self._env,
                            )

                        async for _event, data in iter_sse_events(resp):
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
                                err_obj = obj["error"]
                                err_text = (
                                    f"{err_obj.get('status', '')} {err_obj.get('message', '')}"
                                )
                                code = (
                                    err_obj.get("code")
                                    if isinstance(err_obj.get("code"), int)
                                    else None
                                )
                                raise classify_error(
                                    err_text.strip(),
                                    status_code=code,
                                    provider_label=self.name,
                                    env=self._env,
                                )
                            usage = obj.get("usageMetadata") or {}
                            if isinstance(usage.get("promptTokenCount"), int):
                                self.telemetry.prompt_tokens = usage["promptTokenCount"]
                            if isinstance(usage.get("candidatesTokenCount"), int):
                                self.telemetry.completion_tokens = usage["candidatesTokenCount"]
                            for cand in obj.get("candidates") or ():
                                content = (cand or {}).get("content") or {}
                                for part in content.get("parts") or ():
                                    if isinstance(part, dict) and not part.get("thought"):
                                        txt = part.get("text")
                                        if isinstance(txt, str) and txt:
                                            self.telemetry.on_first_chunk()
                                            yield txt
                        self.telemetry.on_finish()
                        return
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
) -> GeminiAdapter:
    base_url = DEFAULT_BASE_URL
    if config is not None and hasattr(config, "providers"):
        base_url = config.providers.base_urls.get("gemini", DEFAULT_BASE_URL)
    return GeminiAdapter(model, base_url=base_url, env=env, transport=transport)


__all__ = ["DEFAULT_BASE_URL", "GeminiAdapter", "create", "thinking_config_for_model"]
