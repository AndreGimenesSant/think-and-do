"""Local-only `tad.ipc/1` NDJSON protocol codec, validators, and peer UID checks."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import math
import os
import re
import socket
import struct
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from think_and_do import PROTOCOL_NAME, PROTOCOL_VERSION

BRAIN_MAX_LINE_BYTES = 2 * 1024 * 1024  # 2 MiB
CONTROL_MAX_LINE_BYTES = 64 * 1024  # 64 KiB
MAX_JPEG_BYTES = int(1.4 * 1024 * 1024)  # 1.4 MiB (1,468,006 bytes)

MAX_PROMPT_CHARS = 4000
MAX_PHASE_HINT_CHARS = 48
MAX_OVERLAY_ITEMS = 24
MAX_OVERLAY_LABEL_CHARS = 120
MAX_TYPE_TEXT_CHARS = 2000
MAX_ERROR_CHARS = 300
MAX_MSG_ID_CHARS = 64
MAX_FRAME_DIM = 2560
MAX_SLEEP_MS = 10_000

_MSG_ID_RE = re.compile(r"^[!-~]{1,64}$")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


class ErrorCode(StrEnum):
    PROTOCOL_MISMATCH = "protocol_mismatch"
    UNKNOWN_MESSAGE = "unknown_message"
    INVALID_PAYLOAD = "invalid_payload"
    FRAME_TOO_LARGE = "frame_too_large"
    UNAUTHORIZED_PEER = "unauthorized_peer"
    PROVIDER_UNCONFIGURED = "provider_unconfigured"
    PROVIDER_MISSING_KEY = "provider_missing_key"
    PROVIDER_AUTH_FAILED = "provider_auth_failed"
    PROVIDER_QUOTA_EXCEEDED = "provider_quota_exceeded"
    PROVIDER_RATE_LIMITED = "provider_rate_limited"
    PROVIDER_TIMEOUT = "provider_timeout"
    PROVIDER_UNREACHABLE = "provider_unreachable"
    PROVIDER_MODEL_NOT_FOUND = "provider_model_not_found"
    PROVIDER_TOOL_VIOLATION = "provider_tool_violation"
    PROVIDER_BAD_OUTPUT = "provider_bad_output"
    DRIVE_NOT_PERMITTED = "drive_not_permitted"
    MODE_READ_ONLY = "mode_read_only"
    ACTOR_LOCKED = "actor_locked"
    SAFETY_BLOCKED = "safety_blocked"
    APPROVAL_DENIED = "approval_denied"
    TAB_LIMIT_REACHED = "tab_limit_reached"
    LOOP_DETECTED = "loop_detected"
    NO_SCREEN_FRAME = "no_screen_frame"
    INPUT_FAILED = "input_failed"
    WAYLAND_DISCONNECTED = "wayland_disconnected"
    PIPEWIRE_FAILED = "pipewire_failed"
    PORTAL_CANCELLED = "portal_cancelled"
    STOP_SHORTCUT_MISSING = "stop_shortcut_missing"


HOST_TO_ENGINE_MESSAGES: frozenset[str] = frozenset(
    {
        "open_session",
        "close_session",
        "screen_frame",
        "host_status",
        "user_prompt",
        "cancel_job",
        "emergency_stop",
        "approval_response",
        "switch_mode",
        "step_outcome",
        "ink_feedback",
        "ping",
    }
)
ENGINE_TO_HOST_MESSAGES: frozenset[str] = frozenset(
    {
        "session_ready",
        "job_state",
        "phase_hint",
        "request_frame",
        "action_batch",
        "ink_update",
        "assistant_note",
        "approval_prompt",
        "fault",
        "pong",
    }
)
CONTROL_OPS: frozenset[str] = frozenset(
    {"submit", "halt", "switch_mode", "approve", "clear_overlay", "status", "shutdown"}
)
MODES: frozenset[str] = frozenset({"drive", "guide", "answer"})
FRAME_REASONS: frozenset[str] = frozenset(
    {"initial", "action", "poll", "heartbeat", "requested"}
)
PROMPT_SOURCES: frozenset[str] = frozenset({"popup", "voice", "handsfree", "queue", "cli"})
JOB_PHASES: frozenset[str] = frozenset(
    {
        "started",
        "completed",
        "asked",
        "unverified",
        "halted",
        "replaced",
        "stuck",
        "limit_reached",
        "timed_out",
        "failed",
    }
)
STEP_KINDS: frozenset[str] = frozenset(
    {
        "move",
        "click",
        "drag",
        "scroll",
        "button_hold",
        "button_release",
        "key_chord",
        "key_hold",
        "key_release",
        "type_text",
        "sleep",
        "launch_target",
        "release_all",
    }
)
BUTTON_NAMES: frozenset[str] = frozenset({"left", "right", "middle"})
INK_OPS: frozenset[str] = frozenset({"add", "replace", "remove", "clear", "cursor", "answer"})
INK_ITEM_KINDS: frozenset[str] = frozenset(
    {"box", "circle", "ellipse", "arrow", "line", "step", "label", "card", "point"}
)
STOP_SOURCES: frozenset[str] = frozenset({"shortcut", "mouse_move", "ui", "signal"})
APPROVAL_DECISIONS: frozenset[str] = frozenset({"allow", "deny"})


class ProtocolError(Exception):
    """Structured IPC protocol error carrying a `tad.ipc/1` error code."""

    def __init__(self, code: ErrorCode, message: str, *, recoverable: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.recoverable = recoverable


@dataclass(frozen=True, slots=True)
class Envelope:
    """Common `brain.sock` NDJSON envelope for `tad.ipc/1`."""

    msg: str
    body: dict[str, Any]
    id: str
    ts: int
    sid: str | None = None
    v: int = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "v": self.v,
            "msg": self.msg,
            "id": self.id,
            "ts": self.ts,
        }
        if self.sid is not None:
            payload["sid"] = self.sid
        payload["body"] = self.body
        return payload


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def new_message_id(prefix: str = "e") -> str:
    """Generate a compact ASCII message ID (<= 64 chars)."""
    token = uuid.uuid4().hex[:16]
    candidate = f"{prefix}_{token}"
    return candidate[:MAX_MSG_ID_CHARS]


def build_envelope(
    msg: str,
    body: Mapping[str, Any] | None = None,
    *,
    sid: str | None = None,
    msg_id: str | None = None,
    ts: int | None = None,
    prefix: str = "e",
) -> Envelope:
    """Construct a `tad.ipc/1` envelope."""
    identifier = new_message_id(prefix) if msg_id is None else msg_id
    if not _MSG_ID_RE.match(identifier):
        raise ProtocolError(
            ErrorCode.INVALID_PAYLOAD,
            f"message id must be 1..{MAX_MSG_ID_CHARS} printable ASCII chars",
        )
    timestamp = _now_ms() if ts is None else ts
    if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "ts must be a non-negative integer")
    if not isinstance(msg, str) or not msg:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "msg must be a non-empty string")
    return Envelope(
        msg=msg,
        body=dict(body or {}),
        id=identifier,
        ts=timestamp,
        sid=sid,
        v=PROTOCOL_VERSION,
    )


def build_fault_envelope(
    code: ErrorCode,
    message: str,
    *,
    recoverable: bool = True,
    sid: str | None = None,
    job_id: str | None = None,
    action_hint: str | None = None,
) -> Envelope:
    return build_envelope(
        "fault",
        {
            "code": code.value,
            "message": message[:MAX_ERROR_CHARS],
            "recoverable": recoverable,
            "job_id": job_id,
            "action_hint": action_hint,
        },
        sid=sid,
    )


def build_control_reply(
    *,
    ok: bool,
    error_code: ErrorCode | str | None = None,
    error: str | None = None,
    state: Mapping[str, Any] | None = None,
    notes: list[str] | None = None,
    steps_run: int = 0,
) -> dict[str, Any]:
    code_val = error_code.value if isinstance(error_code, ErrorCode) else error_code
    err_val = error[:MAX_ERROR_CHARS] if isinstance(error, str) else None
    return {
        "v": PROTOCOL_VERSION,
        "ok": bool(ok),
        "error_code": code_val,
        "error": err_val,
        "state": dict(state) if state is not None else None,
        "notes": list(notes) if notes is not None else [],
        "steps_run": steps_run,
    }


def _reject_nonfinite_constant(token: str) -> Any:
    raise ProtocolError(ErrorCode.INVALID_PAYLOAD, f"non-finite JSON constant rejected: {token}")


def _parse_json_line(raw: bytes | str, *, max_bytes: int) -> dict[str, Any]:
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw

    if len(raw_bytes) > max_bytes:
        raise ProtocolError(
            ErrorCode.FRAME_TOO_LARGE,
            f"NDJSON line exceeds {max_bytes} bytes limit",
            recoverable=True,
        )

    trimmed = raw_bytes[:-1] if raw_bytes.endswith(b"\n") else raw_bytes
    if b"\n" in trimmed or b"\r" in trimmed:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "embedded newline in NDJSON frame")

    try:
        text = trimmed.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "NDJSON frame is not valid UTF-8") from exc

    if not text:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "empty NDJSON frame")

    try:
        obj = json.loads(text, parse_constant=_reject_nonfinite_constant)
    except json.JSONDecodeError as exc:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, f"invalid JSON payload: {exc.msg}") from exc

    if not isinstance(obj, dict):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "NDJSON frame must be a JSON object")
    return obj


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_number(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)


def _check_version(obj: Mapping[str, Any]) -> None:
    version = obj.get("v")
    if not _is_strict_int(version) or version != PROTOCOL_VERSION:
        raise ProtocolError(
            ErrorCode.PROTOCOL_MISMATCH,
            f"unsupported protocol version {version!r}; expected {PROTOCOL_VERSION}",
            recoverable=False,
        )


def encode_message(
    message: Envelope | Mapping[str, Any],
    *,
    max_bytes: int = BRAIN_MAX_LINE_BYTES,
) -> bytes:
    """Encode an envelope or control reply as a single UTF-8 NDJSON line."""
    data = message.to_dict() if isinstance(message, Envelope) else dict(message)
    try:
        serialized = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, f"cannot serialize message: {exc}") from exc
    encoded = (serialized + "\n").encode("utf-8")
    if len(encoded) > max_bytes:
        raise ProtocolError(
            ErrorCode.FRAME_TOO_LARGE,
            f"encoded message exceeds {max_bytes} bytes limit",
            recoverable=True,
        )
    return encoded


def decode_envelope(
    raw: bytes | str,
    *,
    max_bytes: int = BRAIN_MAX_LINE_BYTES,
    allowed_messages: frozenset[str] | None = None,
) -> Envelope:
    """Decode and validate a `brain.sock` NDJSON envelope."""
    obj = _parse_json_line(raw, max_bytes=max_bytes)
    _check_version(obj)

    msg = obj.get("msg")
    if not isinstance(msg, str) or not msg:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "envelope field 'msg' must be a string")
    if allowed_messages is not None and msg not in allowed_messages:
        raise ProtocolError(
            ErrorCode.UNKNOWN_MESSAGE,
            f"unknown message type: {msg!r}",
            recoverable=True,
        )

    msg_id = obj.get("id")
    if not isinstance(msg_id, str) or not _MSG_ID_RE.match(msg_id):
        raise ProtocolError(
            ErrorCode.INVALID_PAYLOAD,
            f"envelope field 'id' must be 1..{MAX_MSG_ID_CHARS} printable ASCII chars",
        )

    ts = obj.get("ts")
    if not _is_strict_int(ts) or ts < 0:
        raise ProtocolError(
            ErrorCode.INVALID_PAYLOAD,
            "envelope field 'ts' must be a non-negative integer",
        )

    sid = obj.get("sid")
    if sid is not None and (not isinstance(sid, str) or not sid):
        raise ProtocolError(
            ErrorCode.INVALID_PAYLOAD,
            "envelope field 'sid' must be a non-empty string or null",
        )

    body = obj.get("body")
    if not isinstance(body, dict):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "envelope field 'body' must be an object")

    return Envelope(msg=msg, body=body, id=msg_id, ts=ts, sid=sid, v=PROTOCOL_VERSION)


def decode_control_request(
    raw: bytes | str,
    *,
    max_bytes: int = CONTROL_MAX_LINE_BYTES,
) -> dict[str, Any]:
    """Decode and validate a `control.sock` request line."""
    obj = _parse_json_line(raw, max_bytes=max_bytes)
    _check_version(obj)

    op = obj.get("op")
    if not isinstance(op, str) or not op:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "control field 'op' must be a string")
    if op not in CONTROL_OPS:
        raise ProtocolError(
            ErrorCode.UNKNOWN_MESSAGE,
            f"unknown control op: {op!r}",
            recoverable=True,
        )

    if op == "submit":
        text = obj.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "submit requires non-empty 'text'")
        if len(text.strip()) > MAX_PROMPT_CHARS:
            raise ProtocolError(
                ErrorCode.INVALID_PAYLOAD, f"submit text exceeds {MAX_PROMPT_CHARS} chars"
            )
        if "wait" in obj and not isinstance(obj["wait"], bool):
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "submit 'wait' must be boolean")
        if "replace_active" in obj and not isinstance(obj["replace_active"], bool):
            raise ProtocolError(
                ErrorCode.INVALID_PAYLOAD, "submit 'replace_active' must be boolean"
            )
        if "source" in obj and (
            not isinstance(obj["source"], str) or obj["source"] not in PROMPT_SOURCES
        ):
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid submit 'source'")
        chained = obj.get("chained_from")
        if chained is not None and not isinstance(chained, dict):
            raise ProtocolError(
                ErrorCode.INVALID_PAYLOAD, "submit 'chained_from' must be object or null"
            )
    elif op == "switch_mode":
        mode = obj.get("mode")
        if mode not in MODES:
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, f"invalid mode: {mode!r}")
    elif op == "approve":
        approval_id = obj.get("approval_id")
        if not isinstance(approval_id, str) or not approval_id:
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "approve requires 'approval_id'")
        if not isinstance(obj.get("allow"), bool):
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "approve requires boolean 'allow'")
    elif op == "halt" and "reason" in obj and obj["reason"] is not None and not isinstance(
        obj["reason"], str
    ):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "halt 'reason' must be string or null")

    return obj


def _require_str_field(body: Mapping[str, Any], key: str, *, non_empty: bool = True) -> str:
    val = body.get(key)
    if not isinstance(val, str) or (non_empty and not val.strip()):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, f"field {key!r} must be a non-empty string")
    return val


def validate_open_session(body: Mapping[str, Any]) -> None:
    _require_str_field(body, "client_name")
    if body.get("mode") not in MODES:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "open_session requires valid 'mode'")
    if not isinstance(body.get("drive_permitted"), bool):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "'drive_permitted' must be boolean")
    confirmations = body.get("confirmations")
    if confirmations is not None and not isinstance(confirmations, bool):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "'confirmations' must be boolean or null")
    caps = body.get("capabilities")
    if not isinstance(caps, list) or not all(isinstance(item, str) for item in caps):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "'capabilities' must be a string array")
    displays = body.get("displays")
    if not isinstance(displays, list):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "'displays' must be an array")
    for item in displays:
        if not isinstance(item, Mapping):
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "display entry must be an object")
        if not _is_strict_int(item.get("id")):
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "display 'id' must be an integer")
        for coord_key in ("origin_x", "origin_y"):
            if not _is_finite_number(item.get(coord_key)):
                raise ProtocolError(ErrorCode.INVALID_PAYLOAD, f"display {coord_key!r} invalid")
        for dim_key in ("logical_w", "logical_h", "scale"):
            dim_val = item.get(dim_key)
            if not _is_finite_number(dim_val) or dim_val <= 0:
                raise ProtocolError(ErrorCode.INVALID_PAYLOAD, f"display {dim_key!r} must be > 0")


def validate_screen_frame(body: Mapping[str, Any]) -> bytes:
    """Validate `screen_frame` fields and return decoded JPEG bytes."""
    seq = body.get("seq")
    if not _is_strict_int(seq) or seq < 1:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "frame 'seq' must be integer >= 1")
    if not _is_strict_int(body.get("display_id")):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "frame 'display_id' must be integer")
    width = body.get("width")
    height = body.get("height")
    if not _is_strict_int(width) or not (1 <= width <= MAX_FRAME_DIM):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "frame 'width' out of range")
    if not _is_strict_int(height) or not (1 <= height <= MAX_FRAME_DIM):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "frame 'height' out of range")
    for key in ("logical_w", "logical_h"):
        val = body.get(key)
        if not _is_finite_number(val) or val <= 0:
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, f"frame {key!r} must be > 0")
    captured = body.get("captured_ms")
    if not _is_strict_int(captured) or captured < 0:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "frame 'captured_ms' must be int >= 0")
    if body.get("reason") not in FRAME_REASONS:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid frame 'reason'")
    if body.get("mime") != "image/jpeg":
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "frame 'mime' must be 'image/jpeg'")
    data_b64 = body.get("data_b64")
    if not isinstance(data_b64, str) or not data_b64:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "frame 'data_b64' must be non-empty string")
    try:
        decoded = base64.b64decode(data_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error) as exc:
        raise ProtocolError(
            ErrorCode.INVALID_PAYLOAD, "frame 'data_b64' is invalid base64"
        ) from exc
    if len(decoded) > MAX_JPEG_BYTES:
        raise ProtocolError(
            ErrorCode.FRAME_TOO_LARGE,
            f"decoded JPEG exceeds {MAX_JPEG_BYTES} bytes",
            recoverable=True,
        )
    cursor = body.get("cursor")
    if cursor is not None and (
        not isinstance(cursor, Mapping)
        or not _is_finite_number(cursor.get("x"))
        or not _is_finite_number(cursor.get("y"))
    ):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid frame 'cursor'")
    return decoded


def validate_user_prompt(body: Mapping[str, Any]) -> None:
    text = _require_str_field(body, "text")
    if len(text.strip()) > MAX_PROMPT_CHARS:
        raise ProtocolError(
            ErrorCode.INVALID_PAYLOAD, f"prompt text exceeds {MAX_PROMPT_CHARS} chars"
        )
    if body.get("source") not in PROMPT_SOURCES:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid prompt 'source'")
    if "replace_active" in body and not isinstance(body["replace_active"], bool):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "'replace_active' must be boolean")
    chained = body.get("chained_from")
    if chained is not None and not isinstance(chained, Mapping):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "'chained_from' must be object or null")
    mode_override = body.get("mode_override")
    if mode_override is not None and mode_override not in MODES:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid 'mode_override'")


def validate_switch_mode(body: Mapping[str, Any]) -> None:
    if body.get("mode") not in MODES:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid mode")


def validate_action_batch(body: Mapping[str, Any]) -> None:
    _require_str_field(body, "job_id")
    _require_str_field(body, "batch_id")
    frame_size = body.get("frame_size")
    if (
        not isinstance(frame_size, list)
        or len(frame_size) != 2
        or not all(_is_strict_int(v) and 1 <= v <= MAX_FRAME_DIM for v in frame_size)
    ):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid 'frame_size'")
    steps = body.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "'steps' must be a non-empty array")
    for step in steps:
        if not isinstance(step, Mapping):
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "step entry must be an object")
        _require_str_field(step, "step_id")
        kind = step.get("kind")
        if kind not in STEP_KINDS:
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, f"unknown step kind: {kind!r}")
        args = step.get("args")
        if not isinstance(args, Mapping):
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "step 'args' must be an object")
        if kind == "sleep":
            ms = args.get("ms")
            if not _is_strict_int(ms) or not (0 <= ms <= MAX_SLEEP_MS):
                raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "sleep 'ms' out of range")
        elif kind == "type_text":
            txt = args.get("text")
            if not isinstance(txt, str) or len(txt) > MAX_TYPE_TEXT_CHARS:
                raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid 'type_text' payload")
        elif kind == "click":
            if args.get("button") not in BUTTON_NAMES:
                raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid click 'button'")
            count = args.get("count")
            if not _is_strict_int(count) or not (1 <= count <= 3):
                raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "click 'count' must be 1..3")


def validate_ink_update(body: Mapping[str, Any]) -> None:
    if body.get("op") not in INK_OPS:
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid ink_update 'op'")
    items = body.get("items")
    if items is not None:
        if not isinstance(items, list):
            raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "ink_update 'items' must be an array")
        if len(items) > MAX_OVERLAY_ITEMS:
            raise ProtocolError(
                ErrorCode.INVALID_PAYLOAD, f"ink_update items exceed {MAX_OVERLAY_ITEMS}"
            )
        for item in items:
            if not isinstance(item, Mapping):
                raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "ink item must be an object")
            _require_str_field(item, "item_id")
            if item.get("kind") not in INK_ITEM_KINDS:
                raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid ink item 'kind'")
            for coord_key in ("x", "y", "w", "h", "x2", "y2", "r"):
                if coord_key in item and item[coord_key] is not None:
                    val = item[coord_key]
                    if not _is_finite_number(val) or not (0.0 <= val <= 1.0):
                        raise ProtocolError(
                            ErrorCode.INVALID_PAYLOAD, f"ink {coord_key!r} must be in 0.0..1.0"
                        )
            if "step_num" in item and item["step_num"] is not None:
                sn = item["step_num"]
                if not _is_strict_int(sn) or not (1 <= sn <= 99):
                    raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "ink 'step_num' must be 1..99")
            if "label" in item and item["label"] is not None:
                label = item["label"]
                if not isinstance(label, str) or len(label) > MAX_OVERLAY_LABEL_CHARS:
                    raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "invalid ink 'label'")
            if "color" in item and item["color"] is not None:
                color = item["color"]
                if not isinstance(color, str) or not _HEX_COLOR_RE.match(color):
                    raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "ink 'color' must be #RRGGBB")


def _drain_sync_to_newline(reader: Any) -> None:
    while True:
        chunk = reader.readline(65536)
        if not chunk or chunk.endswith(b"\n"):
            return


def read_ndjson_line_sync(stream: Any, *, max_bytes: int = BRAIN_MAX_LINE_BYTES) -> bytes | None:
    """Read one NDJSON line from a buffered binary stream, draining oversized lines safely."""
    line = stream.readline(max_bytes + 1)
    if not line:
        return None
    if len(line) > max_bytes:
        if not line.endswith(b"\n"):
            _drain_sync_to_newline(stream)
        raise ProtocolError(
            ErrorCode.FRAME_TOO_LARGE,
            f"NDJSON line exceeds {max_bytes} bytes limit",
            recoverable=True,
        )
    if not line.endswith(b"\n"):
        raise ProtocolError(ErrorCode.INVALID_PAYLOAD, "truncated NDJSON line before EOF")
    return line


async def _drain_async_to_newline(reader: asyncio.StreamReader) -> None:
    while True:
        try:
            await reader.readuntil(b"\n")
            return
        except asyncio.LimitOverrunError as exc:
            await reader.readexactly(exc.consumed)
        except asyncio.IncompleteReadError:
            return


async def read_ndjson_line_async(
    reader: asyncio.StreamReader,
    *,
    max_bytes: int = BRAIN_MAX_LINE_BYTES,
) -> bytes | None:
    """Read one bounded NDJSON line from an `asyncio.StreamReader`."""
    chunks: list[bytes] = []
    total = 0

    while True:
        try:
            part = await reader.readuntil(b"\n")
        except asyncio.LimitOverrunError as exc:
            part = await reader.readexactly(exc.consumed)
            total += len(part)
            if total > max_bytes:
                await _drain_async_to_newline(reader)
                raise ProtocolError(
                    ErrorCode.FRAME_TOO_LARGE,
                    f"NDJSON line exceeds {max_bytes} bytes limit",
                    recoverable=True,
                ) from None
            chunks.append(part)
            continue
        except asyncio.IncompleteReadError as exc:
            if not exc.partial and total == 0:
                return None
            raise ProtocolError(
                ErrorCode.INVALID_PAYLOAD, "truncated NDJSON line before EOF"
            ) from exc

        total += len(part)
        if total > max_bytes:
            raise ProtocolError(
                ErrorCode.FRAME_TOO_LARGE,
                f"NDJSON line exceeds {max_bytes} bytes limit",
                recoverable=True,
            )
        chunks.append(part)
        return part if len(chunks) == 1 else b"".join(chunks)


async def write_ndjson_line_async(
    writer: asyncio.StreamWriter,
    message: Envelope | Mapping[str, Any],
    *,
    max_bytes: int = BRAIN_MAX_LINE_BYTES,
) -> None:
    """Encode and flush one NDJSON line on an `asyncio.StreamWriter`."""
    writer.write(encode_message(message, max_bytes=max_bytes))
    await writer.drain()


def get_peer_uid(sock: socket.socket) -> int:
    """Return the kernel-verified peer UID for a connected Unix domain socket."""
    if not hasattr(socket, "SO_PEERCRED"):
        raise ProtocolError(
            ErrorCode.UNAUTHORIZED_PEER,
            "SO_PEERCRED is unavailable on this platform",
            recoverable=False,
        )
    cred_size = struct.calcsize("3i")
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, cred_size)
        _pid, uid, _gid = struct.unpack("3i", raw)
    except (OSError, struct.error) as exc:
        raise ProtocolError(
            ErrorCode.UNAUTHORIZED_PEER,
            f"failed to inspect peer credentials: {exc}",
            recoverable=False,
        ) from exc
    return uid


def verify_peer_uid(sock: socket.socket, *, expected_uid: int | None = None) -> int:
    """Verify the Unix-socket peer belongs to `expected_uid` (defaults to current UID)."""
    peer_uid = get_peer_uid(sock)
    target = os.getuid() if expected_uid is None else expected_uid
    if peer_uid != target:
        raise ProtocolError(
            ErrorCode.UNAUTHORIZED_PEER,
            f"unauthorized peer uid {peer_uid} (expected {target})",
            recoverable=False,
        )
    return peer_uid


__all__ = [
    "APPROVAL_DECISIONS",
    "BRAIN_MAX_LINE_BYTES",
    "BUTTON_NAMES",
    "CONTROL_MAX_LINE_BYTES",
    "CONTROL_OPS",
    "ENGINE_TO_HOST_MESSAGES",
    "Envelope",
    "ErrorCode",
    "FRAME_REASONS",
    "HOST_TO_ENGINE_MESSAGES",
    "INK_ITEM_KINDS",
    "INK_OPS",
    "JOB_PHASES",
    "MAX_ERROR_CHARS",
    "MAX_FRAME_DIM",
    "MAX_JPEG_BYTES",
    "MAX_MSG_ID_CHARS",
    "MAX_OVERLAY_ITEMS",
    "MAX_OVERLAY_LABEL_CHARS",
    "MAX_PHASE_HINT_CHARS",
    "MAX_PROMPT_CHARS",
    "MAX_SLEEP_MS",
    "MAX_TYPE_TEXT_CHARS",
    "MODES",
    "PROMPT_SOURCES",
    "PROTOCOL_NAME",
    "PROTOCOL_VERSION",
    "STEP_KINDS",
    "STOP_SOURCES",
    "ProtocolError",
    "build_control_reply",
    "build_envelope",
    "build_fault_envelope",
    "decode_control_request",
    "decode_envelope",
    "encode_message",
    "get_peer_uid",
    "new_message_id",
    "read_ndjson_line_async",
    "read_ndjson_line_sync",
    "validate_action_batch",
    "validate_ink_update",
    "validate_open_session",
    "validate_screen_frame",
    "validate_switch_mode",
    "validate_user_prompt",
    "verify_peer_uid",
    "write_ndjson_line_async",
]
