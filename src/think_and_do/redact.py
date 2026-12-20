"""Secret, token, credential, and URL scrubbing before truncation."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from urllib.parse import urlsplit

REDACTED = "[REDACTED]"
MIN_SECRET_LEN = 8

EXPLICIT_SECRET_ENV_VARS: frozenset[str] = frozenset(
    {
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_COMPATIBLE_API_KEY",
    }
)

_SECRET_ENV_SUFFIX_RE = re.compile(
    r"(?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN|SECRET_KEY|CLIENT_SECRET|"
    r"PASSWORD|PASSWD|PRIVATE_KEY|BEARER_TOKEN|API_TOKEN|ACCESS_KEY)$",
    re.IGNORECASE,
)

_PROXY_ENV_VARS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

# Header redaction: matches plain `Authorization: Bearer ...` and JSON `"Authorization": "..."`
_AUTH_HEADER_RE = re.compile(
    r'(?i)(["\']?(?:proxy-)?authorization["\']?\s*[:=]\s*)(?:"([^"\r\n]+)"|\'([^\'\r\n]+)\'|([^\r\n,;}\]]+))'
)
_API_HEADER_RE = re.compile(
    r'(?i)(["\']?(?:x-api-key|x-goog-api-key|api-key|x-auth-token|cookie|set-cookie)["\']?\s*[:=]\s*)'
    r'(?:"([^"\r\n]+)"|\'([^\'\r\n]+)\'|([^\r\n,;}\]]+))'
)

# URLs: strip credentials and path/query/fragment to avoid leaking query-string tokens.
_URL_RE = re.compile(
    r"""(?i)\b([a-z][a-z0-9+.-]{1,15})://([^\s"'<>\]\)]+)"""
)

# Standalone query parameters or key=value / JSON key:value secrets.
_SENSITIVE_PARAM_NAMES = (
    r"(?:api[_-]?key|apikey|x-api-key|x-goog-api-key|access[_-]?token|"
    r"refresh[_-]?token|id[_-]?token|auth[_-]?token|token|auth|"
    r"x-amz-signature|x-goog-signature|signature|sig|client[_-]?secret|"
    r"secret|password|passwd|credential|bearer)"
)
_QUERY_SECRET_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9_-])({_SENSITIVE_PARAM_NAMES})\s*=\s*([^\s&\"'<>\]\),;]+)"
)
_JSON_SECRET_RE = re.compile(
    rf'(?i)(["\']{_SENSITIVE_PARAM_NAMES}["\']\s*:\s*)(?:"([^"\r\n]*)"|\'([^\'\r\n]*)\')'
)

# Known vendor token formats.
_VENDOR_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|sk-[A-Za-z0-9_-]{12,}"
    r"|AIza[0-9A-Za-z_-]{16,}"
    r"|vck_[0-9A-Za-z_-]{12,}"
    r"|xox[a-z]-[0-9A-Za-z-]{10,}"
    r"|gh[pousr]_[0-9A-Za-z]{16,}"
    r"|github_pat_[0-9A-Za-z_]{16,}"
    r")"
)

# Support IDs that must remain readable for troubleshooting.
_SUPPORT_ID_RE = re.compile(
    r"(?i)^(?:req|request|gen|resp|msg|trace|job|bat|apr|sess|call|chatcmpl)[-_][A-Za-z0-9_-]+$"
)
_UUID_RE = re.compile(
    r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_CF_RAY_PREFIX_RE = re.compile(r"(?i)cf-ray[\"']?\s*[:=]\s*[\"']?$")
_OPAQUE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])[A-Za-z0-9+/_-]{28,}={0,2}(?![A-Za-z0-9_/-])"
)
_HEX_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{32,}$")


def collect_secret_values(
    env: Mapping[str, str] | None = None,
    extra_secrets: Iterable[str] = (),
) -> list[str]:
    """Collect distinct secret values (len >= 8) ordered longest-first for safe scrubbing."""
    source_env = os.environ if env is None else env
    found: set[str] = set()

    for key, raw_val in source_env.items():
        if not raw_val:
            continue
        if (
            key in EXPLICIT_SECRET_ENV_VARS or _SECRET_ENV_SUFFIX_RE.search(key)
        ) and len(raw_val) >= MIN_SECRET_LEN:
            found.add(raw_val)
        if key in _PROXY_ENV_VARS:
            try:
                parsed = urlsplit(raw_val)
            except ValueError:
                continue
            if parsed.password and len(parsed.password) >= MIN_SECRET_LEN:
                found.add(parsed.password)

    for item in extra_secrets:
        if item and len(item) >= MIN_SECRET_LEN:
            found.add(item)

    return sorted(found, key=len, reverse=True)


def redact_url(url: str) -> str:
    """Strip credentials, paths, query strings, and fragments from a URL."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return f"{REDACTED}"
    if not parsed.scheme or not parsed.hostname:
        return f"{REDACTED}"

    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    has_tail = bool((parsed.path and parsed.path != "/") or parsed.query or parsed.fragment)
    tail = "/…" if has_tail else (parsed.path if parsed.path == "/" else "")
    if parsed.username is not None or parsed.password is not None:
        return f"{parsed.scheme}://{REDACTED}@{host}{port}{tail}"
    return f"{parsed.scheme}://{host}{port}{tail}"


def _replace_url_match(match: re.Match[str]) -> str:
    scheme = match.group(1)
    rest = match.group(2)
    # Trim trailing prose punctuation that is not part of the URL.
    trailing = ""
    while rest and rest[-1] in ".,;:!?":
        trailing = rest[-1] + trailing
        rest = rest[:-1]
    full = f"{scheme}://{rest}"
    return redact_url(full) + trailing


def _replace_header_match(match: re.Match[str]) -> str:
    prefix = match.group(1)
    if match.group(2) is not None:
        return f'{prefix}"{REDACTED}"'
    if match.group(3) is not None:
        return f"{prefix}'{REDACTED}'"
    return f"{prefix}{REDACTED}"


def _replace_json_secret_match(match: re.Match[str]) -> str:
    prefix = match.group(1)
    if match.group(2) is not None:
        return f'{prefix}"{REDACTED}"'
    return f"{prefix}'{REDACTED}'"


def _looks_like_opaque_secret(token: str, preceding_text: str) -> bool:
    if token == REDACTED:
        return False
    if _SUPPORT_ID_RE.match(token) or _UUID_RE.match(token):
        return False
    if _CF_RAY_PREFIX_RE.search(preceding_text[-24:]):
        return False
    stripped = token.strip("=")
    if len(stripped) < 28:
        return False
    # Avoid matching plain absolute filesystem paths (e.g. usr/share/...).
    if token.startswith("/"):
        return False
    if _HEX_TOKEN_RE.match(stripped):
        return True
    has_upper = any(c.isupper() for c in stripped)
    has_lower = any(c.islower() for c in stripped)
    has_digit = any(c.isdigit() for c in stripped)
    has_b64_sym = any(c in "+/=" for c in token)
    if has_b64_sym and (has_digit or (has_upper and has_lower)):
        return True
    return has_upper and has_lower and has_digit


def _scrub_opaque_tokens(text: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        token = match.group(0)
        preceding = text[max(0, match.start() - 24) : match.start()]
        if _looks_like_opaque_secret(token, preceding):
            return REDACTED
        return token

    return _OPAQUE_TOKEN_RE.sub(_sub, text)


def redact_text(
    text: str,
    *,
    max_len: int | None = None,
    env: Mapping[str, str] | None = None,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Scrub secrets, headers, URLs, and opaque tokens BEFORE optional truncation."""
    if not text:
        return ""

    result = text
    for secret in collect_secret_values(env=env, extra_secrets=extra_secrets):
        if secret in result:
            result = result.replace(secret, REDACTED)

    result = _AUTH_HEADER_RE.sub(_replace_header_match, result)
    result = _API_HEADER_RE.sub(_replace_header_match, result)
    result = _URL_RE.sub(_replace_url_match, result)
    result = _QUERY_SECRET_RE.sub(lambda m: f"{m.group(1)}={REDACTED}", result)
    result = _JSON_SECRET_RE.sub(_replace_json_secret_match, result)
    result = _VENDOR_TOKEN_RE.sub(REDACTED, result)
    result = _scrub_opaque_tokens(result)

    if max_len is not None:
        if max_len <= 0:
            return ""
        if len(result) > max_len:
            if max_len == 1:
                return "…"
            return result[: max_len - 1] + "…"
    return result


def sanitize_error_message(
    msg: str,
    *,
    max_len: int = 300,
    env: Mapping[str, str] | None = None,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Collapse newlines, redact secrets, and bound error text length."""
    single_line = " ".join(msg.split())
    return redact_text(single_line, max_len=max_len, env=env, extra_secrets=extra_secrets)


__all__ = [
    "EXPLICIT_SECRET_ENV_VARS",
    "MIN_SECRET_LEN",
    "REDACTED",
    "collect_secret_values",
    "redact_text",
    "redact_url",
    "sanitize_error_message",
]
