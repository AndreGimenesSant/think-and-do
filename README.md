# Think and Do

Real-time AI desktop copilot and visual instructor built natively for **Omarchy Linux** (Arch + Hyprland + Wayland).

Speak or type a request, and Think and Do can **act** on your screen (`Drive`), **guide** you visually with click-through arrows and numbered steps (`Guide`), or **answer** questions in a floating card (`Answer`) — all over private local Unix sockets with **zero TCP ports** and **no hardcoded default AI model**.

## Highlights

- **Wayland-native single Rust host (`think-and-do-linux`):** Captures frames via `xdg-desktop-portal` + PipeWire (SHM-only, zero X11, zero AT-SPI), injects input via Wayland virtual keyboard/pointer protocols with evdev XKB keymaps, and registers a hardware-grade `GlobalShortcuts` emergency stop.
- **Closed-loop Python Brain Engine (`think-and-do`):** Verifies screen changes after actions, splits `type` + `return` to detect and repair typos, caps tab creation (`max_new_tabs = 1`), detects repeat/scroll loops, and enforces strict read-only modes.
- **Local-only IPC (`tad.ipc/1`):** NDJSON over `$XDG_RUNTIME_DIR/think-and-do/brain.sock` (`2 MiB` max line) and `control.sock` (`64 KiB` max line), directory `0700`, files/sockets `0600`, peer UID verified via `SO_PEERCRED`.
- **Three Live Modes:** Switch between **Drive**, **Guide**, and **Answer** from the bar widget, voice, or CLI without restarting screen capture.
- **Hands-Free `"Hey Do"` Voice & Barge-In:** Pure-Python `EnergyVAD` (0% GPU in silence), optional local Superwhisper STT (hard `20 s` cap protecting fanless laptops), zero-token stop/approve/mode commands, FIFO chaining queue, and atomic mid-action steering.
- **Omarchy Theme & Language Integration:** Quickshell bar plugin (`plugin/omarchy/`) follows Omarchy theme colors (`Commons.Color.popups.*`), clears display notches (`margins.top: Style.space(44)`), dodges the active cursor near the top band, renders a permanent `Listening` / `Ouvindo` badge, and switches live between English (`en-US`) and Portuguese (`pt-BR`).

## Architecture

```mermaid
flowchart LR
    UI["Omarchy Bar Plugin (BarWidget.qml)"]
    Voice["Voice Coordinator (think-and-do-voice)"]
    Host["Rust Desktop Host (think-and-do-linux)"]
    Brain["Python Brain Engine (think-and-do)"]
    Wayland["Hyprland / Wayland Portals / PipeWire"]
    Provider["Configured AI Provider (CLI, API, or Local)"]

    UI -->|"execDetached / state JSON"| Voice
    Voice -->|"tad.ipc/1 control.sock (0600)"| Host
    Host <-->|"tad.ipc/1 brain.sock (0600, SO_PEERCRED)"| Brain
    Host <-->|"ScreenCast, GlobalShortcuts, Virtual Input"| Wayland
    Brain -->|"Frames + Grammar Prompt"| Provider
```

## Modes

| Mode | Behavior | Screen Input |
| :--- | :--- | :--- |
| **Drive (`drive`)** | Executes verified clicks, shortcuts, typing, and scrolling to finish tasks. | Allowed (guarded by `safety/`, stop shortcut & 48 px mouse takeover) |
| **Guide (`guide`)** | Draws click-through boxes, arrows, circles, numbered steps, and labels to teach you. | **Blocked** (enforced by both engine and Rust host) |
| **Answer (`answer`)** | Answers questions about what is currently on screen in a scrollable right-side card. | **Blocked** (enforced by both engine and Rust host) |

## Hands-Free Voice, Queue & Mid-Action Steering

Voice capture is optional and uses `pw-record` (PipeWire, mono 16 kHz) plus pure-Python `EnergyVAD`. Set `stt_backend = "none"` in `[voice]` if you prefer text-only control.

- **Wake phrase:** Say **`Hey Do`** (fuzzy-matched for natural speech variants such as `"Ei, dou"`, `"Hey, Doe"`, `"Eidu"`, or `"Think and Do"`). Bare `"do"` in ordinary sentences is ignored.
- **Zero-token local commands:**
  - Stop & clear queue: `"stop"`, `"never mind"`, `"para"`, `"cancela"`, `"chega"`, `"arrête"`, `"stopp"`, `"стоп"`, `"止めて"`, `"停止"`, `"멈춰"`, `"रुको"`, `"إلغاء"`.
  - Approvals: `"allow"` / `"yes"` / `"permitir"` / `"sim"` or `"deny"` / `"no"` / `"negar"` / `"não"`.
  - Mode switch: `"drive mode"`, `"guide mode"`, `"answer mode"` (`"modo drive"`, `"modo guia"`, `"modo resposta"`).
- **FIFO Action Chaining Queue:** Say `"and then open my calendar"` / `"e depois abra meu Gmail"` while a task is running to queue the follow-up without interrupting the active job. The queue pauses if the agent asks a question and clears on errors, stops, or user takeover.
- **Atomic Mid-Action Steering:** Say a correction mid-task (`"no, click the second result"` / `"não, clica no segundo vídeo"`) to replace the active job atomically (`replace_active = true`) while keeping any queued follow-ups intact.
- **Hardware safety cap:** Capture duration is capped at **`20 s`** (`voice.max_seconds` cannot exceed `20`) to protect low-RAM fanless laptops.

## Supported AI Providers (Bring Your Own Model)

Think and Do ships with **zero hardcoded default models**. Pick your provider and model explicitly via the installer wizard or `think-and-do setup`:

| Category | Spec Format | Secret / Auth |
| :--- | :--- | :--- |
| Subscription CLIs | `agy:<model>`, `claude-cli:<model>`, `codex:<model>` | CLI login (`agy models` listed dynamically in setup) |
| Direct APIs | `gemini:<model>`, `openai:<model>`, `anthropic:<model>`, `openrouter:<model>` | `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY` |
| Local / Custom OpenAI-Compatible | `ollama:<vision-model>`, `lmstudio:<vision-model>`, `openai-compatible:<vision-model>` | Optional `OPENAI_COMPATIBLE_API_KEY`; non-loopback URLs require `https://` |

Secrets are stored in `~/.config/think-and-do/env` (`chmod 600`) and passed directly to the hardened systemd user service via `EnvironmentFile`.

## Installation (Omarchy Linux)

```bash
git clone https://github.com/AndreGimenesSant/think-and-do.git
cd think-and-do
./scripts/omarchy/install.sh --clean-build
```

What the installer does:

1. Checks required system packages (`python`, `rust`, `clang`, `pkgconf`, `gcc`, `libpipewire`, `pipewire`, `pipewire-audio`) and installs only what is missing.
2. Creates `.venv` and installs `think-and-do` editable.
3. Builds `crates/think-and-do-linux` with `--release -j2` (memory-safe for 8 GiB laptops) and cleans `target/` when `--clean-build` is passed.
4. Installs `~/.local/bin/think-and-do`, `think-and-do-linux`, `think-and-do-voice`, desktop entry `io.thinkanddo.app.desktop`, and the Omarchy shell widget in `~/.config/omarchy/plugins/andregimenessant.think-and-do/`.
5. Runs the interactive provider/model & language wizard (never silently selects a paid model).
6. Appends missing Hyprland keybindings to `~/.config/hypr/bindings.lua` with a private backup, `luac -p` syntax check, `hyprctl reload`, and automatic rollback if `hyprctl configerrors` reports any error.
7. Installs and starts `think-and-do-brain.service` (`UMask=0077`, `NoNewPrivileges=true`, Unix socket only) and runs `think-and-do doctor --ping`.

### Common Commands

```bash
# Re-run only the AI provider & language setup wizard
./scripts/omarchy/install.sh --configure-only

# Non-interactive install (keeps existing config or auto-detects CLI; else leaves provider="")
./scripts/omarchy/install.sh --non-interactive --clean-build

# Verify Wayland, portals, PipeWire, keybindings, runtime perms, and live model inference
think-and-do doctor --ping

# Clean uninstall (stops voice/queue/host/service; keeps ~/.config/think-and-do & bindings.lua)
./scripts/omarchy/uninstall.sh
```

## Hyprland Keybindings & Bar Controls

| Control | Action |
| :--- | :--- |
| `Super + Shift + Escape` | Emergency stop via `GlobalShortcuts` portal (`io.thinkanddo.app:think-and-do-stop`) |
| `Super + Shift + V` | Toggle single-shot push-to-talk voice (optional; requires Superwhisper) |
| **Left-click** bar orb | Open control popup (mode selector, voice, hands-free, silent text input, queue) |
| **Right-click** bar orb | Toggle single-shot push-to-talk voice |
| **Middle-click** bar orb | Emergency stop (cancels voice recording and halts host) |

Moving the mouse more than **`48 px`** during an active **Drive** job immediately hands control back to you and releases all held keys/buttons.

## Configuration & CLI

Configuration lives in `~/.config/think-and-do/config.toml` (`0600`). Working-directory configs are never loaded automatically. Key sections:

- Top-level: `provider`, `language` (`"en-US"` | `"pt-BR"`), `coord_space`, `frames_per_turn`, `max_frame_width`, `jpeg_quality`, `app_response_timeout_s`.
- `[loop]`: `max_turns_drive`, `max_turns_readonly`, `max_seconds_drive`, `max_seconds_readonly`, `max_new_tabs`, `verify_typing`, `max_type_retries`, `max_identical_turns`, `max_tokens`.
- `[safety]`: `drive_allowed`, `confirmations`, `confirm_close_quit`, `takeover_threshold_px`.
- `[voice]`: `stt_backend` (`"superwhisper"` | `"none"`), `max_seconds` (`5..=20`), `pause_ms`, `handsfree_wake_word`, `wake_words`, `handsfree_followup_s`.
- `[providers]`, `[providers.base_urls]`, `[providers.ollama]`.

CLI commands: `think-and-do serve`, `doctor [--ping] [--json]`, `setup`, `run --mode <drive|guide|answer> --text <prompt>`, `status`, `stop`, `version`.

## Safety & Privacy

- **Zero TCP exposure:** All local IPC runs over `0600` Unix sockets verified with `SO_PEERCRED`.
- **Credential protection:** Secret redaction runs before truncation; `env` and `config.toml` enforce `0600`; temporary screenshots in `ephemeral-frames/` are deleted immediately after each turn.
- **Plain-text overlay:** QML overlay text uses `textFormat: Text.PlainText` everywhere to prevent rich-text or link injection.
- **Prompt & action defenses:** Hard-deny command rules, configurable close/quit confirmations (`confirm_close_quit`), self-launch guard, and host-enforced read-only modes.

See [SECURITY.md](SECURITY.md) for details and private vulnerability reporting.

## Português (PT-BR) — Início Rápido

Copiloto de desktop e instrutor visual nativo para **Omarchy Linux** (Hyprland + Wayland), usando apenas sockets Unix locais (`tad.ipc/1`, sem portas TCP) e **sem modelo de IA padrão embutido**.

- **Instalar (seguro para laptops de 8 GB RAM):**
  ```bash
  ./scripts/omarchy/install.sh --clean-build
  ```
- **Trocar provedor/modelo ou idioma (`en-US` / `pt-BR`):**
  ```bash
  ./scripts/omarchy/install.sh --configure-only
  ```
- **Diagnosticar ambiente e testar inferência:**
  ```bash
  think-and-do doctor --ping
  ```
- **Modos:** **Drive** (executa com verificação), **Guide** (desenha setas e passos sem clicar) e **Answer** (responde em cartão flutuante sem agir).
- **Atalhos:** `Super + Shift + Esc` (parada de emergência), `Super + Shift + V` (falar por voz, opcional com Superwhisper), ou mova o mouse `> 48 px` em modo Drive para reassumir o controle.
- **Mãos-livres:** diga **`Hey Do`** (ou `"Ei, dou"`), use `"e depois..."` para enfileirar ações, corrija no meio da tarefa sem parar a fila, ou diga `"para"` / `"cancela"` para interromper com 0 tokens.
- **Desinstalar (mantém `~/.config/think-and-do/` e `bindings.lua`):**
  ```bash
  ./scripts/omarchy/uninstall.sh
  ```

## License

[MIT](LICENSE) — Copyright (c) 2026 AndreGimenesSant.
