# Think and Do

Real-time AI desktop copilot and visual instructor built natively for **Omarchy Linux** (Arch + Hyprland + Wayland).

Speak or type a request, and Think and Do can **act** on your screen (`Drive`), **guide** you visually with click-through arrows and numbered steps (`Guide`), or **answer** questions in a floating card (`Answer`) — all over private local Unix sockets with **zero TCP ports** and **no hardcoded default AI model**.

## Highlights

- **Zero-picker native Hyprland capture (`grim`):** Starts immediately with **no monitor picker dialog**, reads the focused monitor directly from Hyprland's IPC socket (`j/monitors`, HiDPI & rotation aware), follows the active monitor automatically in multi-monitor setups, and writes JPEGs strictly to stdout in memory (zero disk screenshots). Automatically falls back to `xdg-desktop-portal` + PipeWire SHM capture on non-Hyprland Wayland compositors or when `grim` is unavailable.
- **Wayland-native single Rust host (`think-and-do-linux`):** Zero X11 and zero AT-SPI. Injects input via Wayland virtual keyboard/pointer protocols with evdev XKB keymaps and registers a hardware-grade `GlobalShortcuts` emergency stop (`Super + Shift + Esc`).
- **Closed-loop Python Brain Engine (`think-and-do`):** Verifies screen changes after actions, splits `type` + `return` to detect and repair typos, caps tab creation (`max_new_tabs = 1`), detects repeat/scroll loops, and enforces strict read-only modes.
- **Local-only IPC (`tad.ipc/1`):** NDJSON over `$XDG_RUNTIME_DIR/think-and-do/brain.sock` (`2 MiB` max line) and `control.sock` (`64 KiB` max line), directory `0700`, files/sockets `0600`, peer UID verified via `SO_PEERCRED`.
- **Three Live Modes:** Switch between **Drive**, **Guide**, and **Answer** from the bar widget, voice, or CLI without restarting screen capture.
- **Text-first out of the box (voice optional):** Silent text input in the bar popup and CLI works immediately **without Superwhisper** (`stt_backend = "none"` is auto-configured when Superwhisper isn't installed). When Superwhisper is installed, you also unlock optional push-to-talk and hands-free **`"Hey Do"`** voice control (pure-Python `EnergyVAD`, 0% GPU in silence, hard `20 s` cap).
- **45s Conversational Follow-Up & Speaker-Bleed Shield:** After replying, hands-free stays in a 45-second follow-up window so you can continue naturally without repeating the wake phrase. Uses `pactl` + MPRIS playback detection to filter speaker bleed and handle instant 0-token `"pause"` / `"resume"` media commands.
- **2D Opposite-Quadrant Floating Orb & Omarchy Theme:** Quickshell bar plugin (`plugin/omarchy/`) follows Omarchy theme colors (`Commons.Color.popups.*`), keeps the entire overlay click-through except the orb (`mask: Region { item: orbColumn }`), glides smoothly in **X and Y to the opposite quadrant** of active actions or annotations so it never covers what Think and Do is clicking, returns to notch-safe top-center when idle, avoids colliding with the right-side Answer card, and switches live between English (`en-US`) and Portuguese (`pt-BR`).

See [docs/architecture.md](docs/architecture.md) for the full technical overview.

## Architecture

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

## Modes

| Mode | Behavior | Screen Input |
| :--- | :--- | :--- |
| **Drive (`drive`)** | Executes verified clicks, shortcuts, typing, and scrolling to finish tasks. | Allowed (guarded by `safety/`, stop shortcut & 48 px mouse takeover) |
| **Guide (`guide`)** | Draws click-through boxes, arrows, circles, numbered steps, and labels to teach you. | **Blocked** (enforced by both engine and Rust host) |
| **Answer (`answer`)** | Answers questions about what is currently on screen in a scrollable right-side card. | **Blocked** (enforced by both engine and Rust host) |

## Hands-Free Voice, Follow-Up, Speaker-Bleed Shield & Steering

Voice capture is **optional** and uses `pw-record` (PipeWire, mono 16 kHz) plus pure-Python `EnergyVAD`. Without Superwhisper, `install.sh` automatically sets `stt_backend = "none"` and text control works out of the box.

- **Wake phrase:** Say **`Hey Do`** (fuzzy-matched for natural speech variants such as `"Ei, dou"`, `"Hey, Doe"`, `"Eidu"`, or `"Think and Do"`). Bare `"do"` in ordinary sentences is ignored.
- **45s conversational follow-up:** After answering or completing a step, hands-free stays open for 45 seconds (`voice.handsfree_followup_s`) so you can speak follow-ups directly without repeating the wake phrase.
- **Speaker-bleed shield:** Detects active audio playback via `pactl` and MPRIS to ignore accidental ambient chatter from videos/calls, while keeping explicit wake phrases and zero-token media commands responsive.
- **Zero-token local commands:**
  - Media control: `"pause"` / `"pausa"` / `"resume"` / `"continua"` via MPRIS.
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
| Subscription CLIs | `claude-cli:opus`, `claude-cli:sonnet`, `claude-cli:`, `agy:<model>`, `codex:<model>` | CLI login (blank model uses the CLI's own active default; `agy models` listed dynamically in setup) |
| Direct APIs | `gemini:<model>`, `openai:<model>`, `anthropic:<model>`, `openrouter:<model>` | `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY` |
| Local / Custom OpenAI-Compatible | `ollama:<vision-model>`, `lmstudio:<vision-model>`, `openai-compatible:<vision-model>` | Optional `OPENAI_COMPATIBLE_API_KEY`; non-loopback URLs require `https://` |

CLI discovery automatically checks standard Omarchy/Linux user locations (`~/.local/bin`, `~/.local/share/mise/shims`, `~/.npm-global/bin`, `~/.bun/bin`, and `~/.claude/local/claude`) while preserving executable trust checks.

API keys are stored in `~/.config/think-and-do/env` (`chmod 600`) and passed directly to the hardened systemd user service via `EnvironmentFile`.

## Installation (Omarchy Linux)

```bash
git clone https://github.com/AndreGimenesSant/think-and-do.git
cd think-and-do
./scripts/omarchy/install.sh --clean-build
```

What the installer does:

1. Checks required system packages (`python`, `rust`, `clang`, `pkgconf`, `gcc`, `libpipewire`, `pipewire`, `pipewire-audio`, `grim`) and installs only what is missing.
2. Creates `.venv` and installs `think-and-do` editable.
3. Builds `crates/think-and-do-linux` with `--release -j2` (memory-safe for 8 GiB laptops) and cleans `target/` when `--clean-build` is passed.
4. Installs `~/.local/bin/think-and-do`, `think-and-do-linux`, `think-and-do-voice`, desktop entry `io.thinkanddo.app.desktop`, and the Omarchy shell widget in `~/.config/omarchy/plugins/andregimenessant.think-and-do/`.
5. Runs the interactive provider/model & language wizard (never silently selects a paid model; automatically sets `stt_backend = "none"` if Superwhisper isn't installed).
6. Appends missing Hyprland keybindings to `~/.config/hypr/bindings.lua` with a private backup, `luac -p` syntax check, `hyprctl reload`, and automatic rollback if `hyprctl configerrors` reports any error.
7. Installs and starts `think-and-do-brain.service` (`UMask=0077`, `NoNewPrivileges=true`, user tool `PATH` configured for `mise`/npm/bun/cargo, Unix socket only) and runs `think-and-do doctor --ping`.

### Common Commands

```bash
# Re-run only the AI provider & language setup wizard
./scripts/omarchy/install.sh --configure-only

# Non-interactive install (keeps existing config or auto-detects CLI; else leaves provider="")
./scripts/omarchy/install.sh --non-interactive --clean-build

# Verify Wayland, grim capture, audio helpers, runtime perms, and live model inference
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

- Top-level: `provider`, `language` (`"en-US"` | `"pt-BR"`), `coord_space`, `frames_per_turn`, `max_frame_width` (default `1152`), `jpeg_quality` (default `65`), `app_response_timeout_s`.
- `[loop]`: `max_turns_drive`, `max_turns_readonly`, `max_seconds_drive`, `max_seconds_readonly`, `max_new_tabs`, `verify_typing`, `max_type_retries`, `max_identical_turns`, `max_tokens`.
- `[safety]`: `drive_allowed`, `confirmations`, `confirm_close_quit`, `takeover_threshold_px`.
- `[voice]`: `stt_backend` (`"superwhisper"` | `"none"`), `max_seconds` (`5..=20`), `pause_ms`, `handsfree_wake_word`, `wake_words`, `handsfree_followup_s` (default `45`).
- `[providers]`, `[providers.base_urls]`, `[providers.ollama]`.

CLI commands: `think-and-do serve`, `doctor [--ping] [--json]`, `setup`, `run --mode <drive|guide|answer> --text <prompt>`, `status`, `stop`, `version`.

## Safety & Privacy

- **Zero TCP exposure:** All local IPC runs over `0600` Unix sockets verified with `SO_PEERCRED`.
- **Zero disk screenshots from capture:** `grim` streams strictly through stdout into memory; CLI provider invocations use `$XDG_RUNTIME_DIR/think-and-do/ephemeral-frames/` (`0700`/`0600`) and delete frames immediately after each turn.
- **Credential protection:** Secret redaction runs before truncation; `env` and `config.toml` enforce `0600`.
- **Plain-text overlay:** QML overlay text uses `textFormat: Text.PlainText` everywhere to prevent rich-text or link injection.
- **Prompt & action defenses:** Hard-deny command rules, configurable close/quit confirmations (`confirm_close_quit`), self-launch guard, and host-enforced read-only modes.

See [SECURITY.md](SECURITY.md) for details and private vulnerability reporting.

## Português (PT-BR) — Início Rápido

Copiloto de desktop e instrutor visual nativo para **Omarchy Linux** (Hyprland + Wayland), com captura nativa **zero-picker via `grim`** (inicia direto sem seletor de monitor e acompanha o monitor focado, com fallback automático para `xdg-desktop-portal` + PipeWire), sockets Unix locais (`tad.ipc/1`, sem portas TCP) e **sem modelo de IA padrão embutido**.

- **Instalar (seguro para laptops de 8 GB RAM):**
  ```bash
  ./scripts/omarchy/install.sh --clean-build
  ```
- **Funciona em modo texto sem Superwhisper:** se o Superwhisper não estiver instalado, o instalador configura `stt_backend = "none"` automaticamente; você usa tudo pelo popup silencioso de texto na barra ou CLI. Voz e mãos-livres são opcionais.
- **Trocar provedor/modelo (ex.: `claude-cli:opus`, `claude-cli:sonnet`, `claude-cli:`, `agy:`, `codex:`, APIs diretas ou Ollama/LM Studio) ou idioma (`en-US` / `pt-BR`):**
  ```bash
  ./scripts/omarchy/install.sh --configure-only
  ```
- **Diagnosticar ambiente e testar inferência:**
  ```bash
  think-and-do doctor --ping
  ```
- **Modos:** **Drive** (executa com verificação), **Guide** (desenha setas e passos sem clicar) e **Answer** (responde em cartão flutuante sem agir).
- **Orb inteligente 2D:** flutua com máscara click-through e desliza automaticamente para o **quadrante oposto** da ação ou anotação (sem cobrir o que está sendo clicado), voltando ao topo-centro abaixo do notch quando ocioso.
- **Atalhos:** `Super + Shift + Esc` (parada de emergência), `Super + Shift + V` (falar por voz, opcional com Superwhisper), ou mova o mouse `> 48 px` em modo Drive para reassumir o controle.
- **Mãos-livres:** diga **`Hey Do`** (ou `"Ei, dou"`), continue falando direto por até **45 s** após cada resposta, conte com escudo anti-vazamento de áudio dos alto-falantes (`pactl` + MPRIS) e controle `"pausa"` / `"continua"` com 0 tokens, use `"e depois..."` para enfileirar ações, corrija no meio da tarefa sem parar a fila, ou diga `"para"` / `"cancela"` para interromper com 0 tokens.
- **Desinstalar (mantém `~/.config/think-and-do/` e `bindings.lua`):**
  ```bash
  ./scripts/omarchy/uninstall.sh
  ```

## License

[MIT](LICENSE) — Copyright (c) 2026 AndreGimenesSant.
