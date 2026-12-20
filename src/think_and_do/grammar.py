"""Incremental compact line grammar, coordinate conversion, and stream deduplication."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from think_and_do.safety.rules import strip_links_to_plain_text

NORM1000 = "norm1000"
PIXELS = "pixels"
MAX_SCROLL_DETENTS = 10
MAX_WAIT_MS = 10_000
MAX_TYPE_CHARS = 2000
MAX_ANSWER_CHARS = 4000
MAX_LABEL_CHARS = 120
MAX_SAY_CHARS = 500
MAX_DONE_CHARS = 500
MAX_NOTE_CHARS = 500
MAX_GAP_CHUNKS = 32

_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_FENCE_LINE_RE = re.compile(r"^\s*```[A-Za-z0-9_-]*\s*$")
_NUM_RE = r"-?\d+(?:\.\d+)?"
_VALID_BUTTONS = frozenset({"left", "right", "middle"})
_VALID_MODIFIERS = frozenset({"ctrl", "control", "alt", "meta", "shift", "super", "win", "logo"})
_KEY_NAME_ALIASES: dict[str, str] = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "lctrl": "Ctrl",
    "rctrl": "Ctrl",
    "alt": "Alt",
    "meta": "Alt",
    "lalt": "Alt",
    "ralt": "Alt",
    "shift": "Shift",
    "lshift": "Shift",
    "rshift": "Shift",
    "super": "Super",
    "win": "Super",
    "logo": "Super",
    "mod4": "Super",
    "return": "Return",
    "enter": "Return",
    "kp_enter": "Return",
    "backspace": "BackSpace",
    "bksp": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "tab": "Tab",
    "escape": "Escape",
    "esc": "Escape",
    "space": "space",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Page_Up",
    "page_up": "Page_Up",
    "pgup": "Page_Up",
    "pagedown": "Page_Down",
    "page_down": "Page_Down",
    "pgdn": "Page_Down",
    "insert": "Insert",
    "ins": "Insert",
}
_VALID_SPECIAL_KEYS = frozenset(_KEY_NAME_ALIASES.values()) | frozenset(
    f"F{i}" for i in range(1, 13)
)


class GrammarError(ValueError):
    """Raised when a model command line fails syntax or bounds validation."""


class StreamDivergenceError(RuntimeError):
    """Raised when a retried provider stream diverges from already-executed lines."""


def model_space(model: str) -> str:
    """Return the natural coordinate space (`norm1000` or `pixels`) for a model ID."""
    low = model.strip().lower()
    if any(tag in low for tag in ("gemini", "gemma-4", "gemma 4", "gemma4", "qwen3-vl", "qwen3vl")):
        return NORM1000
    return PIXELS


def resolve_coord_space(configured: str, provider_space: str) -> str:
    if configured in (NORM1000, PIXELS):
        return configured
    return provider_space if provider_space in (NORM1000, PIXELS) else PIXELS


def _clamp_int(val: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, math.floor(val)))


def to_frame_xy(
    x: float,
    y: float,
    *,
    coord_space: str,
    frame_w: int,
    frame_h: int,
) -> tuple[int, int]:
    """Convert model coordinates (`norm1000` or `pixels`) into frame pixel coordinates."""
    if not (math.isfinite(x) and math.isfinite(y)):
        raise GrammarError("non-finite coordinates")
    if coord_space == NORM1000:
        if not (-10 <= x <= 1010 and -10 <= y <= 1010):
            raise GrammarError(f"norm1000 coordinates out of bounds: ({x}, {y})")
        cx = max(0.0, min(1000.0, x))
        cy = max(0.0, min(1000.0, y))
        px = _clamp_int(cx / 1000.0 * frame_w, 0, frame_w - 1)
        py = _clamp_int(cy / 1000.0 * frame_h, 0, frame_h - 1)
        return px, py

    if not (-5 <= x <= frame_w + 5 and -5 <= y <= frame_h + 5):
        raise GrammarError(f"pixel coordinates out of bounds: ({x}, {y})")
    return _clamp_int(x, 0, frame_w - 1), _clamp_int(y, 0, frame_h - 1)


def to_frame_span(
    w: float,
    h: float,
    *,
    coord_space: str,
    frame_w: int,
    frame_h: int,
) -> tuple[int, int]:
    if not (math.isfinite(w) and math.isfinite(h)) or w <= 0 or h <= 0:
        raise GrammarError("region width/height must be positive")
    if coord_space == NORM1000:
        if w > 1010 or h > 1010:
            raise GrammarError("norm1000 span out of bounds")
        return max(1, round(w / 1000.0 * frame_w)), max(1, round(h / 1000.0 * frame_h))
    if w > frame_w + 5 or h > frame_h + 5:
        raise GrammarError("pixel span out of bounds")
    return max(1, round(w)), max(1, round(h))


def to_frame_radius(r: float, *, coord_space: str, frame_w: int, frame_h: int) -> int:
    if not math.isfinite(r) or r <= 0:
        raise GrammarError("radius must be positive")
    if coord_space == NORM1000:
        if r > 1010:
            raise GrammarError("norm1000 radius out of bounds")
        mean_dim = (frame_w + frame_h) / 2.0
        return max(1, round(r / 1000.0 * mean_dim))
    if r > max(frame_w, frame_h) + 5:
        raise GrammarError("pixel radius out of bounds")
    return max(1, round(r))


def normalize_scroll_delta(raw: float) -> int:
    """Convert scroll pixel or detent delta into clamped wheel detents (`-10..=10`)."""
    if not math.isfinite(raw):
        raise GrammarError("non-finite scroll delta")
    if raw == 0:
        return 0
    if abs(raw) >= 30:
        detents = round(raw / 100.0)
        if detents == 0:
            detents = 1 if raw > 0 else -1
    else:
        detents = round(raw)
        if detents == 0:
            detents = 1 if raw > 0 else -1
    return max(-MAX_SCROLL_DETENTS, min(MAX_SCROLL_DETENTS, detents))


def _normalize_smart_quotes(text: str) -> str:
    return (
        text.replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2018", "'")
        .replace("\u2019", "'")
    )


def _strip_bullet_and_fences(raw: str) -> str:
    line = raw.strip()
    if not line or _FENCE_LINE_RE.match(line):
        return ""
    # Strip trailing fence accidentally glued to text.
    line = line.replace("```", "").strip()
    line = _BULLET_PREFIX_RE.sub("", line)
    return _normalize_smart_quotes(line).strip()


def _parse_quoted(
    rest: str, *, allow_empty: bool = False, max_len: int = MAX_TYPE_CHARS
) -> tuple[str, str]:
    s = rest.lstrip()
    if not s or s[0] not in ('"', "'"):
        raise GrammarError("expected quoted string")
    quote = s[0]
    out: list[str] = []
    i = 1
    n = len(s)
    closed = False
    while i < n:
        ch = s[i]
        if ch == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt == "\\":
                out.append("\\")
            elif nxt == quote:
                out.append(quote)
            else:
                out.append(nxt)
            i += 2
            continue
        if ch == quote:
            closed = True
            i += 1
            break
        out.append(ch)
        i += 1
    if not closed:
        raise GrammarError("unterminated quoted string")
    text = "".join(out)
    for ch in text:
        code = ord(ch)
        if code < 0x20 and ch not in ("\n", "\t") or code == 0x7F:
            raise GrammarError(f"control character U+{code:04X} rejected")
    if not allow_empty and not text:
        raise GrammarError("quoted string must not be empty")
    if len(text) > max_len:
        raise GrammarError(f"string exceeds {max_len} character limit")
    return text, s[i:].strip()


def _parse_numbers(tokens: list[str], count: int) -> list[float]:
    if len(tokens) < count:
        raise GrammarError(f"expected {count} numeric arguments")
    nums: list[float] = []
    for tok in tokens[:count]:
        cleaned = tok.rstrip(",")
        if not re.fullmatch(_NUM_RE, cleaned):
            raise GrammarError(f"invalid number: {tok!r}")
        nums.append(float(cleaned))
    return nums


def _normalize_key_token(raw: str) -> str:
    low = raw.strip().lower()
    if low in _KEY_NAME_ALIASES:
        return _KEY_NAME_ALIASES[low]
    if re.fullmatch(r"f(?:[1-9]|1[0-2])", low):
        return low.upper()
    if len(low) == 1 and 0x21 <= ord(low) <= 0x7E:
        return low
    raise GrammarError(f"unknown key token: {raw!r}")


def _parse_key_chord(raw: str) -> list[str]:
    parts = [p for p in re.split(r"\s*\+\s*", raw.strip()) if p]
    if not parts:
        raise GrammarError("empty key chord")
    keys = [_normalize_key_token(p) for p in parts]
    # Validate special names aren't malformed multi-char strings.
    for key in keys:
        if len(key) > 1 and key not in _VALID_SPECIAL_KEYS:
            raise GrammarError(f"invalid key: {key!r}")
    return keys


@dataclass(frozen=True, slots=True)
class ParsedCommand:
    """Validated command in encoded frame-pixel coordinates."""

    kind: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""

    @property
    def is_os_action(self) -> bool:
        return self.kind in {
            "move",
            "click",
            "double",
            "drag",
            "scroll",
            "hold_mouse",
            "release_mouse",
            "hold_mod",
            "release_mod",
            "type",
            "press",
            "open",
        }

    @property
    def is_drawing(self) -> bool:
        return self.kind in {"box", "circle", "ellipse", "arrow", "line", "step", "label"}


def parse_line(
    raw_line: str,
    *,
    coord_space: str,
    frame_w: int,
    frame_h: int,
) -> ParsedCommand | None:
    """Parse one planner output line into a validated `ParsedCommand` (or `None` to ignore)."""
    line = _strip_bullet_and_fences(raw_line)
    if not line or line.startswith("#") or line.startswith("//"):
        return None

    parts = line.split(None, 1)
    verb = parts[0].lower().rstrip(":")
    rest = parts[1] if len(parts) > 1 else ""

    if verb == "move":
        toks = rest.replace(",", " ").split()
        x, y = _parse_numbers(toks, 2)
        px, py = to_frame_xy(x, y, coord_space=coord_space, frame_w=frame_w, frame_h=frame_h)
        return ParsedCommand("move", {"x": px, "y": py}, line)

    if verb == "click":
        toks = rest.replace(",", " ").split()
        x, y = _parse_numbers(toks, 2)
        px, py = to_frame_xy(x, y, coord_space=coord_space, frame_w=frame_w, frame_h=frame_h)
        button = "left"
        count = 1
        for opt in toks[2:]:
            low = opt.lower()
            if low in _VALID_BUTTONS:
                button = low
            elif re.fullmatch(r"x?[1-3]", low):
                count = int(low.lstrip("x"))
            else:
                raise GrammarError(f"invalid click option: {opt!r}")
        return ParsedCommand("click", {"x": px, "y": py, "button": button, "count": count}, line)

    if verb == "double":
        toks = rest.replace(",", " ").split()
        x, y = _parse_numbers(toks, 2)
        px, py = to_frame_xy(x, y, coord_space=coord_space, frame_w=frame_w, frame_h=frame_h)
        return ParsedCommand("click", {"x": px, "y": py, "button": "left", "count": 2}, line)

    if verb == "drag":
        toks = rest.replace(",", " ").split()
        x1, y1, x2, y2 = _parse_numbers(toks, 4)
        px1, py1 = to_frame_xy(x1, y1, coord_space=coord_space, frame_w=frame_w, frame_h=frame_h)
        px2, py2 = to_frame_xy(x2, y2, coord_space=coord_space, frame_w=frame_w, frame_h=frame_h)
        return ParsedCommand("drag", {"x1": px1, "y1": py1, "x2": px2, "y2": py2}, line)

    if verb == "scroll":
        toks = rest.replace(",", " ").split()
        x, y, dx, dy = _parse_numbers(toks, 4)
        px, py = to_frame_xy(x, y, coord_space=coord_space, frame_w=frame_w, frame_h=frame_h)
        return ParsedCommand(
            "scroll",
            {
                "x": px,
                "y": py,
                "dx": normalize_scroll_delta(dx),
                "dy": normalize_scroll_delta(dy),
            },
            line,
        )

    if verb == "hold":
        toks = rest.lower().split()
        if not toks:
            raise GrammarError("hold requires target")
        if toks[0] == "mouse":
            btn = toks[1] if len(toks) > 1 else "left"
            if btn not in _VALID_BUTTONS:
                raise GrammarError(f"invalid mouse button: {btn!r}")
            return ParsedCommand("hold_mouse", {"button": btn}, line)
        if toks[0] in _VALID_MODIFIERS:
            return ParsedCommand("hold_mod", {"key": _normalize_key_token(toks[0])}, line)
        raise GrammarError(f"hold allows mouse or modifier, got {toks[0]!r}")

    if verb == "release":
        toks = rest.lower().split()
        if not toks:
            return ParsedCommand("release_mod", {"key": "all"}, line)
        if toks[0] == "mouse":
            btn = toks[1] if len(toks) > 1 else "left"
            if btn not in _VALID_BUTTONS:
                raise GrammarError(f"invalid mouse button: {btn!r}")
            return ParsedCommand("release_mouse", {"button": btn}, line)
        if toks[0] == "all":
            return ParsedCommand("release_mod", {"key": "all"}, line)
        if toks[0] in _VALID_MODIFIERS:
            return ParsedCommand("release_mod", {"key": _normalize_key_token(toks[0])}, line)
        raise GrammarError(f"invalid release target: {toks[0]!r}")

    if verb == "type":
        text, tail = _parse_quoted(rest, allow_empty=False, max_len=MAX_TYPE_CHARS)
        if tail:
            raise GrammarError("unexpected trailing text after type string")
        return ParsedCommand("type", {"text": text}, line)

    if verb == "press":
        if not rest.strip():
            raise GrammarError("press requires a key or chord")
        keys = _parse_key_chord(rest)
        return ParsedCommand("press", {"keys": keys}, line)

    if verb == "open":
        target, tail = _parse_quoted(rest, allow_empty=False, max_len=200)
        if tail:
            raise GrammarError("unexpected trailing text after open target")
        return ParsedCommand("open", {"target": target}, line)

    if verb == "wait":
        toks = rest.split()
        (ms_raw,) = _parse_numbers(toks, 1)
        if ms_raw < 0 or ms_raw > MAX_WAIT_MS:
            raise GrammarError(f"wait ms out of bounds (0..={MAX_WAIT_MS})")
        return ParsedCommand("wait", {"ms": int(ms_raw)}, line)

    if verb == "zoom":
        toks = rest.replace(",", " ").split()
        x, y, w, h = _parse_numbers(toks, 4)
        px, py = to_frame_xy(x, y, coord_space=coord_space, frame_w=frame_w, frame_h=frame_h)
        pw, ph = to_frame_span(w, h, coord_space=coord_space, frame_w=frame_w, frame_h=frame_h)
        return ParsedCommand("zoom", {"x": px, "y": py, "w": pw, "h": ph}, line)

    if verb in ("box", "ellipse"):
        return _parse_rect_ink(verb, rest, coord_space, frame_w, frame_h, line)

    if verb == "circle":
        m = re.match(rf"^\s*({_NUM_RE})[,\s]+({_NUM_RE})[,\s]+({_NUM_RE})(.*)$", rest)
        if not m:
            raise GrammarError('circle requires X Y R ["label"]')
        px, py = to_frame_xy(
            float(m.group(1)),
            float(m.group(2)),
            coord_space=coord_space,
            frame_w=frame_w,
            frame_h=frame_h,
        )
        pr = to_frame_radius(
            float(m.group(3)), coord_space=coord_space, frame_w=frame_w, frame_h=frame_h
        )
        label = _optional_label(m.group(4))
        return ParsedCommand("circle", {"x": px, "y": py, "r": pr, "label": label}, line)

    if verb in ("arrow", "line"):
        m = re.match(
            rf"^\s*({_NUM_RE})[,\s]+({_NUM_RE})[,\s]+({_NUM_RE})[,\s]+({_NUM_RE})(.*)$", rest
        )
        if not m:
            raise GrammarError(f'{verb} requires X1 Y1 X2 Y2 ["label"]')
        px1, py1 = to_frame_xy(
            float(m.group(1)),
            float(m.group(2)),
            coord_space=coord_space,
            frame_w=frame_w,
            frame_h=frame_h,
        )
        px2, py2 = to_frame_xy(
            float(m.group(3)),
            float(m.group(4)),
            coord_space=coord_space,
            frame_w=frame_w,
            frame_h=frame_h,
        )
        label = _optional_label(m.group(5)) if verb == "arrow" else ""
        return ParsedCommand(
            verb, {"x1": px1, "y1": py1, "x2": px2, "y2": py2, "label": label}, line
        )

    if verb == "step":
        m = re.match(rf"^\s*(\d+)[,\s]+({_NUM_RE})[,\s]+({_NUM_RE})(.*)$", rest)
        if not m:
            raise GrammarError('step requires K X Y ["label"]')
        step_num = int(m.group(1))
        if not (1 <= step_num <= 99):
            raise GrammarError("step number must be 1..99")
        px, py = to_frame_xy(
            float(m.group(2)),
            float(m.group(3)),
            coord_space=coord_space,
            frame_w=frame_w,
            frame_h=frame_h,
        )
        label = _optional_label(m.group(4))
        return ParsedCommand("step", {"step_num": step_num, "x": px, "y": py, "label": label}, line)

    if verb == "label":
        m = re.match(rf"^\s*({_NUM_RE})[,\s]+({_NUM_RE})\s+(.*)$", rest)
        if not m:
            raise GrammarError('label requires X Y "text"')
        px, py = to_frame_xy(
            float(m.group(1)),
            float(m.group(2)),
            coord_space=coord_space,
            frame_w=frame_w,
            frame_h=frame_h,
        )
        text, _ = _parse_quoted(m.group(3), allow_empty=False, max_len=MAX_LABEL_CHARS)
        return ParsedCommand(
            "label", {"x": px, "y": py, "label": strip_links_to_plain_text(text)}, line
        )

    if verb == "clear":
        return ParsedCommand("clear", {}, line)

    if verb == "remove":
        item_id = rest.strip()
        if not item_id:
            raise GrammarError("remove requires item ID")
        return ParsedCommand("remove", {"item_id": item_id}, line)

    if verb == "say":
        text, _ = _parse_quoted(rest, allow_empty=False, max_len=MAX_SAY_CHARS)
        return ParsedCommand("say", {"text": strip_links_to_plain_text(text)}, line)

    if verb == "answer":
        text, _ = _parse_quoted(rest, allow_empty=False, max_len=MAX_ANSWER_CHARS)
        return ParsedCommand("answer", {"text": strip_links_to_plain_text(text)}, line)

    if verb == "note":
        text, _ = _parse_quoted(rest, allow_empty=False, max_len=MAX_NOTE_CHARS)
        return ParsedCommand("note", {"text": text}, line)

    if verb == "done":
        text, _ = _parse_quoted(rest, allow_empty=False, max_len=MAX_DONE_CHARS)
        return ParsedCommand("done", {"summary": strip_links_to_plain_text(text)}, line)

    # Pure commentary lines are ignored gracefully (not executed).
    return None


def _parse_rect_ink(
    verb: str,
    rest: str,
    coord_space: str,
    frame_w: int,
    frame_h: int,
    line: str,
) -> ParsedCommand:
    m = re.match(rf"^\s*({_NUM_RE})[,\s]+({_NUM_RE})[,\s]+({_NUM_RE})[,\s]+({_NUM_RE})(.*)$", rest)
    if not m:
        raise GrammarError(f'{verb} requires X Y W H ["label"]')
    px, py = to_frame_xy(
        float(m.group(1)),
        float(m.group(2)),
        coord_space=coord_space,
        frame_w=frame_w,
        frame_h=frame_h,
    )
    pw, ph = to_frame_span(
        float(m.group(3)),
        float(m.group(4)),
        coord_space=coord_space,
        frame_w=frame_w,
        frame_h=frame_h,
    )
    label = _optional_label(m.group(5))
    return ParsedCommand(verb, {"x": px, "y": py, "w": pw, "h": ph, "label": label}, line)


def _optional_label(tail: str) -> str:
    stripped = tail.strip()
    if not stripped:
        return ""
    if stripped[0] in ('"', "'"):
        text, _ = _parse_quoted(stripped, allow_empty=True, max_len=MAX_LABEL_CHARS)
        return strip_links_to_plain_text(text)
    return ""


def to_action_step(cmd: ParsedCommand, step_id: str) -> dict[str, Any]:
    """Convert an OS-action `ParsedCommand` into a `tad.ipc/1` `action_batch` step."""
    mapping = {
        "move": ("move", cmd.args),
        "click": ("click", cmd.args),
        "drag": ("drag", cmd.args),
        "scroll": ("scroll", cmd.args),
        "hold_mouse": ("button_hold", cmd.args),
        "release_mouse": ("button_release", cmd.args),
        "hold_mod": ("key_hold", cmd.args),
        "release_mod": ("key_release", cmd.args),
        "type": ("type_text", cmd.args),
        "press": ("key_chord", cmd.args),
        "wait": ("sleep", cmd.args),
        "open": ("launch_target", cmd.args),
    }
    if cmd.kind not in mapping:
        raise GrammarError(f"command {cmd.kind!r} is not an action_batch step")
    kind, args = mapping[cmd.kind]
    return {"step_id": step_id, "kind": kind, "args": dict(args)}


def to_ink_item(
    cmd: ParsedCommand,
    item_id: str,
    frame_w: int,
    frame_h: int,
    *,
    color: str = "#38bdf8",
) -> dict[str, Any]:
    """Convert a drawing `ParsedCommand` into a normalized `[0.0..=1.0]` `ink_update` item."""
    fw = max(1, frame_w)
    fh = max(1, frame_h)
    nx = lambda v: round(max(0.0, min(1.0, v / fw)), 4)  # noqa: E731
    ny = lambda v: round(max(0.0, min(1.0, v / fh)), 4)  # noqa: E731
    mean_dim = max(1.0, (fw + fh) / 2.0)

    item: dict[str, Any] = {
        "item_id": item_id,
        "kind": cmd.kind,
        "color": color,
        "persist": False,
    }
    a = cmd.args
    if cmd.kind in ("box", "ellipse"):
        item.update(
            x=nx(a["x"]), y=ny(a["y"]), w=nx(a["w"]), h=ny(a["h"]), label=a.get("label", "")
        )
    elif cmd.kind == "circle":
        item.update(
            x=nx(a["x"]),
            y=ny(a["y"]),
            r=round(max(0.0, min(1.0, a["r"] / mean_dim)), 4),
            label=a.get("label", ""),
        )
    elif cmd.kind in ("arrow", "line"):
        item.update(x=nx(a["x1"]), y=ny(a["y1"]), x2=nx(a["x2"]), y2=ny(a["y2"]))
        if cmd.kind == "arrow":
            item["label"] = a.get("label", "")
    elif cmd.kind == "step":
        item.update(x=nx(a["x"]), y=ny(a["y"]), step_num=a["step_num"], label=a.get("label", ""))
    elif cmd.kind == "label":
        item.update(x=nx(a["x"]), y=ny(a["y"]), label=a.get("label", ""))
    else:
        raise GrammarError(f"command {cmd.kind!r} is not an ink item")
    return item


def canonical_action_signature(cmds: Sequence[ParsedCommand], *, bucket_px: int = 32) -> str:
    """Compute a loop-detection signature for a turn's mutating actions."""
    parts: list[str] = []
    for cmd in cmds:
        if not cmd.is_os_action:
            continue
        a = cmd.args
        if cmd.kind in ("click", "move"):
            bx, by = a["x"] // bucket_px, a["y"] // bucket_px
            btn, cnt = a.get("button", ""), a.get("count", 1)
            parts.append(f"{cmd.kind}:{bx}:{by}:{btn}:{cnt}")
        elif cmd.kind == "scroll":
            dy_dir = 1 if a["dy"] > 0 else (-1 if a["dy"] < 0 else 0)
            dx_dir = 1 if a["dx"] > 0 else (-1 if a["dx"] < 0 else 0)
            parts.append(f"scroll:{dx_dir}:{dy_dir}")
        elif cmd.kind == "type":
            parts.append(f"type:{a['text'].strip().lower()[:64]}")
        elif cmd.kind == "press":
            parts.append("press:" + "+".join(k.lower() for k in a["keys"]))
        elif cmd.kind == "open":
            parts.append(f"open:{a['target'].strip().lower()[:64]}")
        elif cmd.kind == "drag":
            parts.append(
                f"drag:{a['x1'] // bucket_px}:{a['y1'] // bucket_px}:"
                f"{a['x2'] // bucket_px}:{a['y2'] // bucket_px}"
            )
    return "|".join(parts)


class StreamDeduplicator:
    """Offset-based deduplicator for streaming replies that may retry or overlap."""

    def __init__(self, *, max_gap_chunks: int = MAX_GAP_CHUNKS) -> None:
        self._committed = ""
        self._pending: dict[int, str] = {}
        self._max_gap = max_gap_chunks
        self._line_buf = ""

    def push_text(self, text: str) -> list[str]:
        """Append unindexed plain text and return any newly completed lines."""
        if not text:
            return []
        self._committed += text
        return self._feed_lines(text)

    def push_indexed(self, text: str, offset: int, attempt: int = 0) -> list[str]:
        """Merge an indexed chunk `(offset, text)` dropping duplicates and flagging divergence."""
        del attempt
        if offset < 0:
            raise StreamDivergenceError("negative stream chunk offset")
        if not text:
            return []

        cur_len = len(self._committed)
        end = offset + len(text)
        if end <= cur_len:
            if self._committed[offset:end] != text:
                raise StreamDivergenceError("retried stream diverged from committed prefix")
            return []

        if offset <= cur_len:
            overlap = cur_len - offset
            if self._committed[offset:cur_len] != text[:overlap]:
                raise StreamDivergenceError("overlapping stream chunk diverged from committed text")
            fresh = text[overlap:]
            self._committed += fresh
            lines = self._feed_lines(fresh)
            lines.extend(self._drain_buffered())
            return lines

        if len(self._pending) >= self._max_gap:
            raise StreamDivergenceError("out-of-order stream gap buffer exceeded limit")
        self._pending[offset] = text
        return []

    def _drain_buffered(self) -> list[str]:
        lines: list[str] = []
        while self._pending:
            cur_len = len(self._committed)
            ready = [off for off in self._pending if off <= cur_len]
            if not ready:
                break
            off = min(ready)
            chunk = self._pending.pop(off)
            lines.extend(self.push_indexed(chunk, off))
        return lines

    def finish(self) -> list[str]:
        """Flush trailing buffered line at end-of-stream."""
        lines = self._drain_buffered()
        if self._pending:
            raise StreamDivergenceError("stream ended with unresolved out-of-order gap")
        if self._line_buf:
            lines.append(self._line_buf)
            self._line_buf = ""
        return lines

    def _feed_lines(self, delta: str) -> list[str]:
        self._line_buf += delta
        lines: list[str] = []
        while "\n" in self._line_buf:
            line, self._line_buf = self._line_buf.split("\n", 1)
            lines.append(line)
        return lines


__all__ = [
    "GrammarError",
    "MAX_SCROLL_DETENTS",
    "NORM1000",
    "PIXELS",
    "ParsedCommand",
    "StreamDeduplicator",
    "StreamDivergenceError",
    "canonical_action_signature",
    "model_space",
    "normalize_scroll_delta",
    "parse_line",
    "resolve_coord_space",
    "to_action_step",
    "to_frame_radius",
    "to_frame_span",
    "to_frame_xy",
    "to_ink_item",
]
