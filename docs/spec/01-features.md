# 01 — Feature Catalog

This document defines every capability retained for the rebuilt **Think and Do** codebase, organized by priority:
- **P0 (Core / Release Blocker):** Required for a usable, safe, Omarchy-native copilot.
- **P1 (Important Enhancement):** Retained features that complete daily workflow ergonomics and diagnostics.

## 1. Execution Modes

| ID | Feature | Priority | User Story |
| :--- | :--- | :--- | :--- |
| F-01 | **Drive mode** | P0 | As a user, I can ask Think and Do to perform tasks on my desktop using mouse clicks, drags, scrolling, typing, and keyboard shortcuts while watching a live secondary cursor and progress pill. |
| F-02 | **Guide mode (visual instructor)** | P0 | As a user learning an application (such as a DAW or creative editor), I can switch to Guide mode so the assistant never clicks or types, and instead points with curved arrows, boxes, circles, numbered step badges, labels, and a floating answer card. |
| F-03 | **Answer mode** | P0 | As a user with a quick question about what is visible on screen, I can switch to Answer mode to receive a direct written reply in a floating card with zero OS input and no drawing clutter over my workspace. |
| F-04 | **One-click and voice mode switching** | P0 | As a user, I can switch among `drive`, `guide`, and `answer` from the bar popup or by voice command without restarting the daemon or re-picking my screen. |

## 2. Closed-Loop Agent Behavior

| ID | Feature | Priority | User Story |
| :--- | :--- | :--- | :--- |
| F-05 | **Observe–plan–act–verify–self-correct loop** | P0 | As a user, I want the assistant to inspect a fresh screenshot after acting, verify whether the intended state actually appeared, and correct itself before reporting completion. |
| F-06 | **Typed-text verification and typo repair** | P0 | As a user, when the assistant types into a search bar or input field, I want it to check the rendered text on screen and, if characters were dropped or transposed, select all and retype cleanly instead of submitting garbled text. |
| F-07 | **Loop & runaway guards** | P0 | As a user, I want hard guardrails (max 2 identical consecutive actions when the screen does not change, cycle detection, default cap of 1 new tab/window per task unless requested, turn/time budgets, and no-screen-change detection) so the agent never loops endlessly or opens dozens of tabs. |
| F-08 | **Explicit completion criteria** | P0 | As a user, I want the assistant to declare `done` immediately once the requested goal is visibly satisfied on screen—never after a no-op action and never continuing to scroll or open extra tabs after succeeding. |
| F-09 | **Clarification instead of guessing** | P1 | As a user, when my request is genuinely ambiguous (e.g., multiple matching contacts or search results), I want the assistant to ask a concise question inline and pause for my reply rather than acting on a guess. |
| F-10 | **Mid-action steering** | P0 | As a user, when the assistant takes a wrong turn mid-task, I can immediately speak or type a correction that atomically cancels the active turn, preserves task context, and replans without losing queued follow-ups. |
| F-11 | **FIFO action chaining** | P1 | As a user, I can say or type additive continuations (e.g., *"and then…"*, *"e depois…"*) while a job is running so follow-up steps run automatically in order once the current job completes cleanly. |

## 3. Linux Wayland Host & Input

| ID | Feature | Priority | User Story |
| :--- | :--- | :--- | :--- |
| F-12 | **Persistent ScreenCast + PipeWire capture** | P0 | As a user, I pick my monitor once when the daemon starts and can send unlimited requests without reopening the compositor's share picker. |
| F-13 | **HiDPI & multi-monitor coordinate mapping** | P0 | As a user on a `@2x` laptop display (or multi-monitor layout), clicks and overlay annotations land accurately regardless of logical vs. physical buffer sizes. |
| F-14 | **Native Wayland virtual input** | P0 | As a user on Hyprland/wlroots, Drive mode uses `zwlr_virtual_pointer_manager_v1` and `zwp_virtual_keyboard_manager_v1` (with `org.freedesktop.portal.RemoteDesktop` fallback where virtual input globals are absent), supporting ASCII, uppercase/shifted symbols, shortcuts, and accented Unicode characters reliably. |
| F-15 | **Hyprland IPC integration** | P0 | As a user on Hyprland, the host queries live cursor coordinates and active-window/client metadata over Hyprland's Unix socket for mouse-move takeover, tab/window counting, and self-launch guards. |
| F-16 | **Local-only Unix socket IPC** | P0 | As a privacy-conscious user, no TCP port is ever opened; the engine and host talk exclusively over `0600` Unix domain sockets inside `$XDG_RUNTIME_DIR/think-and-do/`. |

## 4. Safety & Human Takeover

| ID | Feature | Priority | User Story |
| :--- | :--- | :--- | :--- |
| F-17 | **Global emergency stop (`Super+Shift+Escape`)** | P0 | As a user, pressing `Super+Shift+Escape` stops any active task instantly via `org.freedesktop.portal.GlobalShortcuts`, releases all held keys/buttons, and returns control to me. |
| F-18 | **Physical mouse-move interrupt** | P0 | As a user in Drive mode, moving my mouse or trackpad past a configurable threshold (default 48 logical pixels) immediately halts the task, releases held input, and reports takeover. |
| F-19 | **Hard-deny & self-launch rules** | P0 | As a user, I am protected from destructive shell strings, piped remote script execution, and the model attempting to launch another Think and Do agent instance. |
| F-20 | **Configurable confirmations** | P0 | As a user, I can enable or disable confirmation prompts for high-risk actions (sending, deleting, purchasing, credentials, closing tabs/windows, quitting apps), replying by clicking Allow/Deny or speaking yes/no. |
| F-21 | **Secrets & subprocess isolation** | P0 | As a user, API keys reside only in `~/.config/think-and-do/env` (`0600`), never appear in logs or errors, and are stripped from CLI provider subprocess environments. |
| F-22 | **No persistent screenshots on disk** | P0 | As a user, screenshots remain in RAM; CLI adapters receive frames only inside ephemeral `0700` dirs under `$XDG_RUNTIME_DIR` (`0600` files) deleted immediately at turn end. |

## 5. Voice & Hands-Free Control

| ID | Feature | Priority | User Story |
| :--- | :--- | :--- | :--- |
| F-23 | **Single-shot voice with auto end-of-speech** | P0 | As a user, I can trigger push-to-talk (`Super+Shift+V` or right-clicking the bar icon), speak naturally, and have recording stop and execute automatically when I pause—with zero second click required. |
| F-24 | **Hands-free standby with wake word "Hey Do"** | P0 | As a user, I can toggle always-listening mode where local EnergyVAD uses 0% GPU and 0 LLM tokens during silence, and triggers only on the multi-word wake phrase **"Hey Do"** (plus configured aliases)—never on a bare *"do"*, *"Do que…"*, or *"Do you…"*. |
| F-25 | **Post-task follow-up window** | P1 | As a user in hands-free mode, I can speak follow-ups directly without repeating **"Hey Do"** for a configurable window (default 18 s, extended when the assistant asked a question). |
| F-26 | **Mid-action voice barge-in & multilingual stop words** | P0 | As a user in hands-free mode, I can say *"stop"*, *"para"*, *"cancela"*, *"allow"*, *"deny"*, *"guide mode"*, *"clear queue"*, or a correction mid-action without repeating the wake word and with fast pause detection (< 1 s). |
| F-27 | **20-second hard voice cap & Superwhisper STT** | P0 | As a user on a fanless laptop, every voice capture is hard-capped at 20 s and transcribed through Superwhisper CLI (local short phrases by default; cloud optional only if configured explicitly). |
| F-28 | **Text-only fallback** | P0 | As a user without Superwhisper installed, typing commands in the popup works completely without errors, and voice controls clearly indicate that Superwhisper is missing. |

## 6. Model Providers

| ID | Feature | Priority | User Story |
| :--- | :--- | :--- | :--- |
| F-29 | **Bring-your-own provider (no default model)** | P0 | As a user, I choose my provider and model at setup time from `agy:<model>`, `claude-cli:<model>`, optional `codex:<model>`, direct API keys (`gemini:`, `openai:`, `anthropic:`, `openrouter:`), or local OpenAI-compatible servers (`ollama:`, `lmstudio:`, `openai-compatible:`). |
| F-30 | **CLI provider tool-jail** | P0 | As a user of `agy:` or `claude-cli:` (or `codex:`), the CLI runs inside an empty temp workspace with fail-closed monitoring that kills the subprocess immediately if it tries to invoke any tool other than reading the current frame. |
| F-31 | **Explicit error & quota classification** | P0 | As a user, when a provider runs out of quota, hits rate limits, fails auth, or times out, I see a clear, actionable message (e.g., quota exhausted—switch model/provider) without leaked secrets or silent hangs. |

## 7. Omarchy Desktop Integration, Setup & Diagnostics

| ID | Feature | Priority | User Story |
| :--- | :--- | :--- | :--- |
| F-32 | **Omarchy bar plugin & overlay** | P0 | As an Omarchy user, I see a compact glowing orb in the top bar, a keyboard-focusable command popup with a Drive/Guide/Answer selector, a notch-safe floating companion pill (positioned below the MacBook notch and dodging top-edge actions), a permanent **Listening** (*"Ouvindo"*) badge while hands-free is active, a floating answer card, and a click-through drawing canvas. |
| F-33 | **Bilingual UI (EN / PT-BR)** | P1 | As a user, all UI labels, status pills, notices, and assistant replies follow my configured language (`en-US` or `pt-BR`) or system locale. |
| F-34 | **Interactive installer (missing deps only)** | P0 | As a user, running the installer detects already-installed system tools (`python`, `rust`/`cargo`, `clang`, `pkgconf`, `gcc`, `libpipewire`, `pipewire`), installs only missing Arch packages, lists available models (including `agy models`), saves config/env with `0600`, registers Hyprland keybindings safely, and verifies them with `hyprctl reload` + `hyprctl configerrors`. |
| F-35 | **Clean uninstaller** | P1 | As a user, I can cleanly stop services, remove binaries, desktop entry, systemd unit, and shell plugin without deleting my repository or losing personal config files unless requested. |
| F-36 | **Diagnostics (`doctor` and `doctor --ping`)** | P0 | As a user, `think-and-do doctor` inspects Wayland/portal/PipeWire/Hyprland/voice/provider readiness and `doctor --ping` sends a minimal text turn to verify live connectivity and detect quota/auth failures. |
