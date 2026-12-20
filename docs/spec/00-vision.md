# 00 — Product Vision, Principles, Non-Goals, and Glossary

## 1. Vision

**Think and Do** is an open-source, local-first, real-time AI desktop copilot and visual instructor built exclusively for **Omarchy Linux** (Arch Linux + Hyprland + Wayland).

It sees the user's active display, reasons about what is currently on screen, and either:
- **Acts** on the user's behalf with native Wayland virtual mouse and keyboard input (**Drive** mode),
- **Teaches** directly on top of any application using non-intrusive visual annotations and floating cards without touching OS input (**Guide** mode), or
- **Answers** questions about what is visible on screen in a concise floating card with zero OS input and zero annotation clutter (**Answer** mode).

Interactions happen naturally through the Omarchy top bar widget, keyboard shortcuts, single-shot push-to-talk voice, or always-listening hands-free voice triggered by the wake word **"Hey Do"**. Users bring their own AI model—via signed-in subscription CLIs, direct vendor API keys, or local OpenAI-compatible servers—with no locked-in default model and no hosted backend.

## 2. Core Principles

1. **Omarchy-Native Simplicity:** Target only Wayland + Hyprland + PipeWire on Arch/Omarchy Linux. Eliminate cross-platform abstractions so the entire rebuilt codebase stays compact (~10,000–14,000 lines total), readable, and maintainable.
2. **Closed-Loop Self-Verification:** Every action loop follows *observe → plan → act → verify → self-correct*. A task is marked complete only when the visible screen state satisfies an explicit success criterion—never merely because the model emitted a completion verb.
3. **Human Always in Control:** Instant takeover must work reliably through multiple independent paths: moving the physical mouse/trackpad past a displacement threshold during Drive mode, pressing the compositor-level emergency stop shortcut (`Super+Shift+Escape`), speaking a stop word in hands-free mode, or clicking Stop in the bar widget or floating pill.
4. **Local-Only IPC & Least Privilege:** Components communicate solely over owner-only Unix domain sockets (`0600`) inside a private runtime directory (`0700`). No TCP ports are opened. API keys stay in a `0600` environment file and are never forwarded to CLI provider subprocesses or logged.
5. **Ephemeral Visual Privacy:** Screen frames stay in memory by default. When a CLI-based model adapter must inspect a frame as a file, the frame is written to a `0700` RAM-backed temporary directory (`$XDG_RUNTIME_DIR`) with `0600` permissions and deleted immediately when the turn finishes.
6. **Hardware Respect (Low-RAM, Fanless Laptops):** The system must run smoothly on 8 GiB RAM fanless laptops without pinning local GPUs or running unbounded local transcription jobs. Idle hands-free voice monitoring consumes 0% GPU and 0 LLM tokens; speech capture enforces a hard 20-second ceiling.
7. **Zero Locked-In Default Model:** The repository ships no hard-coded default provider or model. Users select their provider and model during interactive setup or via configuration, and can change it at any time.
8. **Bring Your Own Speech Stack:** Text commands work out of the box without any STT tool. Voice uses PipeWire (`pw-record`) plus Superwhisper CLI for short local phrases (cloud STT optional only if explicitly configured).

## 3. Non-Goals

The following are explicitly out of scope for this rebuild (see `future.md` for items deferred to later phases):
- macOS, Windows, or X11 display-server support.
- Window-isolated Private capture mode or AT-SPI Background element-action mode.
- Real-time bidirectional audio/video streaming APIs (e.g., Live/Realtime WebSocket models).
- External pointer-model services.
- Telemetry, analytics, crash reporting, or remote auto-updaters (`.dmg`, `.msi`, AppImage updaters).
- Exposed MCP servers, saved automation routines, or per-application persistent notes.
- Bundled cloud relay, multi-user server, or remote network control. All commands originate from the local user session on the same computer.
- Downloading or installing AI CLI tools or model weights silently without user confirmation.

## 4. Glossary

| Term | Meaning |
| :--- | :--- |
| **Brain / Engine** | The Python package (`think_and_do`) running as a user service that manages configuration, provider adapters, the self-verifying agent loop, safety checks, and IPC sessions on `brain.sock`. |
| **Linux Host / Client** | The single Rust binary (`think-and-do-linux`) that owns the Wayland ScreenCast + PipeWire stream, virtual input devices, GlobalShortcuts stop monitor, Hyprland IPC queries, mouse-move takeover detection, and `control.sock`. |
| **Voice Coordinator** | The local controller (`think-and-do-voice`) handling single-shot voice capture, continuous hands-free EnergyVAD, wake-word detection, barge-in routing, FIFO queue chaining, and Superwhisper CLI calls. |
| **Omarchy Plugin** | The Quickshell QML bar widget providing the mini orb, command popup, floating companion pill, permanent Listening badge, answer card, and full-screen click-through overlay. |
| **Drive Mode (`drive`)** | Full interactive mode: the engine may inject mouse and keyboard events (subject to safety rules, confirmations, and human takeover) and show live cursor/annotation previews. |
| **Guide Mode (`guide`)** | Read-only visual instructor mode: OS input is strictly refused in both engine and host; responses use annotations (`box`, `arrow`, `circle`, `step`, `label`) and floating cards so the user performs each step. |
| **Answer Mode (`answer`)** | Read-only question-answering mode: OS input is strictly refused and geometric screen drawings are omitted; replies render concisely in the floating answer card and/or inline bubble. |
| **Barge-In / Steering** | Sending a correction or stop command while a task is actively running. Corrections atomically replace the active job while preserving context and any queued continuations. |
| **Action Chaining (FIFO Queue)** | Saying or typing an additive continuation (e.g., *"and then…"*, *"e depois…"*) while a job is running so it executes sequentially right after the current job finishes cleanly. |
| **Follow-Up Window** | A configurable period after a task completes (default 18 s) during which hands-free mode accepts direct speech without requiring the wake word. |
| **Normalized 1000 Grid (`norm1000`)** | A coordinate convention where `(0, 0)` is top-left and `(1000, 1000)` is bottom-right of the captured image, independent of display resolution. Converted to pixel/logical space internally before safety checks or execution. |
| **Logical vs. Physical Pixels** | On HiDPI `@2x` displays, a compositor reports logical points (e.g., `1280×832`) while PipeWire buffers may arrive at physical resolution (e.g., `2560×1664`). The host normalizes all coordinates against the active stream geometry. |
| **Hey Do** | The default wake phrase for hands-free standby activation. |
