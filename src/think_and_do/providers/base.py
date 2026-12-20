"""Shared provider adapter contract, unified error classifier, and CLI isolation helpers."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from think_and_do.config import parse_provider_spec
from think_and_do.protocol import ErrorCode
from think_and_do.redact import sanitize_error_message
from think_and_do.runtime import RuntimeDirError, ensure_runtime_layout

_QUOTA_TERMS = (
    "insufficient_quota",
    "exceeded your current quota",
    "out of credits",
    "credit balance is too low",
    "billing",
    "usage limit",
    "limit reached",
    "quota exceeded",
    "quota",
)
_AUTH_TERMS = (
    "invalid api key",
    "incorrect api key",
    "authentication",
    "unauthorized",
    "forbidden",
    "signed out",
    "not logged in",
    "login required",
    "please log in",
    "invalid token",
    "expired token",
)
_MODEL_NOT_FOUND_TERMS = (
    "model not found",
    "does not exist",
    "unknown model",
    "unavailable model",
    "model is not available",
)
_RATE_LIMIT_TERMS = ("rate limit", "too many requests", "throttl", "try again in")

VENDOR_API_KEYS: dict[str, tuple[str, ...]] = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
}


@dataclass(frozen=True, slots=True)
class ScreenShot:
    """In-memory JPEG screenshot supplied inside a `PlanRequest`."""

    seq: int
    width: int
    height: int
    jpeg: bytes
    captured_ms: int = 0


@dataclass(frozen=True, slots=True)
class TurnEntry:
    """One conversational turn (`user` or `assistant`) inside `PlanRequest.history`."""

    role: str
    text: str


@dataclass(frozen=True, slots=True)
class PlanRequest:
    """Single-object input contract for every planner adapter's `stream_plan` method."""

    system_prompt: str = ""
    history: Sequence[TurnEntry] = ()
    screenshots: Sequence[ScreenShot] = ()
    output_token_limit: int = 800
    sampling_temp: float | None = None


@dataclass(frozen=True, slots=True)
class IndexedDelta:
    """Streaming delta carrying offset metadata for safe retry deduplication."""

    text: str
    offset: int
    attempt: int = 0


@dataclass(slots=True)
class CallTelemetry:
    """Per-call nanosecond latency and token usage telemetry."""

    t0_ns: int = field(default_factory=time.monotonic_ns)
    first_chunk_ns: int | None = None
    end_ns: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    def on_first_chunk(self) -> None:
        if self.first_chunk_ns is None:
            self.first_chunk_ns = time.monotonic_ns()

    def on_finish(self) -> None:
        self.end_ns = time.monotonic_ns()

    @property
    def ttft_ms(self) -> int | None:
        if self.first_chunk_ns is None:
            return None
        return max(0, round((self.first_chunk_ns - self.t0_ns) / 1_000_000))

    @property
    def total_ms(self) -> int | None:
        if self.end_ns is None:
            return None
        return max(0, round((self.end_ns - self.t0_ns) / 1_000_000))


class ProviderFailure(RuntimeError):
    """Unified redacted error raised by every provider adapter."""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.PROVIDER_BAD_OUTPUT,
        recoverable: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> None:
        clean = sanitize_error_message(message, max_len=300, env=env)
        super().__init__(clean)
        self.code = code
        self.message = clean
        self.recoverable = recoverable


class ProviderAdapter(Protocol):
    name: str
    supports_images: bool
    coordinate_space: str
    requires_key: bool
    telemetry: CallTelemetry

    def stream_plan(self, req: PlanRequest) -> AsyncIterator[str | IndexedDelta]: ...


def classify_error(
    text: str,
    *,
    status_code: int | None = None,
    provider_label: str = "",
    env: Mapping[str, str] | None = None,
) -> ProviderFailure:
    """Classify HTTP status or vendor/CLI error text into unified `ErrorCode`.

    Quota-exhaustion signals are ALWAYS checked before generic rate limits so
    exhausted credits never vanish behind retry loops.
    """
    low = (text or "").lower()
    prefix = f"{provider_label}: " if provider_label else ""

    if status_code == 402 or any(term in low for term in _QUOTA_TERMS):
        return ProviderFailure(
            f"{prefix}quota exhausted — switch provider/model or top up credits ({text})",
            code=ErrorCode.PROVIDER_QUOTA_EXCEEDED,
            recoverable=False,
            env=env,
        )

    if "resource_exhausted" in low and any(
        hint in low for hint in ("limit", "daily", "monthly", "billing", "credit")
    ):
        return ProviderFailure(
            f"{prefix}quota exhausted ({text})",
            code=ErrorCode.PROVIDER_QUOTA_EXCEEDED,
            recoverable=False,
            env=env,
        )

    if status_code in (401, 403) or any(term in low for term in _AUTH_TERMS):
        return ProviderFailure(
            f"{prefix}authentication failed — re-authenticate or check API key ({text})",
            code=ErrorCode.PROVIDER_AUTH_FAILED,
            recoverable=False,
            env=env,
        )

    if status_code == 404 or any(term in low for term in _MODEL_NOT_FOUND_TERMS):
        return ProviderFailure(
            f"{prefix}model not found or unavailable ({text})",
            code=ErrorCode.PROVIDER_MODEL_NOT_FOUND,
            recoverable=False,
            env=env,
        )

    if status_code == 429 or any(term in low for term in _RATE_LIMIT_TERMS):
        return ProviderFailure(
            f"{prefix}rate limited — retry shortly ({text})",
            code=ErrorCode.PROVIDER_RATE_LIMITED,
            recoverable=True,
            env=env,
        )

    if "timed out" in low or "timeout" in low:
        return ProviderFailure(
            f"{prefix}timed out ({text})",
            code=ErrorCode.PROVIDER_TIMEOUT,
            recoverable=True,
            env=env,
        )

    if any(
        term in low
        for term in ("connection refused", "connect error", "unreachable", "name or service")
    ):
        return ProviderFailure(
            f"{prefix}unreachable ({text})",
            code=ErrorCode.PROVIDER_UNREACHABLE,
            recoverable=True,
            env=env,
        )

    return ProviderFailure(
        f"{prefix}{text or 'bad provider output'}",
        code=ErrorCode.PROVIDER_BAD_OUTPUT,
        recoverable=True,
        env=env,
    )


def key_vendor_for_provider(spec: str) -> tuple[str, tuple[str, ...]] | None:
    """Return `(vendor, env_var_candidates)` for API-key providers, else `None`."""
    raw = spec.strip()
    if not raw:
        return None
    vendor, _model = parse_provider_spec(raw)
    keys = VENDOR_API_KEYS.get(vendor)
    if keys is None:
        return None
    return vendor, keys


def check_executable_trust(path: str) -> str:
    """Verify CLI binary is absolute, owned by root/self, and not world-writable."""
    if not path or not os.path.isabs(path):
        raise ProviderFailure(
            f"untrusted non-absolute executable path: {path!r}",
            code=ErrorCode.PROVIDER_UNREACHABLE,
        )
    resolved = os.path.realpath(path)
    try:
        st = os.stat(resolved)
    except OSError as exc:
        raise ProviderFailure(
            f"cannot stat executable {path!r}: {exc}",
            code=ErrorCode.PROVIDER_UNREACHABLE,
        ) from exc
    if not stat.S_ISREG(st.st_mode) or not os.access(resolved, os.X_OK):
        raise ProviderFailure(
            f"path is not an executable file: {path!r}",
            code=ErrorCode.PROVIDER_UNREACHABLE,
        )
    allowed_uids = {0, os.getuid()}
    if st.st_uid not in allowed_uids:
        raise ProviderFailure(
            f"executable {path!r} is owned by untrusted uid {st.st_uid}",
            code=ErrorCode.PROVIDER_UNREACHABLE,
        )
    if st.st_mode & stat.S_IWOTH:
        raise ProviderFailure(
            f"executable {path!r} is world-writable",
            code=ErrorCode.PROVIDER_UNREACHABLE,
        )
    parent = os.path.dirname(resolved)
    try:
        pst = os.stat(parent)
    except OSError as exc:
        raise ProviderFailure(
            f"cannot stat parent dir of {path!r}: {exc}",
            code=ErrorCode.PROVIDER_UNREACHABLE,
        ) from exc
    # Allow sticky world-writable temp dirs (like /tmp) only when owned by root or current UID.
    is_world_writable = bool(pst.st_mode & stat.S_IWOTH)
    is_sticky = bool(pst.st_mode & stat.S_ISVTX)
    if is_world_writable and not (is_sticky and pst.st_uid in allowed_uids):
        raise ProviderFailure(
            f"parent directory of {path!r} is world-writable",
            code=ErrorCode.PROVIDER_UNREACHABLE,
        )
    return path


def find_trusted_binary(
    name: str,
    *,
    explicit: str | None = None,
    extra_candidates: Sequence[str] = (),
) -> str:
    """Resolve a CLI binary from explicit path, known dirs, or absolute PATH entries."""
    if explicit:
        return check_executable_trust(explicit)

    candidates: list[str] = list(extra_candidates)
    raw_path = os.environ.get("PATH", "")
    for entry in raw_path.split(os.pathsep):
        if not entry or entry == "." or not os.path.isabs(entry):
            continue
        candidates.append(os.path.join(entry, name))

    for cand in candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return check_executable_trust(cand)

    found = shutil.which(name)
    if found and os.path.isabs(found):
        return check_executable_trust(found)

    raise ProviderFailure(
        f"{name} CLI not found on PATH",
        code=ErrorCode.PROVIDER_UNREACHABLE,
        recoverable=False,
    )


def ephemeral_frames_root(runtime_dir: Path | str | None = None) -> Path:
    """Return `$XDG_RUNTIME_DIR/think-and-do/ephemeral-frames/` (`0700`)."""
    try:
        paths = ensure_runtime_layout(explicit=runtime_dir)
        return paths.ephemeral_frames
    except RuntimeDirError as exc:
        raise ProviderFailure(
            f"cannot prepare ephemeral frame directory: {exc}",
            code=ErrorCode.PROVIDER_BAD_OUTPUT,
            recoverable=False,
        ) from exc


def make_ephemeral_cli_dirs(
    *,
    prefix: str,
    runtime_dir: Path | str | None = None,
) -> tuple[tempfile.TemporaryDirectory[str], tempfile.TemporaryDirectory[str]]:
    """Create `0700` `(workdir, framedir)` inside `ephemeral-frames/`."""
    root = ephemeral_frames_root(runtime_dir=runtime_dir)
    work = tempfile.TemporaryDirectory(prefix=f"{prefix}-work-", dir=str(root))
    frames = tempfile.TemporaryDirectory(prefix=f"{prefix}-frames-", dir=str(root))
    os.chmod(work.name, 0o700)
    os.chmod(frames.name, 0o700)
    return work, frames


def is_path_within(target: str, allowed_dir: Path) -> bool:
    """Symlink-safe containment check strictly inside `allowed_dir`."""
    try:
        resolved_root = allowed_dir.resolve(strict=True)
        resolved_target = Path(target).resolve(strict=False)
        return resolved_target.is_relative_to(resolved_root)
    except OSError:
        return False


def strip_markdown_fences(text: str) -> str:
    return text.replace("```text", "").replace("```", "")


__all__ = [
    "CallTelemetry",
    "IndexedDelta",
    "PlanRequest",
    "ProviderAdapter",
    "ProviderFailure",
    "ScreenShot",
    "TurnEntry",
    "VENDOR_API_KEYS",
    "check_executable_trust",
    "classify_error",
    "ephemeral_frames_root",
    "find_trusted_binary",
    "is_path_within",
    "key_vendor_for_provider",
    "make_ephemeral_cli_dirs",
    "strip_markdown_fences",
]
