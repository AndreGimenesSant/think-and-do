"""Strict TOML configuration loader and validator for Think and Do."""

from __future__ import annotations

import ipaddress
import math
import os
import stat
import tomllib
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from think_and_do.runtime import atomic_write_bytes, ensure_private_dir

DEFAULT_CONFIG_REL = Path(".config/think-and-do/config.toml")
DEFAULT_ENV_REL = Path(".config/think-and-do/env")
DEFAULT_WAKE_WORDS: tuple[str, ...] = ("hey do", "think and do", "think")
DEFAULT_BASE_URLS: dict[str, str] = {
    "ollama": "http://127.0.0.1:11434/v1",
    "lmstudio": "http://127.0.0.1:1234/v1",
}

VENDOR_ALIASES: dict[str, str] = {
    "antigravity": "agy",
    "claude-code": "claude-cli",
    "chatgpt": "codex",
}
CLI_VENDORS: frozenset[str] = frozenset({"agy", "claude-cli", "codex"})
KNOWN_VENDORS: frozenset[str] = frozenset(
    {
        "agy",
        "claude-cli",
        "codex",
        "gemini",
        "openai",
        "anthropic",
        "openrouter",
        "ollama",
        "lmstudio",
        "openai-compatible",
        "fake",
    }
)
ALLOWED_BASE_URL_KEYS: frozenset[str] = frozenset(
    {
        "gemini",
        "openai",
        "anthropic",
        "openrouter",
        "ollama",
        "lmstudio",
        "openai-compatible",
    }
)
ALLOWED_LANGUAGES: frozenset[str] = frozenset({"en-US", "pt-BR"})
ALLOWED_COORD_SPACES: frozenset[str] = frozenset({"auto", "norm1000", "pixels"})
ALLOWED_STT_BACKENDS: frozenset[str] = frozenset({"superwhisper", "none"})

_TOP_LEVEL_KEYS = frozenset(
    {
        "provider",
        "language",
        "coord_space",
        "frames_per_turn",
        "max_frame_width",
        "jpeg_quality",
        "app_response_timeout_s",
        "loop",
        "safety",
        "voice",
        "providers",
    }
)
_LOOP_KEYS = frozenset(
    {
        "max_turns_drive",
        "max_turns_readonly",
        "max_seconds_drive",
        "max_seconds_readonly",
        "max_new_tabs",
        "verify_typing",
        "max_type_retries",
        "max_identical_turns",
        "max_tokens",
    }
)
_SAFETY_KEYS = frozenset(
    {
        "drive_allowed",
        "confirmations",
        "confirm_close_quit",
        "takeover_threshold_px",
    }
)
_VOICE_KEYS = frozenset(
    {
        "stt_backend",
        "max_seconds",
        "pause_ms",
        "handsfree_wake_word",
        "wake_words",
        "handsfree_followup_s",
    }
)
_PROVIDERS_KEYS = frozenset(
    {
        "codex_bin",
        "reasoning_effort",
        "base_urls",
        "ollama",
    }
)
_OLLAMA_KEYS = frozenset({"think"})

_TRUE_STRS = frozenset({"1", "true", "yes", "on"})
_FALSE_STRS = frozenset({"0", "false", "no", "off"})


class ConfigError(ValueError):
    """Raised when configuration syntax, types, ranges, or URLs are invalid."""


@dataclass(frozen=True, slots=True)
class LoopConfig:
    max_turns_drive: int = 12
    max_turns_readonly: int = 6
    max_seconds_drive: int = 120
    max_seconds_readonly: int = 90
    max_new_tabs: int = 1
    verify_typing: bool = False
    max_type_retries: int = 2
    max_identical_turns: int = 2
    max_tokens: int = 600


@dataclass(frozen=True, slots=True)
class SafetyConfig:
    drive_allowed: bool = True
    confirmations: bool = False
    # Per build plan: defaults to `confirmations` unless explicitly set in `[safety]`.
    confirm_close_quit: bool = False
    takeover_threshold_px: int = 48


@dataclass(frozen=True, slots=True)
class VoiceConfig:
    stt_backend: str = "superwhisper"
    max_seconds: int = 20
    pause_ms: int = 1200
    handsfree_wake_word: bool = True
    wake_words: tuple[str, ...] = DEFAULT_WAKE_WORDS
    handsfree_followup_s: int = 45


@dataclass(frozen=True, slots=True)
class OllamaConfig:
    think: bool | tuple[str, ...] = False


@dataclass(frozen=True, slots=True)
class ProvidersConfig:
    codex_bin: str = ""
    reasoning_effort: str = ""
    base_urls: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_BASE_URLS))
    ollama: OllamaConfig = field(default_factory=OllamaConfig)


@dataclass(frozen=True, slots=True)
class Config:
    provider: str = ""
    language: str = "en-US"
    coord_space: str = "auto"
    frames_per_turn: int = 1
    max_frame_width: int = 1280
    jpeg_quality: int = 70
    app_response_timeout_s: float = 1.8
    loop: LoopConfig = field(default_factory=LoopConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    providers: ProvidersConfig = field(default_factory=ProvidersConfig)
    warnings: tuple[str, ...] = ()

    @property
    def ui_lang(self) -> str:
        return "pt" if self.language.startswith("pt") else "en"

    def parse_provider(self) -> tuple[str, str] | None:
        if not self.provider:
            return None
        return parse_provider_spec(self.provider)


def default_config_path() -> Path:
    return Path.home() / DEFAULT_CONFIG_REL


def default_env_path() -> Path:
    return Path.home() / DEFAULT_ENV_REL


def _require_table(val: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(val, Mapping):
        raise ConfigError(f"{name} must be a TOML table")
    return val


def _require_bool(val: Any, name: str) -> bool:
    if not isinstance(val, bool):
        raise ConfigError(f"{name} must be a boolean")
    return val


def _require_int(val: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{name} must be an integer")
    if val < lo or val > hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {val}")
    return val


def _require_float(val: Any, name: str, lo: float, hi: float) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"{name} must be a number")
    result = float(val)
    if not math.isfinite(result):
        raise ConfigError(f"{name} must be finite")
    if result < lo or result > hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {result}")
    return result


def _require_str(val: Any, name: str) -> str:
    if not isinstance(val, str):
        raise ConfigError(f"{name} must be a string")
    return val


def _require_enum(val: Any, name: str, allowed: frozenset[str]) -> str:
    text = _require_str(val, name)
    if text not in allowed:
        choices = ", ".join(sorted(allowed))
        raise ConfigError(f"{name} must be one of [{choices}], got {text!r}")
    return text


def _check_unknown_keys(
    table: Mapping[str, Any],
    allowed: frozenset[str],
    prefix: str,
    *,
    strict: bool,
    collected: list[str],
) -> None:
    for key in sorted(table):
        if key not in allowed:
            full = f"{prefix}.{key}" if prefix else key
            msg = f"unknown config key: {full}"
            if strict:
                raise ConfigError(msg)
            collected.append(msg)
            warnings.warn(msg, UserWarning, stacklevel=3)


def is_loopback_host(host: str) -> bool:
    """Return True strictly for localhost or IPv4/IPv6 loopback addresses."""
    normalized = host.strip().lower().rstrip(".")
    if normalized == "localhost":
        return True
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    try:
        addr = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return False


def is_loopback_url(url: str) -> bool:
    """Return True if `url` parses cleanly and targets a loopback host."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if not parsed.hostname:
        return False
    return is_loopback_host(parsed.hostname)


def validate_base_url(
    url: str,
    name: str = "base_url",
    *,
    allow_cleartext: bool = False,
) -> str:
    """Validate an API base URL (no creds, http(s) only, https required off-loopback)."""
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise ConfigError(f"{name} must not contain whitespace or control characters")
    if not url:
        raise ConfigError(f"{name} must not be empty")

    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ConfigError(f"{name} is not a valid URL") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ConfigError(f"{name} scheme must be http or https, got {scheme!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ConfigError(f"{name} must not contain embedded credentials")
    if not parsed.hostname:
        raise ConfigError(f"{name} must include a hostname")
    if scheme == "http" and not is_loopback_host(parsed.hostname) and not allow_cleartext:
        raise ConfigError(
            f"{name} must use https:// for non-loopback hosts (got {parsed.hostname})"
        )
    return url.rstrip("/")


def parse_provider_spec(raw: str) -> tuple[str, str]:
    """Parse and validate `<vendor>:<model>` into `(canonical_vendor, model)`."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ConfigError("provider must not contain control characters")
    if ":" not in raw:
        raise ConfigError(f"provider must use <vendor>:<model> syntax, got {raw!r}")
    vendor_raw, model_raw = raw.split(":", 1)
    vendor = vendor_raw.strip().lower()
    vendor = VENDOR_ALIASES.get(vendor, vendor)
    if vendor not in KNOWN_VENDORS:
        choices = ", ".join(sorted(KNOWN_VENDORS))
        raise ConfigError(f"unknown provider vendor {vendor_raw!r}; expected one of [{choices}]")
    model = model_raw.strip()
    if not model and vendor not in CLI_VENDORS:
        raise ConfigError(f"provider {vendor!r} requires a non-empty model ID")
    return vendor, model


def _validate_provider_str(raw: Any, name: str = "provider") -> str:
    text = _require_str(raw, name).strip()
    if not text:
        return ""
    vendor, model = parse_provider_spec(text)
    return f"{vendor}:{model}"


def _parse_bool_env(raw: str, name: str) -> bool:
    norm = raw.strip().lower()
    if norm in _TRUE_STRS:
        return True
    if norm in _FALSE_STRS:
        return False
    raise ConfigError(f"{name} must be a boolean value (true/false/1/0), got {raw!r}")


def _parse_int_env(raw: str, name: str, lo: int, hi: int) -> int:
    text = raw.strip()
    if not text or not (text.isdigit() or (text.startswith("-") and text[1:].isdigit())):
        raise ConfigError(f"{name} must be an integer, got {raw!r}")
    val = int(text)
    if val < lo or val > hi:
        raise ConfigError(f"{name} must be between {lo} and {hi}, got {val}")
    return val


def _parse_loop(raw: Mapping[str, Any], *, strict: bool, collected: list[str]) -> LoopConfig:
    _check_unknown_keys(raw, _LOOP_KEYS, "loop", strict=strict, collected=collected)
    return LoopConfig(
        max_turns_drive=_require_int(raw.get("max_turns_drive", 12), "loop.max_turns_drive", 1, 40),
        max_turns_readonly=_require_int(
            raw.get("max_turns_readonly", 6), "loop.max_turns_readonly", 1, 20
        ),
        max_seconds_drive=_require_int(
            raw.get("max_seconds_drive", 120), "loop.max_seconds_drive", 10, 600
        ),
        max_seconds_readonly=_require_int(
            raw.get("max_seconds_readonly", 90), "loop.max_seconds_readonly", 10, 300
        ),
        max_new_tabs=_require_int(raw.get("max_new_tabs", 1), "loop.max_new_tabs", 0, 10),
        verify_typing=_require_bool(raw.get("verify_typing", False), "loop.verify_typing"),
        max_type_retries=_require_int(
            raw.get("max_type_retries", 2), "loop.max_type_retries", 0, 5
        ),
        max_identical_turns=_require_int(
            raw.get("max_identical_turns", 2), "loop.max_identical_turns", 1, 5
        ),
        max_tokens=_require_int(raw.get("max_tokens", 600), "loop.max_tokens", 128, 4096),
    )


def _parse_safety(raw: Mapping[str, Any], *, strict: bool, collected: list[str]) -> SafetyConfig:
    _check_unknown_keys(raw, _SAFETY_KEYS, "safety", strict=strict, collected=collected)
    confirmations = _require_bool(raw.get("confirmations", False), "safety.confirmations")
    if "confirm_close_quit" in raw:
        confirm_close_quit = _require_bool(raw["confirm_close_quit"], "safety.confirm_close_quit")
    else:
        confirm_close_quit = confirmations
    return SafetyConfig(
        drive_allowed=_require_bool(raw.get("drive_allowed", True), "safety.drive_allowed"),
        confirmations=confirmations,
        confirm_close_quit=confirm_close_quit,
        takeover_threshold_px=_require_int(
            raw.get("takeover_threshold_px", 48), "safety.takeover_threshold_px", 16, 400
        ),
    )


def _parse_voice(raw: Mapping[str, Any], *, strict: bool, collected: list[str]) -> VoiceConfig:
    _check_unknown_keys(raw, _VOICE_KEYS, "voice", strict=strict, collected=collected)
    stt_backend = _require_enum(
        raw.get("stt_backend", "superwhisper"), "voice.stt_backend", ALLOWED_STT_BACKENDS
    )
    max_seconds = _require_int(raw.get("max_seconds", 20), "voice.max_seconds", 5, 20)
    pause_ms = _require_int(raw.get("pause_ms", 1200), "voice.pause_ms", 600, 4000)
    handsfree_wake_word = _require_bool(
        raw.get("handsfree_wake_word", True), "voice.handsfree_wake_word"
    )
    raw_wake_words = raw.get("wake_words", list(DEFAULT_WAKE_WORDS))
    if not isinstance(raw_wake_words, list):
        raise ConfigError("voice.wake_words must be a list of strings")
    wake_words_list: list[str] = []
    for idx, item in enumerate(raw_wake_words):
        word = _require_str(item, f"voice.wake_words[{idx}]").strip()
        if not word:
            raise ConfigError(f"voice.wake_words[{idx}] must not be empty")
        wake_words_list.append(word)
    if handsfree_wake_word and not wake_words_list:
        raise ConfigError("voice.wake_words must not be empty when handsfree_wake_word is true")
    followup = _require_int(
        raw.get("handsfree_followup_s", 45), "voice.handsfree_followup_s", 5, 180
    )
    return VoiceConfig(
        stt_backend=stt_backend,
        max_seconds=max_seconds,
        pause_ms=pause_ms,
        handsfree_wake_word=handsfree_wake_word,
        wake_words=tuple(wake_words_list),
        handsfree_followup_s=followup,
    )


def _parse_providers(
    raw: Mapping[str, Any],
    *,
    allow_cleartext: bool,
    strict: bool,
    collected: list[str],
) -> ProvidersConfig:
    _check_unknown_keys(raw, _PROVIDERS_KEYS, "providers", strict=strict, collected=collected)
    codex_bin = _require_str(raw.get("codex_bin", ""), "providers.codex_bin").strip()
    if codex_bin and not Path(codex_bin).is_absolute():
        raise ConfigError("providers.codex_bin must be an absolute path when set")
    reasoning_effort = _require_str(
        raw.get("reasoning_effort", ""), "providers.reasoning_effort"
    ).strip()

    base_urls = dict(DEFAULT_BASE_URLS)
    if "base_urls" in raw:
        raw_urls = _require_table(raw["base_urls"], "providers.base_urls")
        _check_unknown_keys(
            raw_urls,
            ALLOWED_BASE_URL_KEYS,
            "providers.base_urls",
            strict=strict,
            collected=collected,
        )
        for key, value in raw_urls.items():
            if key not in ALLOWED_BASE_URL_KEYS:
                continue
            url_str = _require_str(value, f"providers.base_urls.{key}")
            base_urls[key] = validate_base_url(
                url_str,
                f"providers.base_urls.{key}",
                allow_cleartext=allow_cleartext,
            )

    ollama_cfg = OllamaConfig()
    if "ollama" in raw:
        raw_ollama = _require_table(raw["ollama"], "providers.ollama")
        _check_unknown_keys(
            raw_ollama, _OLLAMA_KEYS, "providers.ollama", strict=strict, collected=collected
        )
        if "think" in raw_ollama:
            think_val = raw_ollama["think"]
            if isinstance(think_val, bool):
                ollama_cfg = OllamaConfig(think=think_val)
            elif isinstance(think_val, list):
                models: list[str] = []
                for idx, item in enumerate(think_val):
                    model = _require_str(item, f"providers.ollama.think[{idx}]").strip()
                    if not model:
                        raise ConfigError(f"providers.ollama.think[{idx}] must not be empty")
                    models.append(model)
                ollama_cfg = OllamaConfig(think=tuple(models))
            else:
                raise ConfigError("providers.ollama.think must be a bool or list of model IDs")

    return ProvidersConfig(
        codex_bin=codex_bin,
        reasoning_effort=reasoning_effort,
        base_urls=base_urls,
        ollama=ollama_cfg,
    )


def load_config_from_mapping(
    raw: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    strict_unknown: bool = False,
) -> Config:
    """Validate a parsed TOML mapping and apply allowed environment overrides."""
    source_env = os.environ if env is None else env
    allow_cleartext = source_env.get("THINK_AND_DO_ALLOW_CLEARTEXT_BASE_URL", "") == "1"

    collected_warnings: list[str] = []
    _check_unknown_keys(
        raw, _TOP_LEVEL_KEYS, "", strict=strict_unknown, collected=collected_warnings
    )

    provider = _validate_provider_str(raw.get("provider", ""), "provider")
    language = _require_enum(raw.get("language", "en-US"), "language", ALLOWED_LANGUAGES)
    coord_space = _require_enum(
        raw.get("coord_space", "auto"), "coord_space", ALLOWED_COORD_SPACES
    )
    frames_per_turn = _require_int(raw.get("frames_per_turn", 1), "frames_per_turn", 1, 2)
    max_frame_width = _require_int(raw.get("max_frame_width", 1280), "max_frame_width", 640, 2560)
    jpeg_quality = _require_int(raw.get("jpeg_quality", 70), "jpeg_quality", 40, 95)
    app_response_timeout_s = _require_float(
        raw.get("app_response_timeout_s", 1.8), "app_response_timeout_s", 0.5, 10.0
    )

    loop_raw = _require_table(raw.get("loop", {}), "loop")
    safety_raw = _require_table(raw.get("safety", {}), "safety")
    voice_raw = _require_table(raw.get("voice", {}), "voice")
    providers_raw = _require_table(raw.get("providers", {}), "providers")

    loop_cfg = _parse_loop(loop_raw, strict=strict_unknown, collected=collected_warnings)
    safety_cfg = _parse_safety(safety_raw, strict=strict_unknown, collected=collected_warnings)
    voice_cfg = _parse_voice(voice_raw, strict=strict_unknown, collected=collected_warnings)
    providers_cfg = _parse_providers(
        providers_raw,
        allow_cleartext=allow_cleartext,
        strict=strict_unknown,
        collected=collected_warnings,
    )

    # Apply explicit environment overrides.
    if "THINK_AND_DO_PROVIDER" in source_env:
        provider = _validate_provider_str(
            source_env["THINK_AND_DO_PROVIDER"], "THINK_AND_DO_PROVIDER"
        )
    if "THINK_AND_DO_LANGUAGE" in source_env:
        language = _require_enum(
            source_env["THINK_AND_DO_LANGUAGE"], "THINK_AND_DO_LANGUAGE", ALLOWED_LANGUAGES
        )
    if "THINK_AND_DO_MAX_FRAME_WIDTH" in source_env:
        max_frame_width = _parse_int_env(
            source_env["THINK_AND_DO_MAX_FRAME_WIDTH"],
            "THINK_AND_DO_MAX_FRAME_WIDTH",
            640,
            2560,
        )
    if "THINK_AND_DO_CONFIRMATIONS" in source_env:
        confirmations = _parse_bool_env(
            source_env["THINK_AND_DO_CONFIRMATIONS"], "THINK_AND_DO_CONFIRMATIONS"
        )
        confirm_close_quit = (
            safety_cfg.confirm_close_quit if "confirm_close_quit" in safety_raw else confirmations
        )
        safety_cfg = SafetyConfig(
            drive_allowed=safety_cfg.drive_allowed,
            confirmations=confirmations,
            confirm_close_quit=confirm_close_quit,
            takeover_threshold_px=safety_cfg.takeover_threshold_px,
        )

    return Config(
        provider=provider,
        language=language,
        coord_space=coord_space,
        frames_per_turn=frames_per_turn,
        max_frame_width=max_frame_width,
        jpeg_quality=jpeg_quality,
        app_response_timeout_s=app_response_timeout_s,
        loop=loop_cfg,
        safety=safety_cfg,
        voice=voice_cfg,
        providers=providers_cfg,
        warnings=tuple(collected_warnings),
    )


def load_config(
    path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    strict_unknown: bool = False,
) -> Config:
    """Load config exclusively from explicit path, `THINK_AND_DO_CONFIG`, or `~/.config/...`."""
    source_env = os.environ if env is None else env
    explicit = path is not None
    if explicit:
        cfg_path = Path(path)
    elif source_env.get("THINK_AND_DO_CONFIG", "").strip():
        cfg_path = Path(source_env["THINK_AND_DO_CONFIG"].strip())
        explicit = True
    else:
        cfg_path = default_config_path()

    if not cfg_path.exists():
        if explicit:
            raise ConfigError(f"config file not found: {cfg_path}")
        return load_config_from_mapping({}, env=source_env, strict_unknown=strict_unknown)

    try:
        st = os.lstat(cfg_path)
    except OSError as exc:
        raise ConfigError(f"cannot stat config file {cfg_path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ConfigError(f"refusing symlink config file: {cfg_path}")
    if not stat.S_ISREG(st.st_mode):
        raise ConfigError(f"config path is not a regular file: {cfg_path}")

    try:
        raw_bytes = cfg_path.read_bytes()
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"failed to parse config file {cfg_path}: {exc}") from exc

    return load_config_from_mapping(parsed, env=source_env, strict_unknown=strict_unknown)


def write_env_key(path: Path, key: str, value: str) -> Path:
    """Atomically update a single `KEY=VALUE` entry in a `0600` env file without echoing."""
    if not key or not key.replace("_", "").isalnum() or key[0].isdigit():
        raise ConfigError(f"invalid environment variable name: {key!r}")
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ConfigError("secret value must not contain newline or NUL characters")

    ensure_private_dir(path.parent, mode=0o700, create_parents=True)
    lines: list[str] = []
    if path.exists():
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise ConfigError(f"refusing symlink env file: {path}")
        lines = path.read_text(encoding="utf-8").splitlines()

    replaced = False
    updated: list[str] = []
    prefix = f"{key}="
    for line in lines:
        if line.startswith(prefix):
            updated.append(f"{key}={value}")
            replaced = True
        else:
            updated.append(line)
    if not replaced:
        updated.append(f"{key}={value}")

    content = ("\n".join(updated) + "\n").encode("utf-8")
    return atomic_write_bytes(path, content, mode=0o600)


__all__ = [
    "ALLOWED_BASE_URL_KEYS",
    "ALLOWED_COORD_SPACES",
    "ALLOWED_LANGUAGES",
    "ALLOWED_STT_BACKENDS",
    "CLI_VENDORS",
    "Config",
    "ConfigError",
    "DEFAULT_BASE_URLS",
    "DEFAULT_CONFIG_REL",
    "DEFAULT_ENV_REL",
    "DEFAULT_WAKE_WORDS",
    "KNOWN_VENDORS",
    "LoopConfig",
    "OllamaConfig",
    "ProvidersConfig",
    "SafetyConfig",
    "VENDOR_ALIASES",
    "VoiceConfig",
    "default_config_path",
    "default_env_path",
    "is_loopback_host",
    "is_loopback_url",
    "load_config",
    "load_config_from_mapping",
    "parse_provider_spec",
    "validate_base_url",
    "write_env_key",
]
