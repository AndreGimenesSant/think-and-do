"""Unit tests for runtime directory security, atomic writes, and log rotation."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from think_and_do.runtime import (
    DEFAULT_LOG_MAX_BYTES,
    RuntimeDirError,
    append_log_line,
    atomic_write_bytes,
    atomic_write_json,
    ensure_private_dir,
    ensure_runtime_layout,
    read_json_file,
    resolve_runtime_dir,
    sweep_ephemeral_frames,
)


def test_resolve_runtime_dir_requires_xdg_runtime_dir() -> None:
    with pytest.raises(RuntimeDirError):
        resolve_runtime_dir(env={})
    with pytest.raises(RuntimeDirError):
        resolve_runtime_dir(env={"XDG_RUNTIME_DIR": "   "})
    with pytest.raises(RuntimeDirError):
        resolve_runtime_dir(env={"XDG_RUNTIME_DIR": "relative/path"})


def test_resolve_runtime_dir_appends_namespace(tmp_path: Path) -> None:
    resolved = resolve_runtime_dir(env={"XDG_RUNTIME_DIR": str(tmp_path)})
    assert resolved == tmp_path / "think-and-do"


def test_ensure_runtime_layout_creates_0700_dirs_and_tightens_perms(tmp_path: Path) -> None:
    xdg = tmp_path / "xdg"
    xdg.mkdir(mode=0o755)
    root = xdg / "think-and-do"
    root.mkdir(mode=0o755)  # intentionally loose

    paths = ensure_runtime_layout(env={"XDG_RUNTIME_DIR": str(xdg)})
    for d in (paths.root, paths.ephemeral_frames, paths.logs):
        assert d.is_dir()
        assert stat.S_IMODE(os.lstat(d).st_mode) == 0o700


def test_ensure_private_dir_rejects_symlink(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)

    with pytest.raises(RuntimeDirError, match="symlink"):
        ensure_private_dir(link_dir)


def test_ensure_private_dir_rejects_wrong_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "owned"
    target.mkdir(mode=0o700)
    real_fstat = os.fstat

    class FakeStat:
        def __init__(self, st: os.stat_result) -> None:
            self._st = st
            self.st_uid = os.getuid() + 1000

        def __getattr__(self, name: str) -> object:
            return getattr(self._st, name)

    monkeypatch.setattr(os, "fstat", lambda fd: FakeStat(real_fstat(fd)))
    with pytest.raises(RuntimeDirError, match="owned by uid"):
        ensure_private_dir(target)


def test_atomic_write_json_mode_0600_and_rejects_nan(tmp_path: Path) -> None:
    target = tmp_path / "desktop.json"
    atomic_write_json(target, {"running": True, "mode": "drive", "label": "ação"})
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600
    assert read_json_file(target) == {"running": True, "mode": "drive", "label": "ação"}

    # Symlink target must be refused.
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(RuntimeDirError, match="symlink"):
        atomic_write_bytes(link, b"{}")

    # NaN must fail cleanly without leaving partial files.
    nan_target = tmp_path / "nan.json"
    with pytest.raises(ValueError):
        atomic_write_json(nan_target, {"x": float("nan")})
    assert not nan_target.exists()
    assert list(tmp_path.glob(".nan.json.*.tmp")) == []


def test_sweep_ephemeral_frames_removes_entries_without_following_symlinks(tmp_path: Path) -> None:
    paths = ensure_runtime_layout(explicit=tmp_path / "rt")
    outside = tmp_path / "keep_me"
    outside.mkdir()
    secret = outside / "keep.txt"
    secret.write_text("safe", encoding="utf-8")

    turn_dir = paths.ephemeral_frames / "turn_1"
    turn_dir.mkdir(mode=0o700)
    (turn_dir / "frame.jpg").write_bytes(b"fake")
    (paths.ephemeral_frames / "stale.jpg").write_bytes(b"fake")
    (paths.ephemeral_frames / "escape").symlink_to(outside)

    removed = sweep_ephemeral_frames(paths.root)
    assert removed == 3
    assert list(paths.ephemeral_frames.iterdir()) == []
    assert secret.read_text(encoding="utf-8") == "safe"


def test_append_log_line_rotates_and_redacts(tmp_path: Path) -> None:
    log_path = tmp_path / "engine.log"
    assert DEFAULT_LOG_MAX_BYTES == 1024 * 1024

    append_log_line(log_path, "auth failed\nwith sk-fakeTestKey000011112222", max_bytes=120)
    assert stat.S_IMODE(os.lstat(log_path).st_mode) == 0o600
    first = log_path.read_text(encoding="utf-8")
    assert "sk-fakeTestKey000011112222" not in first
    assert "[REDACTED]" in first
    assert first.count("\n") == 1

    append_log_line(log_path, "x" * 95, max_bytes=120, backups=1)
    assert log_path.with_name("engine.log.1").exists()
    assert len(log_path.read_bytes()) <= 120

    # Single oversized line is truncated to max_bytes.
    append_log_line(log_path, "é" * 200, max_bytes=64, backups=1)
    assert len(log_path.read_bytes()) <= 64
    assert json.dumps(log_path.read_text(encoding="utf-8"))  # valid UTF-8
