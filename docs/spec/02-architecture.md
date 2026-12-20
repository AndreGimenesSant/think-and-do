# 02 — System Architecture

## 1. Overview

Think and Do runs as **four collaborating local components** inside the user's graphical Wayland session, with **no open TCP port**, **no root daemon**, and **no cloud backend**:

1. **Brain Engine (`think-and-do`, Python package `think_and_do`):** Managed by a systemd user service (`think-and-do-brain.service`). Hosts the Unix domain socket `brain.sock`, manages configuration and secrets, runs the closed-loop agent, enforces safety rules, dispatches actions, and streams model replies via provider adapters.
2. **Linux Desktop Host (`think-and-do-linux`, single Rust crate):** Persistent user-session daemon launched on demand (or at login if the user chooses). Owns the Wayland ScreenCast + PipeWire video stream, native Wayland virtual pointer/keyboard (or RemoteDesktop portal fallback), GlobalShortcuts emergency stop monitor, Hyprland IPC monitor (cursor takeover + active window), live overlay state projection, and the control Unix socket `control.sock`.
3. **Voice Coordinator (`think-and-do-voice`, refactored Python helper):** Runs short-lived CLI commands plus optional background worker processes for single-shot recording (`voice-run`), continuous hands-free EnergyVAD (`handsfree-run`), and FIFO continuation queue draining (`queue-run`). Calls `pw-record` and Superwhisper CLI, and sends control commands to `control.sock`.
4. **Omarchy Shell Plugin (Quickshell QML bar widget):** Renders the top-bar orb, command popup, floating companion pill (below the MacBook notch), permanent Listening badge, floating answer card, and full-screen click-through overlay canvas. Reads state snapshots and invokes `think-and-do-voice` / `think-and-do-linux` control commands.

## 2. Target Repository Layout & Size Budget

Total target size for the rebuilt codebase: **~10,000–14,000 lines**.

| Path | Language | Responsibility | Rough Budget |
| :--- | :--- | :--- | :--- |
| `crates/think-and-do-linux/` | Rust | Single Wayland-only desktop host crate (portal D-Bus, PipeWire frames, virtual pointer/keyboard, keymap, Hyprland IPC, JPEG encoding, `brain.sock` client, `control.sock` server, fakes for tests) | 3,000–4,000 LOC |
| `src/think_and_do/` | Python 3.11+ | Engine server, config, redaction, IPC protocol codec, action grammar, self-verifying loop, guards, safety gate, provider adapters, `doctor`, CLI, setup helper | 4,500–6,000 LOC |
| `scripts/omarchy/` | Python + Bash | Voice coordinator (`think-and-do-voice`), installer (`install.sh`), uninstaller (`uninstall.sh`) | 1,800–2,200 LOC |
| `plugin/omarchy/` | QML + JSON | Omarchy Quickshell bar widget, popup, companion pill, answer card, drawing canvas | 1,200–1,500 LOC |
| `tests/` | Python + Rust | Unit and integration tests with fake compositor, fake PipeWire source, fake providers, fake STT | excluded from runtime budget |

## 3. Data Flow

```mermaid
flowchart LR
    User["User (Keyboard / Mouse / Voice)"]
    Plugin["Omarchy Bar Plugin (QML)"]
    Voice["Voice Coordinator (think-and-do-voice)"]
    SW["Superwhisper CLI + pw-record"]
    Host["Linux Desktop Host (think-and-do-linux, Rust)"]
    Engine["Brain Engine (think-and-do, Python)"]
    Wayland["Hyprland + Wayland + PipeWire + Portals"]
    LLM["Model Provider (CLI / API / Local)"]

    User -->|"click / type / shortcut"| Plugin
    User -->|"speech / Hey Do"| SW
    SW -->|"16kHz PCM / transcript"| Voice
    Plugin -->|"submit / toggle / stop"| Voice
    Plugin -->|"read state JSON"| Voice
    Voice -->|"control.sock (JSON lines)"| Host
    Host <-->|"desktop.json (atomic 0600)"| Plugin
    Host <-->|"brain.sock (JSON lines, tad.ipc/1)"| Engine
    Wayland <-->|"ScreenCast, Virtual Input, GlobalShortcuts, Hyprland IPC"| Host
    Engine <-->|"HTTPS SSE / local HTTP / sandboxed CLI stdio"| LLM
```

## 4. Runtime Directory & Persistent File Layout

### 4.1 Private Runtime Directory: `$XDG_RUNTIME_DIR/think-and-do/` (mode `0700`)

Both the engine and the host MUST create this directory with mode `0700`, reject it if it is a symlink or owned by another UID, and tighten permissions to `0700` if needed. On startup failure when `$XDG_RUNTIME_DIR` is missing or unset (outside explicit `--runtime-dir` test overrides), both fail closed with a clear error rather than falling back to shared `/tmp`.

| Path | Owner Process | Mode | Purpose |
| :--- | :--- | :--- | :--- |
| `brain.sock` | Engine | `0600` | Primary IPC socket speaking `tad.ipc/1` between desktop host and engine |
| `control.sock` | Host | `0600` | Local control socket for CLI, Voice Coordinator, and Omarchy plugin |
| `desktop.json` | Host | `0600` | Atomically written live host snapshot (state, mode, overlay items, pending approval, last error) |
| `voice.json` | Voice | `0600` | Atomically written single-shot recording/transcribing status and hands-free metadata |
| `queue.json` | Voice | `0600` | FIFO list of queued continuation prompts (max 6 items) |
| `queue.lock` | Voice | `0600` | `flock` mutex serializing queue reads/writes |
| `host.lock` | Voice | `0600` | `flock` mutex preventing duplicate concurrent daemon launches |
| `voice.pid`, `handsfree.pid`, `queue.pid` | Voice | `0600` | PID files for background worker processes |
| `ephemeral-frames/` | Engine | `0700` | Parent directory for per-turn RAM-backed temporary frame directories used solely by CLI providers (`agy`, `claude`); swept on engine startup and cleaned in `finally:` |
| `logs/` | All | `0700` | Bounded plain-text operational logs (`engine.log`, `host.log`, `voice.log`, `handsfree.log`, `queue.log`) with size rotation; zero screenshots, zero secrets |

### 4.2 Persistent User Directories

| Path | Mode | Purpose |
| :--- | :--- | :--- |
| `~/.config/think-and-do/` | `0700` | Configuration directory |
| `~/.config/think-and-do/config.toml` | `0600` | Non-secret TOML configuration |
| `~/.config/think-and-do/env` | `0600` | Optional API keys (`KEY=value`), loaded by systemd `EnvironmentFile=-%h/.config/think-and-do/env` |
| `~/.local/state/think-and-do/acting.lock` | `0600` | Fixed-path per-user `flock` ensuring at most one live Drive actor runs at a time (even if `XDG_RUNTIME_DIR` is altered) |
| `~/.local/bin/think-and-do` | symlink | Points to the project `.venv/bin/think-and-do` entry point |
| `~/.local/bin/think-and-do-linux` | `0755` | Compiled standalone Rust host binary |
| `~/.local/bin/think-and-do-voice` | `0755` | Voice coordinator script |
| `~/.local/share/applications/io.thinkanddo.app.desktop` | `0644` | Desktop entry required for `xdg-desktop-portal-hyprland` `GlobalShortcuts` registration |
| `~/.config/systemd/user/think-and-do-brain.service` | `0644` | Systemd user unit managing the engine |
| `~/.config/omarchy/plugins/<plugin-id>/` | `0755` | Installed Omarchy shell plugin (`manifest.json`, `BarWidget.qml`) |

## 5. Process Lifecycles

### 5.1 Brain Engine (`think-and-do-brain.service`)

```ini
[Unit]
Description=Think and Do AI Brain Engine (local Unix socket)
After=graphical-session.target network-online.target

[Service]
Type=simple
WorkingDirectory=%h/.local/state/think-and-do
EnvironmentFile=-%h/.config/think-and-do/env
ExecStart=%h/.local/bin/think-and-do serve
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=default.target
```

Lifecycle steps:
1. Validate runtime dir ownership and permissions (`0700`); purge any stale subdirectories inside `ephemeral-frames/`.
2. Load `~/.config/think-and-do/config.toml` (fail fast on invalid schema; refuse to serve Drive/Guide/Answer jobs if `provider` is empty, while still reporting a clear `provider_unconfigured` fault so the UI stays informative).
3. Bind `brain.sock` atomically (`unlink` stale socket only if no live listener accepts connections), set mode `0600`.
4. Accept client connections; each connection owns an independent session object with its own frame ring, active job handle, typed-line safety history, and mode (`drive` / `guide` / `answer`).
5. On `SIGTERM`/`SIGINT`: cancel any active job, send `job_state` halted, wait briefly for provider subprocess cleanup, remove `brain.sock`, and exit `0`.

### 5.2 Linux Desktop Host (`think-and-do-linux --daemon`)

1. Launched lazily on the first voice/text request or via the bar popup power toggle (serialized via `host.lock`). Before starting the host, the voice coordinator ensures `think-and-do-brain.service` is started via `systemctl --user start`.
2. Connects to the compositor portal (`ScreenCast`), triggering the display picker once. Opens the PipeWire stream and waits up to 5 s for the first frame.
3. Initializes input backend (`zwlr_virtual_pointer_manager_v1` + `zwp_virtual_keyboard_manager_v1` if advertised; else `RemoteDesktop` portal) when `drive` is permitted; otherwise keeps input disabled (`read-only` stub).
4. Registers app ID `io.thinkanddo.app` and binds emergency stop shortcut (`think-and-do-stop`) via `org.freedesktop.portal.GlobalShortcuts`. On Hyprland, verifies a real `global` bind exists in `hyprctl binds`. If missing in Drive-capable mode, fails closed with setup instructions.
5. Connects to `brain.sock`, performs `open_session` handshake, binds `control.sock` (`0600`), and writes `desktop.json` (`0600`).
6. Runs a tight ~50 ms event loop:
   - Poll emergency stop channel (highest priority).
   - Check Hyprland cursor displacement for physical mouse-move takeover (Drive mode, active job, no pending approval).
   - Accept non-blocking commands on `control.sock`.
   - Read incoming events from `brain.sock` (execute step batches, update overlay state, request frames, emit outcomes).
   - Capture and publish frames when a job is active (on action completion, on `request_frame`, and on ~1.2 s polling interval; paused while waiting on user confirmation so the active turn's frame is never evicted).
7. On engine disconnect: release all held input immediately, cancel active job state, mark `desktop.json` as `reconnecting`, and retry connecting to `brain.sock` every 2 s with exponential cap at 10 s while keeping the ScreenCast stream alive so the user never has to re-pick their monitor.
8. On `shutdown` / `SIGTERM` / `SIGINT`: cancel active job, release all held modifiers and mouse buttons, close Wayland/PipeWire/portal sessions, remove `control.sock`, and write `running: false, state: "stopped"` to `desktop.json`.

### 5.3 Voice Coordinator Workers

- **Single-shot (`voice-run`):** Spawned per push-to-talk invocation; records PCM16 16 kHz mono via `pw-record`, runs EnergyVAD, auto-closes on end-of-speech pause or 20 s cap, transcribes via Superwhisper CLI, dispatches to `control.sock`, deletes temp WAV, exits.
- **Hands-free (`handsfree-run`):** Persistent while the user's Hands-Free toggle is on; pauses VAD while `voice.pid` owns the mic; automatically exits if the host daemon stays unreachable for > 6 s.
- **Queue watcher (`queue-run`):** Spawned only when `queue.json` is non-empty; drains queued continuations one at a time after each clean task completion, then exits immediately when the queue empties.

## 6. Concurrency & Failure Isolation

- **One active job per session, one live Drive actor per user:** Starting a new `user_prompt` with `replace_active: true` cancels the previous job atomically before spawning the next. Across separate sessions or CLI runs, `~/.local/state/think-and-do/acting.lock` prevents two Drive actors from fighting over the same desktop.
- **No stuck UI states:** If a provider fails before a job transitions to `started`, the engine emits `fault` followed by terminal `job_state(phase="failed")`, and the host resets `desktop.json` back to `idle` so the bar orb never wedges in `thinking`.
- **Single-threaded event safety on the host:** Because PipeWire buffers arrive on a dedicated thread and portal signals arrive on a shortcut thread, both communicate with the host's main loop via bounded channels / mutex-guarded latest-frame slots—never blocking the main loop's 50 ms stop/takeover check.
- **Memory discipline (8 GiB laptop):** Only the newest raw PipeWire frame is kept in host RAM. Engine frame ring stores at most `8` encoded JPEGs (typically < 1 MiB total). Overlay drawing list is capped at `24` items. Action history buffers are bounded ring queues.
