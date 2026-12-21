"""Invariant tests for Omarchy plugin manifest, BarWidget.qml, and install/uninstall scripts."""

from __future__ import annotations

import json
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = REPO_ROOT / "plugin" / "omarchy" / "manifest.json"
QML_PATH = REPO_ROOT / "plugin" / "omarchy" / "BarWidget.qml"
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "omarchy" / "install.sh"
UNINSTALL_SCRIPT = REPO_ROOT / "scripts" / "omarchy" / "uninstall.sh"
VOICE_SCRIPT = REPO_ROOT / "scripts" / "omarchy" / "think-and-do-voice"


def _extract_qml_blocks(source: str, type_name: str) -> list[str]:
    """Return balanced `{ ... }` body strings for each `TypeName { ... }` declaration."""
    pattern = re.compile(rf"\b{re.escape(type_name)}\s*\{{")
    blocks: list[str] = []
    pos = 0
    while True:
        match = pattern.search(source, pos)
        if not match:
            break
        start = match.end() - 1
        depth = 0
        i = start
        in_str: str | None = None
        while i < len(source):
            ch = source[i]
            if in_str:
                if ch == "\\":
                    i += 2
                    continue
                if ch == in_str:
                    in_str = None
            else:
                if ch in ('"', "'"):
                    in_str = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        blocks.append(source[start : i + 1])
                        break
            i += 1
        pos = match.end()
    return blocks


def test_manifest_schema():
    data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert data["schemaVersion"] == 1
    assert data["id"] == "andregimenessant.think-and-do"
    assert data["author"] == "AndreGimenesSant"
    assert data["license"] == "MIT"
    assert data["kinds"] == ["bar-widget"]
    assert data["entryPoints"]["barWidget"] == "BarWidget.qml"
    assert data["barWidget"]["allowMultiple"] is False
    assert data["barWidget"]["defaultSection"] == "right"
    desc = data["description"].lower()
    for mode in ("drive", "guide", "answer"):
        assert mode in desc


def test_qml_plaintext_3mode_approve_and_theme_invariants():
    qml = QML_PATH.read_text(encoding="utf-8")

    # Zero legacy names, personal paths, or legacy flags/fields.
    assert "skydive" not in qml.lower()
    assert "--confirm" not in qml
    assert "pending_confirm" not in qml
    assert "pendingConfirm" not in qml
    assert "confirm_id" not in qml
    assert "s.commands" not in qml
    assert "/home/" not in qml

    # Every Text block must declare textFormat: Text.PlainText.
    text_blocks = _extract_qml_blocks(qml, "Text")
    assert len(text_blocks) >= 15
    for idx, block in enumerate(text_blocks):
        assert "textFormat: Text.PlainText" in block, f"Text block #{idx} missing PlainText"

    # 3-mode selector (Drive / Guide / Answer).
    for token in (
        'setAgentMode("drive")',
        'setAgentMode("guide")',
        'setAgentMode("answer")',
        's.mode === "answer"',
        'root.agentMode === "answer"',
        "(parent.width - Style.space(16)) / 3",
    ):
        assert token in qml

    # tad.ipc/1 approval & error_code quota banner.
    for token in (
        '"--approve"',
        "s.pending_approval",
        "pendingApproval.approval_id",
        "pendingApproval.step_summary",
        "pendingApproval.risk_category",
        "s.error_code",
        "s.steps_total",
        "provider_quota_exceeded",
        "provider_auth_failed",
        "provider_unconfigured",
        "d.step_num",
    ):
        assert token in qml

    # Notch-safe positioning, 2D opposite-quadrant dodging, click-through mask, Listening badge.
    for token in (
        "var topSafe = Style.space(44)",
        "pt.x < 0.45",
        "pt.x > 0.55",
        "pt.y < 0.45",
        "pt.y > 0.55",
        "Behavior on x",
        "Behavior on y",
        "enabled: companionPill.posInitialized",
        "Style.duration(320)",
        "Easing.OutCubic",
        "visible: root.handsFree && !root.recording",
        'tr("Listening", "Ouvindo")',
        "mask: Region {}",
        "mask: Region { item: orbColumn }",
        "Commons.Color.popups.background",
        "Commons.Color.popups.border",
        "Commons.Color.popups.text",
        "expectsReply",
        "s.expects_reply",
        "s.last_phase",
        "Reply by voice or text",
        "Responda falando ou digitando",
        "#f9e2af",
    ):
        assert token in qml

    # Ensure no hardcoded dark slate popup bubble or answer card colors crept back in.
    assert 'color: "#0f172a"' not in qml
    assert 'color: "#f8fafc"' not in qml


def test_qmllint_if_available():
    qmllint = shutil.which("qmllint") or shutil.which("qmllint6")
    if qmllint is None:
        pytest.skip("qmllint not installed")
    res = subprocess.run([qmllint, str(QML_PATH)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr or res.stdout


def test_scripts_executable_and_syntax():
    for path in (INSTALL_SCRIPT, UNINSTALL_SCRIPT, VOICE_SCRIPT):
        assert path.exists(), f"missing {path}"
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode & 0o111, f"{path} is not executable"

    for script in (INSTALL_SCRIPT, UNINSTALL_SCRIPT):
        res = subprocess.run(
            ["bash", "-n", str(script)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr or res.stdout


def test_install_and_uninstall_hardening_invariants():
    install_txt = INSTALL_SCRIPT.read_text(encoding="utf-8")
    uninstall_txt = UNINSTALL_SCRIPT.read_text(encoding="utf-8")

    # Single crate memory-safe build + target cleanup.
    assert "crates/think-and-do-linux/Cargo.toml" in install_txt
    assert "-j2" in install_txt
    assert "crates/think-and-do-linux/target" in install_txt
    assert "clients/Cargo.toml" not in install_txt

    # Unix-socket systemd hardening, zero TCP flags/ports.
    assert "UMask=0077" in install_txt
    assert "NoNewPrivileges=true" in install_txt
    assert "ExecStart=%h/.local/bin/think-and-do serve" in install_txt
    assert "--host" not in install_txt
    assert "--port" not in install_txt
    assert "8765" not in install_txt

    # Zero hardcoded default models anywhere in install.sh.
    for forbidden_model in (
        "gemini-2.5-flash",
        "gpt-4.1-mini",
        "claude-sonnet-4-6",
        "google/gemini-2.5-flash",
        "qwen2.5-vl-7b-instruct",
        "qwen2.5vl:7b",
        '"sonnet"',
    ):
        assert forbidden_model not in install_txt

    # Dynamic agy models wizard + bindings backup/rollback validation + plugin source.
    for token in (
        "agy models",
        "plugin/omarchy/manifest.json",
        "plugin/omarchy/BarWidget.qml",
        "luac -p",
        "hyprctl configerrors",
        "hyprctl reload",
        "SUPER + SHIFT + Escape",
        "SUPER + SHIFT + V",
    ):
        assert token in install_txt

    # Uninstall stops voice workers and queue watcher before quitting host.
    for token in ("handsfree-stop", "queue-clear", "--quit", "manifest.json", "XDG_RUNTIME_DIR"):
        assert token in uninstall_txt
    assert uninstall_txt.index("handsfree-stop") < uninstall_txt.index("--quit")
    assert uninstall_txt.index("queue-clear") < uninstall_txt.index("--quit")


def test_clean_room_no_personal_or_legacy_strings():
    cgnat_ip_re = re.compile(
        r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"
    )
    home_user_re = re.compile(r"/home/[a-zA-Z0-9._-]+/")
    for path in (MANIFEST_PATH, QML_PATH, INSTALL_SCRIPT, UNINSTALL_SCRIPT, VOICE_SCRIPT):
        txt = path.read_text(encoding="utf-8")
        assert "skydive" not in txt.lower(), f"legacy name in {path}"
        assert not home_user_re.search(txt), f"personal path in {path}"
        assert not cgnat_ip_re.search(txt), f"private RFC6598 IP in {path}"
        assert "8765" not in txt, f"legacy TCP port in {path}"
