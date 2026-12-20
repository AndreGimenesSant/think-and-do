"""Provider adapter registry (no default model configured anywhere)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from think_and_do.config import ConfigError, parse_provider_spec
from think_and_do.protocol import ErrorCode
from think_and_do.providers import (
    anthropic,
    antigravity,
    claude_cli,
    codex,
    fake,
    gemini,
    openai_compatible,
    openai_responses,
    openrouter,
)
from think_and_do.providers.base import (
    CallTelemetry,
    IndexedDelta,
    PlanRequest,
    ProviderAdapter,
    ProviderFailure,
    ScreenShot,
    TurnEntry,
    classify_error,
    key_vendor_for_provider,
)


def get_provider(
    spec: str,
    config: Any = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ProviderAdapter:
    """Instantiate an adapter for `<vendor>:<model>`; fail closed if empty or unknown."""
    raw = spec.strip()
    if not raw:
        raise ProviderFailure(
            "no provider configured — run `think-and-do setup` to select a model",
            code=ErrorCode.PROVIDER_UNCONFIGURED,
            recoverable=False,
        )
    try:
        vendor, model = parse_provider_spec(raw)
    except ConfigError as exc:
        raise ProviderFailure(
            str(exc), code=ErrorCode.PROVIDER_UNCONFIGURED, recoverable=False
        ) from exc

    if vendor == "agy":
        return antigravity.create(model, config)
    if vendor == "claude-cli":
        return claude_cli.create(model, config)
    if vendor == "codex":
        return codex.create(model, config)
    if vendor == "gemini":
        return gemini.create(model, config, env=env, transport=transport)
    if vendor == "openai":
        return openai_responses.create(model, config, env=env, transport=transport)
    if vendor == "anthropic":
        return anthropic.create(model, config, env=env, transport=transport)
    if vendor == "openrouter":
        return openrouter.create(model, config, env=env, transport=transport)
    if vendor in ("ollama", "lmstudio", "openai-compatible"):
        return openai_compatible.create(vendor, model, config, env=env, transport=transport)
    if vendor == "fake":
        return fake.create(model, config)

    raise ProviderFailure(
        f"unknown provider vendor: {vendor!r}",
        code=ErrorCode.PROVIDER_UNCONFIGURED,
        recoverable=False,
    )


__all__ = [
    "CallTelemetry",
    "IndexedDelta",
    "PlanRequest",
    "ProviderAdapter",
    "ProviderFailure",
    "ScreenShot",
    "TurnEntry",
    "classify_error",
    "get_provider",
    "key_vendor_for_provider",
]
