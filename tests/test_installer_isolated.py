"""Isolated temporary-HOME tests for install.sh and uninstall.sh helpers."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

from think_and_do.config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "omarchy" / "install.sh"
UNINSTALL_SCRIPT = REPO_ROOT / "scripts" / "omarchy" / "uninstall.sh"


def _install_helpers_source() -> str:
    """Return install.sh content up to `# Main` so helpers run without side effects."""
    lines = INSTALL_SCRIPT.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    for line in lines:
        if line.strip() == "# Main":
            break
        # Rewrite BASH_SOURCE-based REPO_DIR when piped into `bash -s`.
        if line.startswith('REPO_DIR="$(cd'):
            out.append(f'REPO_DIR="{REPO_ROOT}"')
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def _make_stub(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_with_helpers(
    tmp_path: Path,
    snippet: str,
    *,
    extra_bins: dict[str, str] | None = None,
    lang: str = "en_US.UTF-8",
) -> subprocess.CompletedProcess[str]:
    fake_home = tmp_path / "home"
    fake_run = tmp_path / "run"
    stub_bin = tmp_path / "stubs"
    fake_home.mkdir(parents=True, exist_ok=True)
    fake_run.mkdir(mode=0o700, parents=True, exist_ok=True)
    stub_bin.mkdir(parents=True, exist_ok=True)
    for name, body in (extra_bins or {}).items():
        _make_stub(stub_bin, name, body)

    env = {
        "HOME": str(fake_home),
        "XDG_RUNTIME_DIR": str(fake_run),
        "PATH": f"{stub_bin}:/usr/bin:/bin",
        "LANG": lang,
        "TERM": "dumb",
    }
    script = _install_helpers_source() + "\n" + snippet + "\n"
    return subprocess.run(
        ["bash", "-s"],
        input=script,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_non_interactive_wizard_writes_valid_empty_provider_config(tmp_path: Path):
    # Hide system AI CLIs so auto-detect finds none and writes provider = "".
    hermetic_bin = tmp_path / "hermetic_bin"
    hermetic_bin.mkdir(parents=True, exist_ok=True)
    for tool in ("mkdir", "chmod", "cat", "grep", "head", "touch", "mv", "rm", "cp", "sed"):
        for candidate in (Path("/usr/bin") / tool, Path("/bin") / tool):
            if candidate.exists():
                (hermetic_bin / tool).symlink_to(candidate)
                break

    fake_home = tmp_path / "home"
    fake_run = tmp_path / "run"
    fake_home.mkdir(parents=True, exist_ok=True)
    fake_run.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {
        "HOME": str(fake_home),
        "XDG_RUNTIME_DIR": str(fake_run),
        "PATH": str(hermetic_bin),
        "LANG": "pt_BR.UTF-8",
        "TERM": "dumb",
    }
    script = (
        _install_helpers_source()
        + "\nNON_INTERACTIVE=1\nCONFIGURE_ONLY=0\nrun_setup_wizard\n"
    )
    res = subprocess.run(
        ["/bin/bash", "-s"],
        input=script,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout

    cfg_dir = fake_home / ".config" / "think-and-do"
    cfg_file = cfg_dir / "config.toml"
    assert cfg_file.exists()
    assert stat.S_IMODE(cfg_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600

    cfg = load_config(str(cfg_file))
    assert cfg.provider == ""
    assert cfg.language == "pt-BR"
    assert cfg.voice.stt_backend == "none"
    assert cfg.voice.max_seconds == 20
    assert cfg.safety.confirm_close_quit is True


def test_non_interactive_wizard_autodetects_agy_without_default_model(tmp_path: Path):
    res = _run_with_helpers(
        tmp_path,
        "NON_INTERACTIVE=1\nCONFIGURE_ONLY=0\nrun_setup_wizard\n",
        extra_bins={"agy": "exit 0"},
        lang="en_US.UTF-8",
    )
    assert res.returncode == 0, res.stderr or res.stdout
    cfg = load_config(str(tmp_path / "home" / ".config" / "think-and-do" / "config.toml"))
    assert cfg.provider == "agy:"
    assert cfg.language == "en-US"


def test_save_env_var_strips_newlines_replaces_atomically_and_sets_0600(tmp_path: Path):
    snippet = (
        "save_env_var GEMINI_API_KEY $'first\\r\\nline'\n"
        "save_env_var OPENAI_API_KEY 'second_val'\n"
        "save_env_var GEMINI_API_KEY 'updated_val'\n"
        "has_saved_env_var GEMINI_API_KEY\n"
    )
    res = _run_with_helpers(tmp_path, snippet)
    assert res.returncode == 0, res.stderr or res.stdout

    env_file = tmp_path / "home" / ".config" / "think-and-do" / "env"
    assert env_file.exists()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    lines = env_file.read_text(encoding="utf-8").splitlines()
    assert lines == ["OPENAI_API_KEY=second_val", "GEMINI_API_KEY=updated_val"]


def test_validate_local_or_https_url(tmp_path: Path):
    snippet = "\n".join(
        [
            "for u in "
            "'https://api.example.com/v1' "
            "'http://127.0.0.1:11434/v1' "
            "'http://localhost:1234/v1' "
            "'http://[::1]:8080/v1'; do",
            '  validate_local_or_https_url "$u" || { echo "REJECTED:$u"; exit 1; }',
            "done",
            "for u in "
            "'http://api.example.com/v1' "
            "'https://user:pass@api.example.com/v1' "
            "'file:///etc/passwd'; do",
            '  if validate_local_or_https_url "$u"; then echo "ACCEPTED:$u"; exit 1; fi',
            "done",
        ]
    )
    res = _run_with_helpers(tmp_path, snippet)
    assert res.returncode == 0, res.stderr or res.stdout


def test_install_systemd_service_hardened_and_tcp_free(tmp_path: Path):
    log_file = tmp_path / "systemctl.log"
    res = _run_with_helpers(
        tmp_path,
        "install_systemd_service\n",
        extra_bins={
            "systemctl": f'printf "%s\\n" "$*" >> "{log_file}"',
        },
    )
    assert res.returncode == 0, res.stderr or res.stdout

    unit_path = tmp_path / "home" / ".config" / "systemd" / "user" / "think-and-do-brain.service"
    assert unit_path.exists()
    unit = unit_path.read_text(encoding="utf-8")
    assert "ExecStart=%h/.local/bin/think-and-do serve" in unit
    assert "EnvironmentFile=-%h/.config/think-and-do/env" in unit
    assert "UMask=0077" in unit
    assert "NoNewPrivileges=true" in unit
    assert "--host" not in unit
    assert "--port" not in unit

    state_dir = tmp_path / "home" / ".local" / "state" / "think-and-do"
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert "--user daemon-reload" in calls
    assert "--user enable think-and-do-brain.service" in calls
    assert "--user restart think-and-do-brain.service" in calls


def test_install_hyprland_bindings_validates_and_rolls_back_on_error(tmp_path: Path):
    fake_home = tmp_path / "home"
    hypr_dir = fake_home / ".config" / "hypr"
    hypr_dir.mkdir(parents=True, exist_ok=True)
    bindings = hypr_dir / "bindings.lua"
    original = '-- existing user binding\no.bind("SUPER + RETURN", "Terminal", "foot")\n'
    bindings.write_text(original, encoding="utf-8")

    # 1. Rollback when hyprctl configerrors reports an error.
    res_fail = _run_with_helpers(
        tmp_path,
        "install_hyprland_bindings\n",
        extra_bins={
            "luac": "exit 0",
            "hyprctl": (
                'if [ "${1:-}" = "configerrors" ]; then '
                'echo "bindings.lua: bad syntax"; else exit 0; fi'
            ),
        },
    )
    assert res_fail.returncode != 0
    assert bindings.read_text(encoding="utf-8") == original
    assert list((tmp_path / "run" / "think-and-do").glob("bindings.lua.bak.*")) == []

    # 2. Success appends both bindings and removes temporary backup.
    res_ok = _run_with_helpers(
        tmp_path,
        "install_hyprland_bindings\n",
        extra_bins={
            "luac": "exit 0",
            "hyprctl": "exit 0",
        },
    )
    assert res_ok.returncode == 0, res_ok.stderr or res_ok.stdout
    updated = bindings.read_text(encoding="utf-8")
    assert original in updated
    assert "io.thinkanddo.app:think-and-do-stop" in updated
    assert f"{fake_home}/.local/bin/think-and-do-voice toggle" in updated
    assert list((tmp_path / "run" / "think-and-do").glob("bindings.lua.bak.*")) == []


def test_uninstall_isolated_home_preserves_user_config_and_calls_stop_order(tmp_path: Path):
    fake_home = tmp_path / "home"
    bin_dir = fake_home / ".local" / "bin"
    cfg_dir = fake_home / ".config" / "think-and-do"
    hypr_dir = fake_home / ".config" / "hypr"
    systemd_dir = fake_home / ".config" / "systemd" / "user"
    app_dir = fake_home / ".local" / "share" / "applications"
    plugin_dir = fake_home / ".config" / "omarchy" / "plugins" / "andregimenessant.think-and-do"
    stub_bin = tmp_path / "stubs"
    for d in (bin_dir, cfg_dir, hypr_dir, systemd_dir, app_dir, plugin_dir, stub_bin):
        d.mkdir(parents=True, exist_ok=True)

    log_file = tmp_path / "calls.log"
    _make_stub(bin_dir, "think-and-do-voice", f'printf "voice:%s\\n" "$*" >> "{log_file}"')
    _make_stub(bin_dir, "think-and-do-linux", f'printf "linux:%s\\n" "$*" >> "{log_file}"')
    _make_stub(bin_dir, "think-and-do", "exit 0")
    _make_stub(stub_bin, "systemctl", f'printf "systemctl:%s\\n" "$*" >> "{log_file}"')
    _make_stub(stub_bin, "omarchy", f'printf "omarchy:%s\\n" "$*" >> "{log_file}"')

    (systemd_dir / "think-and-do-brain.service").write_text("[Unit]\n", encoding="utf-8")
    (app_dir / "io.thinkanddo.app.desktop").write_text("[Desktop Entry]\n", encoding="utf-8")
    (plugin_dir / "manifest.json").write_text("{}\n", encoding="utf-8")
    (cfg_dir / "config.toml").write_text('provider = ""\n', encoding="utf-8")
    (cfg_dir / "env").write_text("GEMINI_API_KEY=dummy\n", encoding="utf-8")
    (hypr_dir / "bindings.lua").write_text("-- keep me\n", encoding="utf-8")

    env = {
        "HOME": str(fake_home),
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        "PATH": f"{stub_bin}:/usr/bin:/bin",
        "TERM": os.environ.get("TERM", "dumb"),
    }
    res = subprocess.run(
        ["bash", str(UNINSTALL_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout

    # Removed artifacts.
    assert not (bin_dir / "think-and-do").exists()
    assert not (bin_dir / "think-and-do-linux").exists()
    assert not (bin_dir / "think-and-do-voice").exists()
    assert not (systemd_dir / "think-and-do-brain.service").exists()
    assert not (app_dir / "io.thinkanddo.app.desktop").exists()
    assert not plugin_dir.exists()

    # Preserved user data.
    assert (cfg_dir / "config.toml").exists()
    assert (cfg_dir / "env").exists()
    assert (hypr_dir / "bindings.lua").exists()

    # Ordering verified.
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls.index("voice:handsfree-stop") < calls.index("linux:--quit")
    assert calls.index("voice:queue-clear") < calls.index("linux:--quit")
    assert "omarchy:plugin disable andregimenessant.think-and-do" in calls
