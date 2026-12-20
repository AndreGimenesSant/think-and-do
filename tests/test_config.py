"""Unit tests for strict TOML config validation, URL policy, and env writes."""

from __future__ import annotations

import os
import stat
import warnings
from pathlib import Path

import pytest

from think_and_do.config import (
    ConfigError,
    default_config_path,
    is_loopback_host,
    is_loopback_url,
    load_config,
    load_config_from_mapping,
    parse_provider_spec,
    validate_base_url,
    write_env_key,
)


def test_default_config_has_no_default_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_config_path() == tmp_path / ".config/think-and-do/config.toml"
    cfg = load_config(env={})
    assert cfg.provider == ""
    assert cfg.parse_provider() is None
    assert cfg.language == "en-US"
    assert cfg.ui_lang == "en"
    assert cfg.voice.max_seconds == 20
    assert cfg.voice.wake_words == ("hey do", "think and do", "think")
    assert cfg.safety.confirmations is False
    assert cfg.safety.confirm_close_quit is False


def test_cwd_config_is_never_auto_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    workdir = tmp_path / "repo"
    workdir.mkdir()
    (workdir / "config.toml").write_text('provider = "openai:gpt-fake"\n', encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workdir)
    cfg = load_config(env={})
    assert cfg.provider == ""


def test_confirm_close_quit_defaults_to_confirmations_unless_explicit() -> None:
    c1 = load_config_from_mapping({"safety": {"confirmations": True}}, env={})
    assert c1.safety.confirmations is True
    assert c1.safety.confirm_close_quit is True

    c2 = load_config_from_mapping({"safety": {"confirmations": False}}, env={})
    assert c2.safety.confirmations is False
    assert c2.safety.confirm_close_quit is False

    c3 = load_config_from_mapping(
        {"safety": {"confirmations": False, "confirm_close_quit": True}},
        env={},
    )
    assert c3.safety.confirmations is False
    assert c3.safety.confirm_close_quit is True

    c4 = load_config_from_mapping(
        {"safety": {"confirmations": True, "confirm_close_quit": False}},
        env={},
    )
    assert c4.safety.confirmations is True
    assert c4.safety.confirm_close_quit is False


def test_provider_parsing_and_aliases() -> None:
    assert parse_provider_spec("antigravity:model-x") == ("agy", "model-x")
    assert parse_provider_spec("AGY:") == ("agy", "")
    assert parse_provider_spec("claude-code:") == ("claude-cli", "")
    assert parse_provider_spec("chatgpt:") == ("codex", "")
    assert parse_provider_spec("ollama:qwen3-vl:8b") == ("ollama", "qwen3-vl:8b")
    assert parse_provider_spec("fake:demo") == ("fake", "demo")

    with pytest.raises(ConfigError):
        parse_provider_spec("gemini:")
    with pytest.raises(ConfigError):
        parse_provider_spec("openai")
    with pytest.raises(ConfigError):
        parse_provider_spec("unknownvendor:model")


@pytest.mark.parametrize(
    "bad_mapping",
    [
        {"loop": {"max_turns_drive": "12"}},  # quoted int
        {"loop": {"max_turns_drive": True}},  # bool as int
        {"loop": {"max_turns_drive": 0}},
        {"loop": {"max_turns_drive": 41}},
        {"loop": {"verify_typing": "true"}},
        {"voice": {"max_seconds": 21}},  # hard cap 20
        {"voice": {"max_seconds": 4}},
        {"voice": {"stt_backend": "cloud"}},
        {"voice": {"handsfree_wake_word": True, "wake_words": []}},
        {"voice": {"wake_words": [""]}},
        {"frames_per_turn": 3},
        {"max_frame_width": 3000},
        {"jpeg_quality": 20},
        {"app_response_timeout_s": float("nan")},
        {"app_response_timeout_s": float("inf")},
        {"app_response_timeout_s": 0.1},
        {"language": "de-DE"},
        {"coord_space": "pct"},
        {"providers": {"codex_bin": "relative/codex"}},
        {"providers": {"ollama": {"think": "yes"}}},
    ],
)
def test_invalid_types_and_ranges_rejected(bad_mapping: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        load_config_from_mapping(bad_mapping, env={})


def test_base_url_validation_and_loopback() -> None:
    assert is_loopback_host("localhost")
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("127.0.0.42")
    assert is_loopback_host("::1")
    assert is_loopback_host("::ffff:127.0.0.1")
    assert not is_loopback_host("localhost.evil.example")
    assert not is_loopback_host("127.0.0.1.nip.io")
    assert is_loopback_url("http://127.0.0.1:11434/v1")
    assert not is_loopback_url("http://example.invalid/v1")

    assert validate_base_url("http://127.0.0.1:1234/v1/") == "http://127.0.0.1:1234/v1"
    assert validate_base_url("https://api.example.invalid/v1") == "https://api.example.invalid/v1"

    with pytest.raises(ConfigError, match="https://"):
        validate_base_url("http://api.example.invalid/v1")
    assert (
        validate_base_url("http://api.example.invalid/v1", allow_cleartext=True)
        == "http://api.example.invalid/v1"
    )
    with pytest.raises(ConfigError, match="credentials"):
        validate_base_url("https://user:pass@api.example.invalid/v1")
    with pytest.raises(ConfigError, match="scheme"):
        validate_base_url("file:///etc/passwd")
    with pytest.raises(ConfigError, match="whitespace"):
        validate_base_url("https://api.example.invalid/v1 path")


def test_unknown_keys_warn_or_error_strict() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cfg = load_config_from_mapping({"bogus": 1, "loop": {"typo": 2}}, env={})
    assert len(caught) == 2
    assert cfg.warnings == ("unknown config key: bogus", "unknown config key: loop.typo")

    with pytest.raises(ConfigError, match="unknown config key"):
        load_config_from_mapping({"bogus": 1}, env={}, strict_unknown=True)


def test_env_overrides_and_toml_file_load(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        'provider = ""\nlanguage = "pt-BR"\n[safety]\nconfirmations = false\n',
        encoding="utf-8",
    )
    cfg = load_config(
        cfg_file,
        env={
            "THINK_AND_DO_PROVIDER": "gemini:fake-vision",
            "THINK_AND_DO_MAX_FRAME_WIDTH": "1600",
            "THINK_AND_DO_CONFIRMATIONS": "true",
        },
    )
    assert cfg.provider == "gemini:fake-vision"
    assert cfg.ui_lang == "pt"
    assert cfg.max_frame_width == 1600
    assert cfg.safety.confirmations is True
    assert cfg.safety.confirm_close_quit is True

    # Symlink config refused.
    link = tmp_path / "link.toml"
    link.symlink_to(cfg_file)
    with pytest.raises(ConfigError, match="symlink"):
        load_config(link, env={})

    # Explicit missing config refused.
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.toml", env={})

    # Invalid boolean env rejected.
    with pytest.raises(ConfigError):
        load_config(cfg_file, env={"THINK_AND_DO_CONFIRMATIONS": "maybe"})


def test_write_env_key_atomic_0600_and_updates_in_place(tmp_path: Path) -> None:
    env_file = tmp_path / "cfg" / "env"
    write_env_key(env_file, "OPENAI_API_KEY", "sk-firstFakeValue123")
    write_env_key(env_file, "GEMINI_API_KEY", "AIzaFakeValue456789")
    write_env_key(env_file, "OPENAI_API_KEY", "sk-secondFakeValue99")

    assert stat.S_IMODE(os.lstat(env_file).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(env_file.parent).st_mode) == 0o700
    lines = env_file.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "OPENAI_API_KEY=sk-secondFakeValue99",
        "GEMINI_API_KEY=AIzaFakeValue456789",
    ]

    with pytest.raises(ConfigError):
        write_env_key(env_file, "BAD_KEY", "line1\nline2")
    with pytest.raises(ConfigError):
        write_env_key(env_file, "1BAD", "value")
