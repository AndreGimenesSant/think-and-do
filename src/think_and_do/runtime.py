"""Private runtime directory management, atomic 0600 writes, and bounded logs."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from think_and_do.redact import redact_text

APP_DIR_NAME = "think-and-do"
DEFAULT_LOG_MAX_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_LOG_BACKUPS = 1


class RuntimeDirError(RuntimeError):
    """Raised when the private runtime directory fails security or path checks."""


@dataclass(frozen=True, slots=True)
class RuntimePaths:
    """Resolved file layout inside `$XDG_RUNTIME_DIR/think-and-do/`."""

    root: Path
    brain_sock: Path
    control_sock: Path
    desktop_json: Path
    voice_json: Path
    queue_json: Path
    queue_lock: Path
    host_lock: Path
    ephemeral_frames: Path
    logs: Path


def resolve_runtime_dir(
    explicit: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Return the runtime directory path; fail closed if `$XDG_RUNTIME_DIR` is missing."""
    if explicit is not None:
        raw = str(explicit).strip()
        if not raw:
            raise RuntimeDirError("explicit runtime directory must not be empty")
        path = Path(raw)
        if not path.is_absolute():
            raise RuntimeDirError("explicit runtime directory must be an absolute path")
        return path

    source_env = os.environ if env is None else env
    xdg_runtime = source_env.get("XDG_RUNTIME_DIR", "").strip()
    if not xdg_runtime:
        raise RuntimeDirError(
            "XDG_RUNTIME_DIR is unset; refusing to fall back to shared /tmp"
        )
    base = Path(xdg_runtime)
    if not base.is_absolute():
        raise RuntimeDirError("XDG_RUNTIME_DIR must be an absolute path")
    return base / APP_DIR_NAME


def _reject_if_symlink(path: Path) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeDirError(f"refusing symlink path: {path}")


def ensure_private_dir(
    path: Path,
    *,
    mode: int = 0o700,
    create_parents: bool = False,
) -> Path:
    """Ensure `path` exists as a non-symlink directory owned by current UID with `mode`."""
    if not path.is_absolute():
        raise RuntimeDirError(f"directory path must be absolute: {path}")

    _reject_if_symlink(path)
    if not path.exists():
        if create_parents:
            path.mkdir(mode=mode, parents=True, exist_ok=True)
        else:
            if not path.parent.exists():
                raise RuntimeDirError(f"parent directory does not exist: {path.parent}")
            with contextlib.suppress(FileExistsError):
                os.mkdir(path, mode=mode)

    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise RuntimeDirError(f"cannot securely open directory {path}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise RuntimeDirError(f"path is not a directory: {path}")
        if st.st_uid != os.getuid():
            raise RuntimeDirError(
                f"directory {path} is owned by uid {st.st_uid}, expected {os.getuid()}"
            )
        if (st.st_mode & 0o777) != mode:
            os.fchmod(fd, mode)
    finally:
        os.close(fd)

    return path


def ensure_runtime_layout(
    explicit: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> RuntimePaths:
    """Create and validate `$XDG_RUNTIME_DIR/think-and-do/` and required subdirs (`0700`)."""
    root = resolve_runtime_dir(explicit, env=env)
    ensure_private_dir(root, mode=0o700, create_parents=explicit is not None)
    ephemeral_frames = ensure_private_dir(root / "ephemeral-frames", mode=0o700)
    logs = ensure_private_dir(root / "logs", mode=0o700)
    return RuntimePaths(
        root=root,
        brain_sock=root / "brain.sock",
        control_sock=root / "control.sock",
        desktop_json=root / "desktop.json",
        voice_json=root / "voice.json",
        queue_json=root / "queue.json",
        queue_lock=root / "queue.lock",
        host_lock=root / "host.lock",
        ephemeral_frames=ephemeral_frames,
        logs=logs,
    )


def sweep_ephemeral_frames(runtime_root: Path) -> int:
    """Remove stale files, symlinks, and subdirectories inside `ephemeral-frames/`."""
    target = runtime_root / "ephemeral-frames"
    if not target.exists():
        return 0
    _reject_if_symlink(target)
    ensure_private_dir(target, mode=0o700)

    removed = 0
    with os.scandir(target) as entries:
        for entry in entries:
            entry_path = Path(entry.path)
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                entry_path.unlink()
            else:
                shutil.rmtree(entry_path)
            removed += 1
    return removed


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> Path:
    """Atomically write `data` to `path` with strict permissions (`0600` by default)."""
    if not path.parent.is_dir():
        raise RuntimeDirError(f"parent directory missing for atomic write: {path.parent}")
    _reject_if_symlink(path.parent)
    _reject_if_symlink(path)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write produced 0 bytes")
            written += n
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            tmp_path.unlink()
        raise
    return path


def atomic_write_json(path: Path, payload: Any, *, mode: int = 0o600) -> Path:
    """Atomically serialize JSON (rejecting NaN/Infinity) to `path` with mode `0600`."""
    serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    return atomic_write_bytes(path, serialized.encode("utf-8"), mode=mode)


def read_json_file(path: Path) -> Any:
    """Read a non-symlink JSON file."""
    _reject_if_symlink(path)
    return json.loads(path.read_text(encoding="utf-8"))


def _rotate_log_files(path: Path, backups: int) -> None:
    if backups <= 0:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return

    oldest = path.with_name(f"{path.name}.{backups}")
    with contextlib.suppress(FileNotFoundError):
        oldest.unlink()

    for idx in range(backups - 1, 0, -1):
        src = path.with_name(f"{path.name}.{idx}")
        dst = path.with_name(f"{path.name}.{idx + 1}")
        if src.exists():
            os.replace(src, dst)

    if path.exists():
        os.replace(path, path.with_name(f"{path.name}.1"))


def _truncate_utf8(data: bytes, max_bytes: int) -> bytes:
    if len(data) <= max_bytes:
        return data
    if max_bytes <= 1:
        return b"\n" if max_bytes == 1 else b""
    budget = max_bytes - 1
    return data[:budget].decode("utf-8", errors="ignore").encode("utf-8") + b"\n"


def append_log_line(
    path: Path,
    line: str,
    *,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backups: int = DEFAULT_LOG_BACKUPS,
    redactor: Callable[[str], str] | None = redact_text,
) -> None:
    """Append a single redacted line to `path` (`0600`), rotating when exceeding `max_bytes`."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    _reject_if_symlink(path.parent)
    _reject_if_symlink(path)

    clean = line.replace("\r", " ").replace("\n", " ")
    if redactor is not None:
        clean = redactor(clean)
    encoded = (clean + "\n").encode("utf-8")
    if len(encoded) > max_bytes:
        encoded = _truncate_utf8(encoded, max_bytes)

    try:
        current_size = os.lstat(path).st_size
    except FileNotFoundError:
        current_size = 0

    if current_size > 0 and current_size + len(encoded) > max_bytes:
        _rotate_log_files(path, backups)

    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short log write produced 0 bytes")
            written += n
    finally:
        os.close(fd)


__all__ = [
    "APP_DIR_NAME",
    "DEFAULT_LOG_BACKUPS",
    "DEFAULT_LOG_MAX_BYTES",
    "RuntimeDirError",
    "RuntimePaths",
    "append_log_line",
    "atomic_write_bytes",
    "atomic_write_json",
    "ensure_private_dir",
    "ensure_runtime_layout",
    "read_json_file",
    "resolve_runtime_dir",
    "sweep_ephemeral_frames",
]
