"""Health diagnostics and live `--ping` probe (`think-and-do doctor`)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from think_and_do.config import Config
from think_and_do.protocol import ErrorCode
from think_and_do.providers import (
    PlanRequest,
    ProviderFailure,
    TurnEntry,
    get_provider,
    key_vendor_for_provider,
)
from think_and_do.providers.antigravity import probe_agy_auth
from think_and_do.providers.claude_cli import probe_claude_auth
from think_and_do.providers.codex import probe_codex_auth
from think_and_do.providers.http_client import build_async_client
from think_and_do.runtime import resolve_runtime_dir


@dataclass(frozen=True, slots=True)
class CheckItem:
    name: str
    status: str  # "ok" | "warn" | "fail"
    detail: str


@dataclass(frozen=True, slots=True)
class DoctorReport:
    ok: bool
    checks: list[CheckItem]
    ping: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [asdict(c) for c in self.checks],
            "ping": self.ping,
        }

    def to_text(self) -> str:
        lines = []
        for c in self.checks:
            badge = {"ok": "[OK]", "warn": "[WARN]", "fail": "[FAIL]"}.get(c.status, "[?]")
            lines.append(f"{badge} {c.name}: {c.detail}")
        if self.ping is not None:
            if self.ping.get("ok"):
                lines.append(
                    f"[OK] ping: reply={self.ping.get('snippet')!r} "
                    f"ttft={self.ping.get('ttft_ms')}ms total={self.ping.get('total_ms')}ms"
                )
            else:
                lines.append(
                    f"[FAIL] ping: {self.ping.get('error_code')}: {self.ping.get('error')}"
                )
        return "\n".join(lines)


async def _probe_local_models(
    base_url: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> CheckItem:
    url = f"{base_url.rstrip('/')}/models"
    try:
        async with build_async_client(base_url, timeout=0.5, transport=transport) as client:
            resp = await client.get(url)
            if resp.status_code >= 400:
                return CheckItem("provider_local", "fail", f"HTTP {resp.status_code} from {url}")
            data = resp.json()
            count = len(data.get("data", [])) if isinstance(data, dict) else 0
            return CheckItem("provider_local", "ok", f"reachable ({count} models)")
    except Exception as exc:
        return CheckItem("provider_local", "fail", f"unreachable ({type(exc).__name__})")


async def _ping_provider(
    config: Config,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    if not config.provider:
        return {
            "ok": False,
            "error_code": ErrorCode.PROVIDER_UNCONFIGURED.value,
            "error": "no provider configured; run `think-and-do setup`",
        }
    try:
        provider = get_provider(config.provider, config, env=env, transport=transport)
        chunks: list[str] = []
        ping_req = PlanRequest(
            history=(TurnEntry("user", "Reply with the single word: ok"),),
            output_token_limit=20,
        )
        async with asyncio.timeout(20.0):
            async for part in provider.stream_plan(ping_req):
                txt = part.text if hasattr(part, "text") else str(part)
                chunks.append(txt)
        snippet = "".join(chunks).strip()[:20]
        return {
            "ok": True,
            "provider": provider.name,
            "snippet": snippet,
            "ttft_ms": provider.telemetry.ttft_ms,
            "total_ms": provider.telemetry.total_ms,
        }
    except ProviderFailure as exc:
        return {
            "ok": False,
            "error_code": exc.code.value,
            "error": exc.message,
        }
    except TimeoutError:
        return {
            "ok": False,
            "error_code": ErrorCode.PROVIDER_TIMEOUT.value,
            "error": "ping timed out after 20s",
        }


async def run_doctor_async(
    config: Config,
    *,
    ping: bool = False,
    env: Mapping[str, str] | None = None,
    runtime_dir: Path | str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> DoctorReport:
    source_env = os.environ if env is None else env
    checks: list[CheckItem] = []

    # Session checks.
    wayland = source_env.get("WAYLAND_DISPLAY", "").strip()
    desktop = source_env.get("XDG_CURRENT_DESKTOP", "").strip()
    hypr_sig = source_env.get("HYPRLAND_INSTANCE_SIGNATURE", "").strip()
    checks.append(
        CheckItem(
            "wayland",
            "ok" if wayland else "warn",
            f"WAYLAND_DISPLAY={wayland or 'unset'} desktop={desktop or 'unknown'}",
        )
    )
    if hypr_sig or "hyprland" in desktop.lower():
        grim_bin = shutil.which("grim")
        checks.append(
            CheckItem(
                "capture",
                "ok" if grim_bin else "warn",
                "grim + Hyprland (zero-picker active monitor)"
                if grim_bin
                else "grim not installed; falling back to ScreenCast portal picker",
            )
        )

    # Binaries.
    for tool, required in (("pw-record", False), ("superwhisper", False)):
        found = shutil.which(tool)
        checks.append(
            CheckItem(
                tool,
                "ok" if found else ("fail" if required else "warn"),
                "found" if found else "not installed (optional)",
            )
        )
    for tool in ("pactl", "playerctl"):
        found = shutil.which(tool)
        checks.append(
            CheckItem(
                tool,
                "ok" if found else "warn",
                "found" if found else "not installed (optional audio/media helper)",
            )
        )

    host_bin = Path.home() / ".local/bin/think-and-do-linux"
    checks.append(
        CheckItem(
            "host_binary",
            "ok" if (host_bin.is_file() and os.access(host_bin, os.X_OK)) else "warn",
            str(host_bin) if host_bin.is_file() else "not installed yet",
        )
    )

    # Runtime directory permissions.
    try:
        rt = resolve_runtime_dir(runtime_dir, env=source_env)
        if rt.exists():
            mode = stat.S_IMODE(os.lstat(rt).st_mode)
            checks.append(
                CheckItem(
                    "runtime_dir",
                    "ok" if mode == 0o700 else "warn",
                    f"{rt} (mode {oct(mode)})",
                )
            )
        else:
            checks.append(CheckItem("runtime_dir", "warn", f"{rt} not created yet"))
    except Exception as exc:
        checks.append(CheckItem("runtime_dir", "fail", str(exc)))

    # Provider status (never leaks key values or raw auth output).
    provider_ok = True
    if not config.provider:
        provider_ok = False
        checks.append(
            CheckItem(
                "provider",
                "fail",
                "unconfigured — run `think-and-do setup` or `install.sh --configure-only`",
            )
        )
    else:
        parsed = config.parse_provider()
        assert parsed is not None
        vendor, _model = parsed
        key_info = key_vendor_for_provider(config.provider)
        if key_info is not None:
            _kv, env_vars = key_info
            present = any(source_env.get(v, "").strip() for v in env_vars)
            provider_ok = present
            checks.append(
                CheckItem(
                    "provider",
                    "ok" if present else "fail",
                    f"{config.provider} (key {'set' if present else 'missing'})",
                )
            )
        elif vendor == "agy":
            status = await asyncio.to_thread(probe_agy_auth)
            provider_ok = status == "signed_in"
            checks.append(CheckItem("provider", "ok" if provider_ok else "fail", f"agy: {status}"))
        elif vendor == "claude-cli":
            status = await asyncio.to_thread(probe_claude_auth)
            provider_ok = status == "signed_in"
            checks.append(
                CheckItem("provider", "ok" if provider_ok else "fail", f"claude-cli: {status}")
            )
        elif vendor == "codex":
            status = await asyncio.to_thread(probe_codex_auth, config.providers.codex_bin or None)
            provider_ok = status in ("signed_in", "api_key_only")
            checks.append(
                CheckItem("provider", "ok" if provider_ok else "fail", f"codex: {status}")
            )
        elif vendor in ("ollama", "lmstudio", "openai-compatible"):
            base_url = config.providers.base_urls.get(vendor, "")
            item = await _probe_local_models(base_url, transport=transport)
            provider_ok = item.status == "ok"
            checks.append(item)
        else:
            checks.append(CheckItem("provider", "ok", config.provider))

    ping_result: dict[str, Any] | None = None
    if ping:
        ping_result = await _ping_provider(config, env=source_env, transport=transport)
        provider_ok = provider_ok and bool(ping_result.get("ok"))

    overall_ok = provider_ok and all(c.status != "fail" for c in checks)
    return DoctorReport(ok=overall_ok, checks=checks, ping=ping_result)


def run_doctor(
    config: Config,
    *,
    ping: bool = False,
    env: Mapping[str, str] | None = None,
    runtime_dir: Path | str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> DoctorReport:
    return asyncio.run(
        run_doctor_async(config, ping=ping, env=env, runtime_dir=runtime_dir, transport=transport)
    )


def format_doctor_json(report: DoctorReport) -> str:
    return json.dumps(report.to_dict(), indent=2)


__all__ = [
    "CheckItem",
    "DoctorReport",
    "format_doctor_json",
    "run_doctor",
    "run_doctor_async",
]
