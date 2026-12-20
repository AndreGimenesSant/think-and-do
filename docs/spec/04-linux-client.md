# 04 — Linux Desktop Host (`think-and-do-linux`)

The Linux Desktop Host is a single Wayland-only Rust crate (`think-and-do-linux`) that runs as a persistent user-session daemon. It contains **no X11 code**, **no AT-SPI code**, and **no macOS/Windows code**.

## 1. Responsibilities

1. Acquire and hold one persistent ScreenCast + PipeWire capture stream for the user-selected monitor.
2. Convert raw PipeWire frames to downscaled JPEG images entirely in RAM.
3. Inject mouse and keyboard input in `drive` mode via native Wayland virtual-input protocols (preferred on Hyprland/wlroots) or `org.freedesktop.portal.RemoteDesktop` (fallback).
4. Strictly refuse OS input in `guide` and `answer` modes regardless of what arrives over IPC.
5. Register and monitor the emergency stop shortcut via `org.freedesktop.portal.GlobalShortcuts` (verified against `hyprctl binds` on Hyprland).
6. Query Hyprland's local IPC socket for live cursor position, active window title/class, and client count.
7. Detect physical user mouse movement during active Drive jobs and abort immediately.
8. Project normalized overlay drawings, secondary cursor indicator, inline reply state, and answer card into `desktop.json` for the Omarchy shell plugin.
9. Speak `tad.ipc/1` on `brain.sock` (as client) and serve `control.sock` (as server).

## 2. CLI Flags & Modes

The binary supports exactly one primary action flag per invocation:

| Flag | Arguments | Behavior |
| :--- | :--- | :--- |
| `--daemon` | — | Start persistent host daemon; requires `--allow-drive` when `--mode drive` is set. |
| `--send` | `<text>` | Connect to `control.sock` and send `submit`. |
| `--wait` | (modifier with `--send`) | Block until the submitted job reaches a terminal state (bounded by `--seconds`). |
| `--replace` | (modifier with `--send`) | Set `replace_active: true` for atomic mid-task steering. |
| `--chained` | (modifier with `--send`) | Pass prior-task context metadata when chaining from the FIFO queue. |
| `--stop` | — | Send `halt` to `control.sock`. |
| `--set-mode` | `drive\|guide\|answer` | Send `switch_mode` to `control.sock`. |
| `--approve` | `<id> <yes\|no>` | Send `approve` to `control.sock`. |
| `--clear-overlay` | — | Send `clear_overlay` to `control.sock`. |
| `--status` | — | Send `status` and pretty-print the JSON snapshot. |
| `--quit` | — | Send `shutdown` to `control.sock`. |

Common optional flags:
- `--mode <drive|guide|answer>` (default: `guide` unless `--allow-drive` is also supplied for `drive`).
- `--allow-drive` (explicit user consent enabling Drive input; refused if no stop shortcut can be verified).
- `--runtime-dir <path>` (overrides `$XDG_RUNTIME_DIR/think-and-do`, intended for tests).
- `--max-frame-width <px>` (clamped `640..=2560`, default `1280`).
- `--takeover-px <px>` (physical mouse displacement threshold, default `48`, min `16`).
- `--seconds <n>` (wait timeout for `--send --wait`, default `120`).
- `--fake` (uses in-memory fake capture, input, monitor, and cursor backends for automated testing without Wayland or PipeWire).

Exit codes: `0` success, `1` runtime failure/stopped/denied, `2` invalid CLI arguments.

## 3. Screen Capture (Portal + PipeWire)

### 3.1 Session Acquisition
1. Connect to the session D-Bus (`org.freedesktop.portal.Desktop`, path `/org/freedesktop/portal/desktop`).
2. Subscribe to `org.freedesktop.portal.Request::Response` **before** issuing each portal method call so fast replies cannot be missed.
3. Call `ScreenCast.CreateSession` (or `RemoteDesktop.CreateSession` when falling back to RemoteDesktop input).
4. Call `ScreenCast.SelectSources` requesting:
   - Monitor source type (`1`), single stream (`multiple: false`).
   - Embedded cursor mode (`2`) so the model sees where the pointer actually is; if the backend rejects embedded cursor mode, retry once without `cursor_mode`.
5. Call `Start` (response timeout: **120 s**, since the user is interacting with the compositor picker dialog).
   - Response code `0`: success; extract first stream node ID, optional logical `position [x, y]`, and optional logical `size [w, h]`.
   - Response code `1`: fail cleanly with `portal_cancelled`.
   - Other code: fail with `pipewire_failed`.
6. Call `ScreenCast.OpenPipeWireRemote` to obtain the PipeWire file descriptor.

### 3.2 PipeWire Stream Thread
- Runs on a dedicated background thread using a PipeWire main loop; stops cleanly via a channel trigger on daemon drop.
- Requests **shared-memory CPU-readable raw video formats only** (no DMA-BUF modifiers): `BGRx`, `BGRA`, `RGBx`, `RGBA` (little-endian 32-bit pixels), framerate range `0..30` fps (preferred `5` fps).
- Keeps only the **single newest frame** in a mutex-guarded slot (minimizes RAM on 8 GiB laptops).
- First frame readiness: the portal starts before the compositor paints the first buffer. Wait up to **5 s** for the first frame; if none arrives, fail with `pipewire_failed`.
- When converting raw frames to RGB: respect row `stride` (which may include padding bytes), validate buffer bounds strictly against `stride * (h - 1) + w * 4`, drop the alpha/unused byte.

### 3.3 Downscaling & JPEG Encoding
- Downscale images wider than `max_frame_width` (default **1280 px**, matching `@2x` laptop logical resolution 1:1 while reducing vision token cost by ~2.25× compared to 1920 px) using integer box-averaging or clean area averaging.
- Encode as RGB JPEG in memory (quality **70**) with a pure-Rust encoder (no extra C image libs). Never write frames to disk.
- Reject encoded outputs larger than 1.4 MiB by stepping quality down once (e.g., to `55`) or failing with `frame_too_large`.

## 4. Coordinate System & HiDPI (`@2x`) Scaling

On a MacBook Air M3 or similar HiDPI laptop (`2560×1664` physical panel at scale `2.0`, `1280×832` logical points):

1. **Stream Bounds Determination:**
   - Use the portal stream's reported logical `[pos_x, pos_y]` (default `[0, 0]`) and `[size_w, size_h]` when both dimensions are positive.
   - If the portal omits `size` or reports `0×0`, fall back to the first PipeWire frame's pixel dimensions.
2. **Engine ↔ Host Coordinate Convention:**
   - The engine converts model outputs (whether `norm1000` or image pixels) into **encoded frame pixels** `[0..frame_w-1, 0..frame_h-1]` before sending `action_batch`.
   - When executing a pointer step on the host, scale from `[frame_w, frame_h]` to the stream's active coordinate box `[sx, sy, sw, sh]` first, then normalize into `[0..65535]` for Wayland absolute motion.
   - **Single-monitor HiDPI invariance:** Because pointer motion normalizes directly against `[sx, sy, sw, sh]` (and scales from frame ratios `x / frame_w`, `y / frame_h`), clicks remain exact whether the portal reported `1280×832` or `2560×1664`.
3. **Multi-Monitor Layout:**
   - Query `zxdg_output_manager_v1` / `zxdg_output_v1` for each `wl_output`'s logical position and logical size at connection time (and refresh on error/reconnect if needed).
   - Compute the total desktop bounding box `[dx, dy, dw, dh]`.
   - Locate the logical output whose origin matches the captured stream's `[sx, sy]` (within 1.5 logical px tolerance). Map normalized stream coordinates `(u, v)` into that output's sub-rectangle inside `[dx, dy, dw, dh]`, then scale to `[0..65535]`.
4. **Overlay Drawing Normalization:**
   - Every coordinate emitted in `ink_update` is normalized to `[0.0, 1.0]` relative to frame width/height so the QML canvas scales cleanly at any display DPR without querying physical pixels.

## 5. Drive-Mode Input Injection

### 5.1 Backend Selection
- On startup in `drive`-capable mode, probe the Wayland registry (`$WAYLAND_DISPLAY` under `$XDG_RUNTIME_DIR`).
- **Preferred (Hyprland / wlroots):** If `wl_seat`, `zwlr_virtual_pointer_manager_v1`, and `zwp_virtual_keyboard_manager_v1` are all advertised, use native Wayland virtual input (requires no root daemon and no external tools like `ydotool`).
- **Fallback:** Otherwise, request `org.freedesktop.portal.RemoteDesktop` (`keyboard | pointer`) in the same session as `ScreenCast` and use `NotifyPointerMotionAbsolute`, `NotifyPointerButton`, `NotifyPointerAxisDiscrete`, and `NotifyKeyboardKeysym`.
- **Read-Only Enforcement:** In `guide` and `answer` modes, do not allocate virtual input devices or request RemoteDesktop devices. If an `action_batch` ever arrives while in a read-only mode, reject it with `mode_read_only`.

### 5.2 Virtual Pointer Behavior
- Motion uses `motion_absolute` with extent `65535`, followed immediately by `frame`.
- When a `motion` is immediately followed by a button press, perform a `wl_display.sync` roundtrip and wait ~15 ms so hover/focus settles in Chromium, GTK, and Qt apps.
- Button press sends Linux evdev button codes (`BTN_LEFT=0x110`, `BTN_RIGHT=0x111`, `BTN_MIDDLE=0x112`), emits `frame`, roundtrips, and pauses briefly (~15 ms on press, ~40 ms on release).
- Scrolling emits discrete wheel axis events (`axis_source=wheel`, standard `15.0` in `24.8` fixed-point per detent, vertical/horizontal), followed by `frame`. Cap per-step detent count (e.g., max `100`) to prevent runaway scroll bursts.

### 5.3 Virtual Keyboard & XKB Keymap Rules
To avoid dropped characters, stuck modifiers, garbled typing (e.g. `"pen kydive"`), or accidental system actions:
- **Pre-populate standard real Linux evdev keycodes** (`<linux/input-event-codes.h>`) in the initial XKB v1 keymap for:
  - Modifiers (`Shift_L/R`, `Caps_Lock`, `Control_L/R`, `Alt_L/R`, `Super_L/R`),
  - Full US-QWERTY level-1/level-2 pairs (e.g., `a`/`A`, `1`/`!`, `/`/`?`),
  - Navigation (`Escape`, `Tab`, `Return`, `BackSpace`, `Delete`, `Insert`, `Home`, `End`, `Page_Up`, `Page_Down`, arrow keys), and `F1..F12`.
- **Zero keymap reloads for ASCII:** Uppercase letters and shifted ASCII symbols synthesize `Shift_L` press/modifier/release around the real hardware code rather than uploading a new keymap.
- **Safe dynamic pool for non-ASCII Unicode (e.g., `é`, `ç`, `ã`, `€`):** Allocate exclusively from real, unassigned-to-hardware-danger keycodes (`F13..F24` and safe international keys). Never touch unassigned Chromium/Ozone drop gaps (`195..=199`) or hardware trigger codes (`PrintScreen`, `Mute`, `Volume`, `Power`, `Suspend`, `Brightness`).
  - Keep currently held keysyms protected when evicting old dynamic slots.
  - Upload the NUL-terminated XKB v1 keymap via an **unlinked temporary file descriptor** (`SCM_RIGHTS`) inside `$XDG_RUNTIME_DIR/think-and-do/` (never leaving files behind).
  - After uploading a changed keymap, **re-send depressed modifier masks** (keymap reload resets compositor XKB modifier state), perform a `wl_display.sync` roundtrip, and pause ~25 ms so Chromium/Electron/Ozone clients apply the new keymap before receiving the keypress.
- **Key pacing during `type_text`:**
  - Insert a tiny settle delay (~2–4 ms) between key release and next key press (configurable if a slow app drops characters).
  - Reject control characters other than newline (`\n` → `Return`) and tab (`\t` → `Tab`).
- **Guaranteed release on abort/error:** Track every currently pressed key and mouse button. On any step failure, `emergency_stop`, mouse takeover, mode switch, engine disconnect, or daemon drop, release all held buttons and keys in reverse order and reset compositor modifiers to `0`.

### 5.4 Launching Targets (`launch_target`)
- Validate non-empty target (max 200 chars, no control chars).
- Reject shell metacharacter injection by invoking `Command::new` directly (never `sh -c`).
- Route `http://` / `https://` URLs and absolute or `~/` paths via `xdg-open` (detached, stdio redirected to `/dev/null`).
- Map well-known generic aliases (`browser`/`chromium`, `terminal`, `files`) to available Omarchy binaries (`omarchy-launch-browser`, `xdg-terminal-exec`, etc.), falling back to `gtk-launch` or bare HTTPS domain opening if the token looks like a domain name (contains `.`, no whitespace).

## 6. Global Emergency Stop (`GlobalShortcuts`)

1. Connect to D-Bus session bus and call `org.freedesktop.host.portal.Registry.Register` with app ID `io.thinkanddo.app` (overridable via `THINK_AND_DO_APP_ID`; must be the first portal call on that connection; best-effort for portals lacking `Registry`).
2. Create a `GlobalShortcuts` session and call `BindShortcuts` for shortcut ID `think-and-do-stop` with preferred trigger `SUPER+SHIFT+Escape` (or `LOGO+SHIFT+Escape`).
3. **Fail-closed verification:**
   - Standard portals must return a non-empty `trigger_description` for `think-and-do-stop`.
   - On Hyprland, `xdg-desktop-portal-hyprland` leaves `trigger_description` empty because binds live in Hyprland config. Run `hyprctl binds` (timeout 2 s) and verify a `global` dispatcher entry targets `io.thinkanddo.app:think-and-do-stop`. If absent, refuse Drive mode with `stop_shortcut_missing` and print the exact binding line to add.
4. Listen for `Activated` signals matching the session handle and shortcut ID on a dedicated thread.
5. **Thread-death safety:** If the shortcut monitor thread exits or disconnects while Drive mode is active, treat it immediately as an emergency stop so the user can never be left without a kill switch.

## 7. Hyprland IPC Integration

Communicate directly over Hyprland's session socket (`$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket.sock`) with short read/write timeouts (30 ms) so the 50 ms main loop never stalls:

| Command | Purpose | Parse Behavior |
| :--- | :--- | :--- |
| `cursorpos` | Live logical cursor `(x, y)` for mouse-move takeover baseline and checks | Split `"x, y"` into integers; ignore errors if temporarily unavailable |
| `j/activewindow` | Active window `class`, `title`, `address`, `workspace.id` | JSON object; forwarded in `host_status` when changed |
| `j/clients` | Total open window count & list of addresses | JSON array length; forwarded in `host_status` |
| `binds` | Startup verification of `think-and-do-stop` global shortcut | Block parser checking `dispatcher` is global and `arg`/description matches |

When `HYPRLAND_INSTANCE_SIGNATURE` is unset (e.g., headless tests or non-Hyprland wlroots compositors), Hyprland IPC degrades gracefully to `None` without crashing.

## 8. Physical Mouse-Move Interrupt (Takeover)

1. Enabled only when:
   - `mode == "drive"`,
   - a job is actively running,
   - no `approval_prompt` is currently pending, and
   - `--fake` is off and Hyprland `cursorpos` is available.
2. Baseline (`expected_cursor`) is recorded:
   - when a Drive job starts,
   - immediately after each host-injected `action_batch` completes (so the agent's own pointer motion never triggers self-takeover), and
   - immediately after the user approves an `approval_prompt` (so clicking **Allow** never triggers takeover).
3. On every 50 ms loop tick, compare live `cursorpos` with `expected_cursor`.
4. If Euclidean distance satisfies `dx² + dy² >= threshold_px²` (default **48** logical px):
   - Send `emergency_stop(source="mouse_move")` to `brain.sock`,
   - Immediately release all held keys and buttons,
   - Clear `active_cursor` and `pending_approval`,
   - Set `desktop.json` `state = "idle"`, localized label (e.g., `"You took control"` / `"Você assumiu o controle"`), and `last_say` note,
   - Notify any `--wait` caller on `control.sock` with `ok: false, error_code: "stopped"`.

## 9. Overlay State Projection & `desktop.json`

The host maintains the overlay state from incoming `ink_update`, `assistant_note`, `approval_prompt`, and `job_state` events, writing `desktop.json` atomically (`write .tmp` → `chmod 0600` → `rename`) whenever any field changes:

```json
{
  "running": true,
  "state": "acting",
  "mode": "drive",
  "session_id": "sess_a8f41c",
  "job_id": "job_12",
  "label": "Opening video",
  "last_request": "search for skydive openai on youtube",
  "last_say": "",
  "done_summary": "",
  "answer_card": "",
  "last_error": "",
  "error_code": "",
  "steps_total": 4,
  "pending_approval": null,
  "drawings": [],
  "active_cursor": { "x": 0.48, "y": 0.22, "action": "click", "seq": 3 },
  "updated_ms": 1766232005100
}
```

Valid `state` values: `"idle"`, `"thinking"`, `"acting"`, `"confirming"`, `"reconnecting"`, `"stopped"`.
- Maximum `drawings` retained: **24** (FIFO eviction of oldest).
- `clear_overlay` clears `drawings`, `answer_card`, `done_summary`, `last_say`, and `active_cursor`, and notifies the engine with `ink_feedback(action="cleared")`.
- On job start (`submit`), reset `last_error`, `error_code`, `last_say`, `done_summary`, `answer_card`, `active_cursor`, and `pending_approval` (keeping existing Guide drawings only if appropriate, or clearing stale ones—on `drive` job start, clear `active_cursor` and reset notices).

## 10. Timeouts & Failure Modes

| Stage | Timeout | Failure Behavior |
| :--- | :--- | :--- |
| D-Bus portal method call | 10 s | Return error; abort daemon startup |
| Portal user picker (`Response`) | 120 s | Return `portal_cancelled`; exit cleanly |
| PipeWire first frame | 5 s | Close PipeWire loop & portal session; return `pipewire_failed` |
| `brain.sock` connect / handshake | 5 s | On startup, retry up to 15 s if the engine service is still warming up; while running, reconnect silently |
| `control.sock` client read | 2 s | Drop stalled control connection without affecting active job |
| `Hyprland` IPC socket | 30 ms | Skip tick; log at debug rate only |
| Wayland wire read/write | 2 s | Release held input; fail step or reconnect/exit on fatal disconnect |
| Engine disconnect mid-run | immediate | Release all held input, mark `state="reconnecting"`, retain PipeWire stream, reconnect silently |
| Frame polling cadence | 1200 ms active / immediate on action or `request_frame` / paused while confirming | Guarantees fresh verification without flooding IPC |
| Stale replaced-job events | — | Track `replaced_job_ids` briefly so a late `halted`/`completed` event from a steered-away job never resets the new active job's state |
