"""Pooled `httpx` client helpers (loopback proxy bypass) and SSE line parser."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Mapping, Sequence

import httpx

from think_and_do.config import is_loopback_url
from think_and_do.protocol import ErrorCode
from think_and_do.providers.base import ProviderFailure

DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)


def build_async_client(
    base_url: str,
    *,
    timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Create an `httpx.AsyncClient` that bypasses HTTP proxies on loopback URLs."""
    trust_env = not is_loopback_url(base_url)
    return httpx.AsyncClient(
        timeout=timeout,
        trust_env=trust_env,
        transport=transport,
    )


def resolve_api_key(
    env_vars: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    provider_label: str,
) -> str:
    """Look up the first non-empty API key env var without ever echoing its value."""
    source = os.environ if env is None else env
    for var in env_vars:
        val = source.get(var, "").strip()
        if val:
            return val
    names = " or ".join(env_vars)
    raise ProviderFailure(
        f"{provider_label}: missing API key — add {names}=... to ~/.config/think-and-do/env",
        code=ErrorCode.PROVIDER_MISSING_KEY,
        recoverable=False,
    )


async def iter_sse_events(response: httpx.Response) -> AsyncIterator[tuple[str | None, str]]:
    """Yield `(event_name, data_str)` pairs from an HTTP Server-Sent Events stream."""
    event_name: str | None = None
    data_lines: list[str] = []

    async for raw_line in response.aiter_lines():
        line = raw_line.rstrip("\r")
        if not line:
            if data_lines:
                payload = "\n".join(data_lines)
                yield event_name, payload
                event_name = None
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event_name = line[6:].strip() or None
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))

    if data_lines:
        yield event_name, "\n".join(data_lines)


__all__ = [
    "DEFAULT_TIMEOUT",
    "build_async_client",
    "iter_sse_events",
    "resolve_api_key",
]
