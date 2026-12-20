"""Unit tests for credential, header, URL, and token redaction before truncation."""

from __future__ import annotations

from think_and_do.redact import (
    REDACTED,
    collect_secret_values,
    redact_text,
    redact_url,
    sanitize_error_message,
)


def test_exact_env_and_proxy_password_redaction_longest_first() -> None:
    env = {
        "OPENAI_API_KEY": "mySuperLongFakeSecretValue123",
        "CUSTOM_SECRET": "mySuperLong",
        "HTTPS_PROXY": "http://proxyuser:ProxyPass9999@proxy.invalid:3128",
        "SHORT_API_KEY": "1234567",  # below 8 chars, not collected literally
    }
    collected = collect_secret_values(env=env)
    assert collected[0] == "mySuperLongFakeSecretValue123"
    assert "ProxyPass9999" in collected
    assert "1234567" not in collected

    msg = "failed with mySuperLongFakeSecretValue123 via ProxyPass9999"
    out = redact_text(msg, env=env)
    assert "mySuperLong" not in out
    assert "ProxyPass9999" not in out
    assert out.count(REDACTED) == 2


def test_redact_before_truncation_never_leaks_prefix() -> None:
    secret = "sk-proj-fakeSecretPrefixDoNotLeak99999"
    raw = f"error: invalid key {secret} on attempt 1"
    out = redact_text(raw, max_len=24, env={})
    assert "sk-proj" not in out
    assert "fakeSecret" not in out
    assert len(out) == 24
    assert out.endswith("…")


def test_headers_urls_and_query_params_scrubbed() -> None:
    raw = (
        "Authorization: Bearer abc123def456; "
        "Proxy-Authorization: Basic dXNlcjpwYXNz; "
        "X-Custom-Auth: whatever; "
        "x-goog-api-key: somekeyvalue; "
        "https://user:pw@api.vendor.invalid:8443/v1/models?key=supersecret&alt=sse "
        "and token=deadbeef00112233"
    )
    out = redact_text(raw, env={})
    for leaked in ("abc123def456", "dXNlcjpwYXNz", "somekeyvalue", "supersecret", "deadbeef"):
        assert leaked not in out
    assert "https://[REDACTED]@api.vendor.invalid:8443/…" in out


def test_unknown_auth_scheme_and_json_secret_fields() -> None:
    raw = '{"Authorization": "CustomScheme opaqueTok987", "api_key": "value12345"}'
    out = redact_text(raw, env={})
    assert "opaqueTok987" not in out
    assert "value12345" not in out


def test_vendor_prefixes_jwt_and_opaque_tokens() -> None:
    tokens = [
        "sk-ant-fakeKeyValue123456789",
        "AIzaSyFakeGoogleKeyValue1234567",
        "vck_fakeVendorKey123456789",
        "xoxb-1234567890-abcdef",
        "ghp_fakeGithubToken1234567890abcd",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sigValue123456789",
        "aB1cD2eF3gH4iJ5kL6mN7oP8qR9sT0uV",
    ]
    for tok in tokens:
        assert tok not in redact_text(f"err={tok}", env={}), f"failed to redact {tok}"


def test_preserves_support_ids_and_uuids() -> None:
    raw = (
        "HTTP 500 req_01J9XK2B7Q8M9N0P1Q2R3S4T5U6V "
        "gen-1766232000-AbCdEf1234567890 "
        "cf-ray: 8a1b2c3d4e5f6789aabbccddeeff0011 "
        "trace=550e8400-e29b-41d4-a716-446655440000"
    )
    out = redact_text(raw, env={})
    assert "req_01J9XK2B7Q8M9N0P1Q2R3S4T5U6V" in out
    assert "gen-1766232000-AbCdEf1234567890" in out
    assert "8a1b2c3d4e5f6789aabbccddeeff0011" in out
    assert "550e8400-e29b-41d4-a716-446655440000" in out


def test_redact_url_and_sanitize_error_message() -> None:
    assert redact_url("https://api.example.invalid/v1/chat?k=1") == "https://api.example.invalid/…"
    assert redact_url("http://127.0.0.1:11434") == "http://127.0.0.1:11434"
    sanitized = sanitize_error_message("line1\n  line2   sk-fakeTestKey000011112222", max_len=40)
    assert "\n" not in sanitized
    assert "sk-fakeTestKey" not in sanitized
