"""Fixed-path OS flock guard ensuring at most one live Drive actor per user."""

from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path
from types import TracebackType

from think_and_do.protocol import ErrorCode
from think_and_do.runtime import RuntimeDirError, ensure_private_dir

DEFAULT_LOCK_REL = Path(".local/state/think-and-do/acting.lock")


class ActorLockError(RuntimeError):
    """Raised when `acting.lock` cannot be acquired or safely opened."""

    def __init__(self, message: str, code: ErrorCode = ErrorCode.ACTOR_LOCKED) -> None:
        super().__init__(message)
        self.code = code


def default_acting_lock_path() -> Path:
    """Return `~/.local/state/think-and-do/acting.lock` (independent of `XDG_RUNTIME_DIR`)."""
    return Path.home() / DEFAULT_LOCK_REL


class ActorLock:
    """Exclusive non-blocking `flock` preventing concurrent Drive actors."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = default_acting_lock_path() if path is None else path
        self._fd: int | None = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def acquired(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return

        try:
            ensure_private_dir(self._path.parent, mode=0o700, create_parents=True)
            try:
                st = os.lstat(self._path)
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISLNK(st.st_mode):
                    raise ActorLockError(f"refusing symlink lock file: {self._path}")
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self._path, flags, 0o600)
        except ActorLockError:
            raise
        except (OSError, RuntimeDirError) as exc:
            raise ActorLockError(f"cannot open acting lock (fail-closed): {exc}") from exc

        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise ActorLockError("another live Drive actor already holds acting.lock") from exc
        except OSError as exc:
            os.close(fd)
            raise ActorLockError(f"failed to lock acting.lock (fail-closed): {exc}") from exc

        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> ActorLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.release()


__all__ = ["ActorLock", "ActorLockError", "DEFAULT_LOCK_REL", "default_acting_lock_path"]
