# 03 — Local IPC Protocol (`tad.ipc/1`)

This specification defines a fresh, local-only protocol replacing network sockets entirely. There is **no TCP port**, **no HTTP server**, and **no WebSocket server**.

## 1. Transports & Security

| Socket | Path | Listener | Client(s) | Permissions | Pattern |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Engine socket | `$XDG_RUNTIME_DIR/think-and-do/brain.sock` | Brain Engine (`think-and-do serve`) | Linux Host (`think-and-do-linux`) | `0600` (dir `0700`) | Persistent full-duplex NDJSON stream (one connection per session) |
| Control socket | `$XDG_RUNTIME_DIR/think-and-do/control.sock` | Linux Host (`think-and-do-linux --daemon`) | Voice Coordinator, Omarchy plugin, CLI control flags | `0600` (dir `0700`) | Request/reply NDJSON (one request line → one reply line → close) |

Security requirements:
- Before binding either socket, verify the parent directory is owned by the current UID, is not a symlink, and has mode `0700`.
- Reject peer connections whose `SO_PEERCRED` UID does not equal the listener's own UID.
- Never allow arbitrary remote URLs or TCP host/port flags for normal operation.

## 2. Framing & Versioning

- **Encoding:** UTF-8 JSON objects, one per line, terminated by `\n` (NDJSON). No embedded unescaped newlines. No `NaN` or `Infinity` floats.
- **Line limits:**
  - `brain.sock`: maximum line length **2 MiB** (accommodates base64-encoded 1280px–2560px JPEG screenshots with generous headroom). Oversized lines are rejected with `fault(code="frame_too_large")` without crashing the session.
  - `control.sock`: maximum line length **64 KiB**.
- **Version field:** Every message on both sockets carries `"v": 1`.
  - If a peer receives an unknown major version (`v != 1`), reply with `fault(code="protocol_mismatch", recoverable=false)` (or `{"v":1,"ok":false,"error_code":"protocol_mismatch",...}` on `control.sock`) and close the connection.
  - Unknown *optional fields* inside `body` are ignored for forward compatibility within `v = 1`.
  - Unknown *message names* (`msg` / `op`) return `fault(code="unknown_message", recoverable=true)` without dropping the connection.

## 3. `brain.sock` Common Envelope

Every message in both directions on `brain.sock` uses this envelope:

```json
{
  "v": 1,
  "msg": "open_session",
  "id": "m_01J9XK2B7Q",
  "ts": 1766232000123,
  "sid": "sess_a8f41c",
  "body": {}
}
```

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `v` | integer | yes | Protocol major version (`1`). |
| `msg` | string | yes | Message type name (snake_case). |
| `id` | string | yes | Unique sender-generated message ID (opaque, 1–64 ASCII chars). |
| `ts` | integer | yes | Sender monotonic or Unix epoch timestamp in milliseconds. |
| `sid` | string \| null | no | Session ID assigned by `session_ready`; omitted or `null` on `open_session`. |
| `body` | object | yes | Message-specific payload. |

## 4. `brain.sock` Messages — Host → Engine

### 4.1 `open_session`
First message sent after connecting. Handshake must complete within 5 s.

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `client_name` | string | yes | E.g. `"think-and-do-linux/1.0"`. |
| `mode` | enum | yes | `"drive"` \| `"guide"` \| `"answer"`. |
| `drive_permitted` | boolean | yes | `true` only when the host was started with Drive consent **and** a verified emergency-stop shortcut. |
| `confirmations` | boolean \| null | no | Session preference; `null` inherits engine config. A client cannot weaken config if config enforces confirmations unless explicitly permitted by local user policy. |
| `ui_lang` | string | no | `"en"` \| `"pt"` (optional override for localized notes/labels). |
| `capabilities` | string[] | yes | Feature tags, e.g. `["ink", "answer_card", "hyprland_ipc", "second_cursor", "virtual_input"]`. |
| `displays` | object[] | yes | `[{ "id": 1, "origin_x": 0, "origin_y": 0, "logical_w": 1280, "logical_h": 832, "scale": 2.0 }]`. |

```json
{"v":1,"msg":"open_session","id":"m_1","ts":1766232000000,"body":{"client_name":"think-and-do-linux/1.0","mode":"drive","drive_permitted":true,"confirmations":false,"ui_lang":"pt","capabilities":["ink","answer_card","hyprland_ipc","second_cursor","virtual_input"],"displays":[{"id":1,"origin_x":0,"origin_y":0,"logical_w":1280,"logical_h":832,"scale":2.0}]}}
```

### 4.2 `close_session`
Graceful teardown.
- `body`: `{ "reason": "shutdown" | "mode_switch" | "user_exit" }`

### 4.3 `screen_frame`
Delivers one captured display image in memory (never written to disk by the protocol).

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `seq` | integer | yes | Strictly increasing frame counter starting at `1`. |
| `display_id` | integer | yes | Display ID from `open_session`. |
| `width` | integer | yes | Encoded image width in pixels (`1..=2560`). |
| `height` | integer | yes | Encoded image height in pixels (`1..=2560`). |
| `logical_w` | number | yes | Source logical width (points) for HiDPI mapping. |
| `logical_h` | number | yes | Source logical height (points) for HiDPI mapping. |
| `captured_ms` | integer | yes | Host timestamp when the PipeWire buffer was captured. |
| `reason` | enum | yes | `"initial"` \| `"action"` \| `"poll"` \| `"heartbeat"` \| `"requested"`. |
| `mime` | string | yes | `"image/jpeg"`. |
| `data_b64` | string | yes | Standard base64-encoded JPEG bytes (max decoded 1.4 MiB). |
| `cursor` | object \| null | no | `{ "x": 640, "y": 416 }` in logical display coords, if known. |

### 4.4 `host_status`
Periodic or change-driven desktop metadata from Hyprland IPC and input state.

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `held_keys` | string[] | yes | Currently held virtual modifier/mouse names. |
| `cursor` | object \| null | no | `{ "x": 640, "y": 416 }` in global logical coords. |
| `active_window` | object \| null | no | `{ "class": "chromium", "title": "YouTube", "address": "0x...", "workspace": 1 }` (from `hyprctl -j activewindow`). |
| `window_count` | integer \| null | no | Total client count from `hyprctl -j clients` (used for tab/window heuristics & change detection). |
| `drive_permitted` | boolean | no | Updated permission flag; setting `false` immediately stops any Drive job and drops to `guide`. |

### 4.5 `user_prompt`
Starts a new agent job or atomically steers the active job.

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `text` | string | yes | Non-empty user instruction (trimmed, max 4000 chars). |
| `source` | enum | yes | `"popup"` \| `"voice"` \| `"handsfree"` \| `"queue"` \| `"cli"`. |
| `replace_active` | boolean | no | Default `false`. When `true` and a job is active, the engine cancels the active job silently (no error toast), preserves prior context/queue semantics, and launches this prompt atomically. |
| `chained_from` | object \| null | no | Optional `{ "prev_request": "...", "prev_summary": "..." }` supplied by the FIFO queue coordinator. |
| `mode_override` | enum \| null | no | Optional `"drive"` \| `"guide"` \| `"answer"` for this single job (cannot escalate to `drive` when `drive_permitted` is `false`). |

```json
{"v":1,"msg":"user_prompt","id":"m_9","ts":1766232012400,"sid":"sess_a8f41c","body":{"text":"click the second video instead","source":"handsfree","replace_active":true,"chained_from":null}}
```

### 4.6 `cancel_job`
Cancels the active job immediately without closing the session.
- `body`: `{ "reason": "user_stop" | "queue_clear" | "timeout", "scope": "job" }`

### 4.7 `emergency_stop`
Highest-priority abort triggered by `GlobalShortcuts`, mouse-move takeover, or explicit stop button.
- `body`: `{ "source": "shortcut" | "mouse_move" | "ui" | "signal", "detail": "optional text" }`
- Engine immediately cancels the running provider stream, aborts pending approvals, refuses further `action_batch` dispatches for that job, and replies with `job_state(phase="halted")`.

### 4.8 `approval_response`
Replies to an `approval_prompt`.
- `body`: `{ "approval_id": "apr_04", "decision": "allow" | "deny" }`

### 4.9 `switch_mode`
Changes session mode without tearing down the PipeWire stream or reopening the share picker.
- `body`: `{ "mode": "drive" | "guide" | "answer" }`
- Engine halts any active job, clears mode-specific transient state, validates `drive_permitted` if switching to `"drive"`, and replies with `session_ready` (updated mode) or `fault(code="drive_not_permitted")`.

### 4.10 `step_outcome`
Reports execution result for each step in an `action_batch` (or batch failure).

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `job_id` | string | yes | Job owning the batch. |
| `batch_id` | string | yes | Batch identifier. |
| `step_id` | string | yes | Step identifier within the batch. |
| `ok` | boolean | yes | `true` if injected/applied successfully. |
| `error_code` | string \| null | no | Error code when `ok` is `false`. |
| `error` | string \| null | no | Short human-readable diagnostic (max 300 chars). |
| `posted_ms` | integer \| null | no | Host timestamp right after input injection finished. |
| `duration_ms` | integer | yes | Execution duration in milliseconds. |
| `cursor_after` | object \| null | no | Post-action physical cursor `{ "x": ..., "y": ... }` from Hyprland IPC (baseline for takeover detection). |

### 4.11 `ink_feedback`
Informs the engine when the user clears or dismisses overlay annotations.
- `body`: `{ "action": "cleared" | "dismissed", "ids": ["h1"] }`

### 4.12 `ping`
Keepalive probe; engine replies with `pong`.

## 5. `brain.sock` Messages — Engine → Host

### 5.1 `session_ready`
Sent after `open_session` and after `switch_mode`.

```json
{
  "v": 1,
  "msg": "session_ready",
  "id": "e_1",
  "ts": 1766232000010,
  "sid": "sess_a8f41c",
  "body": {
    "session_id": "sess_a8f41c",
    "engine_version": "1.0.0",
    "mode": "drive",
    "provider_label": "agy:model-name",
    "coord_space": "norm1000",
    "limits": {
      "max_turns": 12,
      "max_seconds": 120,
      "max_new_tabs": 1
    }
  }
}
```

### 5.2 `job_state`
Lifecycle notification for a job.

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `job_id` | string | yes | Unique ID assigned when the job starts. |
| `phase` | enum | yes | `"started"` \| `"completed"` \| `"asked"` \| `"unverified"` \| `"halted"` \| `"replaced"` \| `"stuck"` \| `"limit_reached"` \| `"timed_out"` \| `"failed"`. |
| `summary` | string \| null | no | Short summary in user's language (for `completed`, `asked`, `unverified`, `halted`). |
| `error_code` | string \| null | no | Present when `phase` is `"failed"`, `"stuck"`, `"limit_reached"`, or `"timed_out"`. |
| `error` | string \| null | no | Redacted user-facing message (max 300 chars). |
| `turns` | integer | no | Turn count consumed so far / total. |
| `verified` | boolean \| null | no | Whether post-action visual verification passed. |
| `replaced_by` | string \| null | no | New `job_id` when `phase` is `"replaced"` (host ignores late terminal events for replaced jobs). |

### 5.3 `phase_hint`
Short status label for the companion pill and bar tooltip.
- `body`: `{ "job_id": "job_12", "label": "Typing search query" }` (max 48 chars).

### 5.4 `request_frame`
Requests an immediate fresh capture (for post-action verification, initial observation, or after stale change).
- `body`: `{ "job_id": "job_12", "why": "initial" | "verify" | "stale" }`

### 5.5 `action_batch`
Contains 1 or more validated, safety-cleared OS input steps (never sent in `guide` or `answer` modes—host also enforces this as defense-in-depth).

```json
{
  "v": 1,
  "msg": "action_batch",
  "id": "e_15",
  "ts": 1766232002300,
  "sid": "sess_a8f41c",
  "body": {
    "job_id": "job_12",
    "batch_id": "bat_3",
    "frame_size": [1280, 832],
    "steps": [
      { "step_id": "st_1", "kind": "click", "args": { "x": 640, "y": 140, "button": "left", "count": 1 } },
      { "step_id": "st_2", "kind": "sleep", "args": { "ms": 150 } },
      { "step_id": "st_3", "kind": "type_text", "args": { "text": "skydive openai" } },
      { "step_id": "st_4", "kind": "key_chord", "args": { "keys": ["Return"] } }
    ]
  }
}
```

Step `kind` values and `args` (all coordinates in **encoded frame pixels**, converted from `norm1000` by the engine before dispatch):

| `kind` | `args` |
| :--- | :--- |
| `move` | `{ "x": int, "y": int }` |
| `click` | `{ "x": int, "y": int, "button": "left"\|"right"\|"middle", "count": 1..3 }` |
| `drag` | `{ "x1": int, "y1": int, "x2": int, "y2": int }` |
| `scroll` | `{ "x": int, "y": int, "dx": int, "dy": int }` |
| `button_hold` | `{ "button": "left"\|"right"\|"middle" }` |
| `button_release` | `{ "button": "left"\|"right"\|"middle" }` |
| `key_chord` | `{ "keys": string[] }` (e.g. `["Ctrl", "t"]`, `["Return"]`) |
| `key_hold` | `{ "key": string }` (modifiers only) |
| `key_release` | `{ "key": string }` (modifier name or `"all"`) |
| `type_text` | `{ "text": string }` (UTF-8, max 2000 chars) |
| `sleep` | `{ "ms": int }` (`0..=10000`) |
| `launch_target` | `{ "target": string }` (URL, app alias, or absolute/tilde path) |
| `release_all` | `{}` |

Host executes steps strictly in order. If any step fails or `emergency_stop` fires mid-batch, remaining steps are skipped, held inputs are released, and `step_outcome(ok=false)` is sent.

### 5.6 `ink_update`
Controls overlay drawings, second-cursor preview, and answer card (coordinates normalized to `0.0..=1.0` of display dimensions).

```json
{
  "v": 1,
  "msg": "ink_update",
  "id": "e_16",
  "ts": 1766232002310,
  "sid": "sess_a8f41c",
  "body": {
    "op": "add",
    "items": [
      { "item_id": "d_1", "kind": "box", "x": 0.15, "y": 0.10, "w": 0.30, "h": 0.08, "label": "Search bar", "color": "#38bdf8", "persist": false }
    ],
    "cursor": { "x": 0.30, "y": 0.14, "action": "click" },
    "answer_text": null
  }
}
```

- `op`: `"add"` | `"replace"` | `"remove"` | `"clear"` | `"cursor"` | `"answer"`
- Item `kind`: `"box"` | `"circle"` | `"ellipse"` | `"arrow"` | `"line"` | `"step"` | `"label"` | `"card"` | `"point"`
- Geometry fields (normalized `0.0..=1.0`): `x`, `y`, `w`, `h`, `x2`, `y2`, `r`, `step_num` (1–99), `label` (max 120 chars), `color` (`#RRGGBB`), `persist` (boolean).
- Host caps stored drawings at `24` (dropping oldest first).

### 5.7 `assistant_note`
Short message shown in the inline speech bubble / popup reply area.
- `body`: `{ "job_id": "job_12" | null, "kind": "progress" | "question" | "done" | "answer", "text": "...", "expects_reply": bool }`

### 5.8 `approval_prompt`
Requests explicit user confirmation before executing a gated step.
- `body`: `{ "approval_id": "apr_04", "job_id": "job_12", "step_summary": "Close browser tab (Ctrl+W)", "risk_category": "close_or_quit", "expires_s": 60 }`
- Host pauses frame-eviction polling while an approval is pending and suspends mouse-move takeover (so clicking Allow does not cancel the job).

### 5.9 `fault`
Non-fatal or fatal error report.
- `body`: `{ "code": "...", "message": "...", "recoverable": bool, "job_id": string | null, "action_hint": string | null }`

### 5.10 `pong`
Reply to `ping`.

## 6. `control.sock` Messages — Caller → Host → Caller

Single line in, single line out.

### 6.1 Request Operations

| `op` | Extra Fields | Description |
| :--- | :--- | :--- |
| `submit` | `text` (string), `wait` (bool, default `false`), `replace_active` (bool, default `false`), `source` (string), `chained_from` (object \| null) | Sends a user prompt to the engine. If `wait: true`, holds the connection open until the job reaches a terminal state (bounded by timeout). |
| `halt` | `reason` (string, optional) | Triggers emergency stop immediately and releases held input. |
| `switch_mode` | `mode` (`"drive"\|"guide"\|"answer"`) | Switches mode live without restarting capture. |
| `approve` | `approval_id` (string), `allow` (bool) | Responds to the pending approval dialog. |
| `clear_overlay` | — | Clears drawings, answer card, inline notice, and secondary cursor; notifies engine via `ink_feedback`. |
| `status` | — | Returns the full `desktop.json` snapshot. |
| `shutdown` | — | Gracefully stops active job, releases input, closes sockets, and exits host process. |

Example:
```json
{"v":1,"op":"submit","text":"open gmail in a new tab","replace_active":false,"source":"voice","wait":false}
```

### 6.2 Reply Format

```json
{
  "v": 1,
  "ok": true,
  "error_code": null,
  "error": null,
  "state": { "...": "full desktop.json snapshot" },
  "notes": [],
  "steps_run": 0
}
```

## 7. Standard Error Codes

| Code | Scope | Meaning | Recoverable |
| :--- | :--- | :--- | :--- |
| `protocol_mismatch` | IPC | Unsupported `v` value. | no |
| `unknown_message` | IPC | Unrecognized `msg` or `op`. | yes |
| `invalid_payload` | IPC | Missing/invalid field type or out-of-range coordinate. | yes |
| `frame_too_large` | IPC | NDJSON line exceeds 2 MiB or decoded JPEG exceeds 1.4 MiB. | yes |
| `unauthorized_peer` | IPC | `SO_PEERCRED` UID mismatch. | no |
| `provider_unconfigured` | Engine | No `provider` selected in `config.toml`. | no (user runs setup) |
| `provider_missing_key` | Engine | Required API key env var is unset. | no |
| `provider_auth_failed` | Engine | HTTP 401/403 or CLI signed out. | no |
| `provider_quota_exceeded` | Engine | Vendor quota / billing / credit exhaustion (distinct from transient 429). | no |
| `provider_rate_limited` | Engine | Transient HTTP 429 / throttling. | yes |
| `provider_timeout` | Engine | Provider exceeded turn/connect deadline. | yes |
| `provider_unreachable` | Engine | Network error or local Ollama/LM Studio server down. | yes |
| `provider_model_not_found` | Engine | Model ID rejected by vendor/server. | no |
| `provider_tool_violation` | Engine | CLI provider tried a disallowed tool or out-of-dir read; subprocess killed. | no (for that job) |
| `provider_bad_output` | Engine | Unparseable reply/stream or truncated JSON. | yes (1 retry) |
| `drive_not_permitted` | Both | Drive action or switch requested without consent or stop shortcut. | yes |
| `mode_read_only` | Both | OS input attempted in `guide` or `answer` mode. | yes |
| `actor_locked` | Engine | Another live Drive process holds `acting.lock`. | yes |
| `safety_blocked` | Engine | Hard-deny rule rejected command. | yes |
| `approval_denied` | Engine | User denied confirmation or approval expired. | yes |
| `tab_limit_reached` | Engine | Action would exceed the task's new-tab/window cap. | yes |
| `loop_detected` | Engine | Repeated identical action or cycle with no progress. | no (job stops `stuck`) |
| `no_screen_frame` | Engine | No screenshot received within startup deadline. | yes |
| `input_failed` | Host | Virtual pointer/keyboard or portal injection error. | yes |
| `wayland_disconnected` | Host | Wayland socket closed or compositor error. | no |
| `pipewire_failed` | Host | PipeWire stream error or first-frame timeout. | no |
| `portal_cancelled` | Host | User cancelled the ScreenCast picker dialog. | no |
| `stop_shortcut_missing` | Host | GlobalShortcuts backend or Hyprland bind missing. | no |
