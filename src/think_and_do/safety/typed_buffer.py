"""Rolling typed-line buffer defending against split-typing evasion."""

from __future__ import annotations

import re

TYPED_LINE_CAP = 4000
LINE_BREAK_RE = re.compile(r"\r\n|[\n\r\x0b\x0c\u2028\u2029]")


class TypedLineBuffer:
    """Tracks characters typed into the focused window until Return/Enter clears the line."""

    def __init__(self, cap: int = TYPED_LINE_CAP) -> None:
        if cap <= 0:
            raise ValueError("cap must be positive")
        self._cap = cap
        self._buf = ""
        self._overflowed = False

    @property
    def overflowed(self) -> bool:
        return self._overflowed

    def peek(self) -> tuple[str, bool]:
        return self._buf, self._overflowed

    def clear(self) -> None:
        self._buf = ""
        self._overflowed = False

    def backspace(self, count: int = 1) -> None:
        if count <= 0:
            return
        if count >= len(self._buf):
            self._buf = ""
        else:
            self._buf = self._buf[:-count]

    def _append_char(self, ch: str) -> None:
        if ch in ("\b", "\x7f"):
            self.backspace(1)
            return
        self._buf += ch
        if len(self._buf) > self._cap:
            self._buf = self._buf[-self._cap :]
            self._overflowed = True

    def simulate_text(self, text: str) -> tuple[list[tuple[str, bool]], str, bool]:
        """Simulate appending `text` without mutating state.

        Returns `(completed_lines, trailing_line, trailing_overflowed)`.
        """
        clone = TypedLineBuffer(self._cap)
        clone._buf = self._buf
        clone._overflowed = self._overflowed
        completed = clone.push_text(text)
        return completed, clone._buf, clone._overflowed

    def push_text(self, text: str) -> list[tuple[str, bool]]:
        """Append `text`, returning `(line, overflowed)` for each line break encountered."""
        completed: list[tuple[str, bool]] = []
        pos = 0
        for match in LINE_BREAK_RE.finditer(text):
            chunk = text[pos : match.start()]
            for ch in chunk:
                self._append_char(ch)
            completed.append((self._buf, self._overflowed))
            self.clear()
            pos = match.end()

        for ch in text[pos:]:
            self._append_char(ch)
        return completed

    def flush_return(self) -> tuple[str, bool]:
        """Consume and return the accumulated line when Return/Enter is pressed."""
        line, overflowed = self._buf, self._overflowed
        self.clear()
        return line, overflowed


__all__ = ["LINE_BREAK_RE", "TYPED_LINE_CAP", "TypedLineBuffer"]
