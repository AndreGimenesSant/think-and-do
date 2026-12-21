# Architecture

Think and Do is a local-first, Wayland-native AI desktop copilot and visual instructor built for **Omarchy Linux** (Arch + Hyprland + Wayland).

## Overview

```mermaid
flowchart LR
    UI["Omarchy Bar Plugin (BarWidget.qml)"]
    Voice["Voice Coordinator (think-and-do-voice)"]
    Host["Rust Desktop Host (think-and-do-linux)"]
    Brain["Python Brain Engine (think-and-do)"]
    Wayland["Hyprland / Wayland / Portals / PipeWire"]
    Provider["Configured AI Provider (CLI, API, or Local)"]

    UI -->|"execDetached / state JSON"| Voice
    Voice -->|"tad.ipc/1 control.sock (0600)"| Host
    Host <-->|"tad.ipc/1 brain.sock (0600, SO_PEERCRED)"| Brain
    Host <-->|"grim + j/monitors, Virtual Input, GlobalShortcuts"| Wayland
    Brain -->|"Frames + Grammar Prompt"| Provider
```

## Components

### 1. Rust Desktop Host (`crates/think-and-do-linux`)

A single Wayland-only daemon with zero X11 or AT-SPI dependencies:

- **Zero-picker native Hyprland capture (`grim_capture.rs`, `hyprland.rs`):**
  - Queries Hyprland directly over its Unix IPC socket (`j/monitors`, 30 ms timeout) to track the currently focused enabled monitor, handling HiDPI scale factors, multi-monitor offsets, and 90°/270° rotated transforms (`transform.rem_euclid(4)`).
  - Runs `grim -c -o <monitor> -s <factor> -t jpeg -q <quality> -` strictly in memory (stdout → `Vec<u8>`, zero disk screenshots), draining stdout/stderr concurrently with `poll(2)` and a bounded 3-second timeout.
  - Parses exact JPEG `(width, height)` directly from SOF markers (`frame_codec.rs`) without decoding pixels, retrying once at lower quality (`50`) if a frame exceeds `MAX_JPEG_BYTES`.
  - Updates `current_bounds()` dynamically on every capture so `screen_frame` logical dimensions and `action_batch` pointer mapping always match the focused monitor.
- **Automatic portal fallback (`portals.rs`, `pipewire_stream.rs`):**
  - Falls back cleanly to `xdg-desktop-portal` `ScreenCast` + PipeWire SHM capture (with optional `RemoteDesktop` input fallback) when not running Hyprland, when `grim` is unavailable, or when native Wayland virtual input is unavailable.
- **Virtual input & emergency stops (`wl_input.rs`, `keymap.rs`, `portals.rs`):**
  - Uses Wayland virtual keyboard/pointer protocols with evdev XKB keymaps (zero reload for ASCII; safe dynamic pool for Unicode).
  - Supports hardware-grade `GlobalShortcuts` emergency stop (`Super + Shift + Esc`), `control.sock` halt, and `48 px` Euclidean mouse-move takeover in `Drive` mode, releasing all held keys/buttons immediately.
  - Resolves UI language (`pt` / `en`) from `THINK_AND_DO_LANG`, then `~/.config/think-and-do/config.toml`, then `LC_ALL` / `LANG`.

### 2. Local-Only IPC (`tad.ipc/1`)

- All IPC is NDJSON over private Unix domain sockets under `$XDG_RUNTIME_DIR/think-and-do/` (`0700` directory, `0600` sockets/state/logs, zero TCP ports):
  - `brain.sock` (`2 MiB` max line): bidirectional daemon ↔ Python brain engine session, frames, action batches, step outcomes, overlay updates, and approvals.
  - `control.sock` (`64 KiB` max line): CLI, bar widget, and voice coordinator control requests (`submit`, `halt`, `switch_mode`, `approve`, `clear_overlay`, `status`, `shutdown`).
- Every socket connection verifies matching peer UID via `SO_PEERCRED`.

### 3. Python Brain Engine (`src/think_and_do`)

- **Closed-loop execution:** Requests fresh frames after actions, splits `type` + `return` to verify and repair input, enforces `max_new_tabs`, detects repeat/scroll loops, and enforces strict read-only modes (`Guide` and `Answer`) independently from the host daemon.
- **Safety gate (`safety/`):** Hard-deny command rules, launch target validation, configurable close/quit confirmation (`confirm_close_quit`), secret redaction prior to truncation, and untrusted-screen prompt hygiene.
- **Bring-your-own-model providers (`providers/`):** No hardcoded default model. Supports subscription CLIs (`agy:`, `claude-cli:`, `codex:`), direct HTTP APIs (`gemini:`, `openai:`, `anthropic:`, `openrouter:`), and local/custom OpenAI-compatible endpoints (`ollama:`, `lmstudio:`, `openai-compatible:`).
  - CLI adapters stage screenshots solely in `$XDG_RUNTIME_DIR/think-and-do/ephemeral-frames/` (`0700`/`0600`), delete them immediately after each turn, verify executable trust, and kill subprocesses on any disallowed tool call or symlink escape.
  - Omarchy/Linux user tool paths (`~/.local/bin`, `~/.local/share/mise/shims`, `~/.npm-global/bin`, `~/.bun/bin`, `~/.claude/local/claude`) are checked explicitly while preserving trust validation.
- **Defaults tuned for fast vision turns:** `max_frame_width = 1152`, `jpeg_quality = 65` (consistent across Python config, installer template, and Rust host defaults).

### 4. Voice Coordinator (`scripts/omarchy/think-and-do-voice`)

- Optional voice capture using `pw-record` (PipeWire, mono 16 kHz) and pure-Python `EnergyVAD` (0% GPU while silent), plus optional local Superwhisper STT capped at `20 s`. Text-only mode works out of the box when Superwhisper is not installed (`stt_backend = "none"`).
- **Hands-free `"Hey Do"` loop:** Fuzzy wake-word matching, 45-second conversational follow-up window after responses, FIFO continuation queue (`"and then..."` / `"e depois..."`), and atomic mid-action steering (`replace_active = true`).
- **Speaker-bleed shield & zero-token local controls:** Detects live speaker playback via `pactl` and MPRIS to suppress false ambient triggers, handles instant 0-token `"pause"` / `"resume"` media commands, multilingual stop words, voice approvals, and mode switches.
- Discovers Wayland/Hyprland/D-Bus session variables via `build_daemon_env()` and exports `THINK_AND_DO_LANG` so the Rust host matches `config.toml`'s language immediately.

### 5. Omarchy Quickshell Plugin (`plugin/omarchy/BarWidget.qml`)

- Follows live Omarchy theme tokens (`Commons.Color.popups.*`) and switches dynamically between English (`en-US`) and Portuguese (`pt-BR`).
- Uses `textFormat: Text.PlainText` on every `Text` node to prevent rich-text/link injection from untrusted screen content.
- **2D opposite-quadrant floating orb (`companionPill`):** Full-screen transparent overlay masked strictly to `orbColumn` (`mask: Region { item: orbColumn }`, 100% click-through elsewhere). Tracks `activeCursor` or the latest drawing with a `0.45..0.55` hysteresis deadband, glides smoothly in both X and Y (`Style.duration(320)`, `Easing.OutCubic`) to the opposite quadrant of active actions/annotations, avoids colliding with the right-side `answerPanel`, stays sticky while busy, and returns to notch-safe top-center when idle.
- **Click-through canvas (`screenOverlay`):** Renders boxes, highlights, ellipses, circles, curved Bezier arrows, numbered steps, labels, and a live secondary cursor with click ripple animation.
