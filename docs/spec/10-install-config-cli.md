# 10 — Installation, Configuration Schema, and CLI

## 1. Installer Flow (`scripts/omarchy/install.sh`)

> Note: Refactored from the owner-authored installer (see `reuse.md`) to enforce **no default model**, memory-safe Rust builds (`-j2`), `tad.ipc/1` systemd startup, and `hyprctl configerrors` validation with rollback.

### 1.1 Supported Installer Flags
- `--clean-build`: Delete the Rust `target/` build directory after installing `~/.local/bin/think-and-do-linux` (saves ~2–3 GiB disk on laptop SSDs).
- `--configure-only` / `--reconfigure`: Skip dependency checks and builds; run only the interactive provider/language setup wizard, restart `think-and-do-brain.service`, and run `think-and-do doctor --ping`.
- `--non-interactive` / `-y`: Avoid prompts (auto-enabled when stdin is not a TTY). Keeps existing valid `config.toml`; if none exists and no provider CLI is detected, writes `provider = ""` and prints explicit setup instructions (**never** silently picks a paid API model).

### 1.2 Step-by-Step Sequence
1. **Detect & Install Only Missing Dependencies:**
   - Check (honoring `~/.local/bin` and `~/.cargo/bin` so existing `rustup` toolchains are detected):
     - `python3` → package `python`
     - `cargo` & `rustc` → package `rust`
     - `clang` → package `clang`
     - `pkg-config` → package `pkgconf`
     - `cc` → package `gcc`
     - `/usr/include/pipewire-0.3/pipewire/pipewire.h` → package `libpipewire`
     - `pw-record` → packages `pipewire`, `pipewire-audio`
   - If nothing is missing, **skip `pacman` completely**.
   - Otherwise, list missing packages and prompt before running `sudo pacman -S --needed <missing...>` (or run with `--noconfirm` in `--non-interactive`).
   - Do **not** install `superwhisper`, `agy`, `claude`, `codex`, or `ollama` automatically; note voice is optional.
2. **Python Engine Virtualenv:**
   - Create `.venv` using `uv venv` if `uv` is available, else `python3 -m venv`.
   - Install the package editable (`uv pip install -e .` or `.venv/bin/pip install -e .`).
3. **Compile Standalone Rust Host (Memory-Safe):**
   - Run `cargo build --manifest-path crates/think-and-do-linux/Cargo.toml --release -j2` (`-j2` protects 8 GiB RAM laptops from OOM during LLVM/bindgen compilation).
   - Install standalone binary (`0755`) to `~/.local/bin/think-and-do-linux`, voice coordinator (`0755`) to `~/.local/bin/think-and-do-voice`, and symlink `~/.local/bin/think-and-do` → `.venv/bin/think-and-do`.
   - Remove `target/` when `--clean-build` is passed (and recommend it in installer help).
4. **Desktop Entry for GlobalShortcuts Portal:**
   - Write `~/.local/share/applications/io.thinkanddo.app.desktop` (`NoDisplay=true`, `Exec=~/.local/bin/think-and-do-linux --daemon --mode drive --allow-drive`).
5. **Interactive Provider & Language Wizard (No Default Model):**
   - If `config.toml` already exists during a normal install, ask whether to keep it before overwriting.
   - Probe installed CLIs concurrently with short timeouts (showing status badges without printing raw auth output or emails):
     - `agy login --status`
     - `claude auth status` (parse `loggedIn`)
     - `codex login status`
     - `ollama` binary presence
   - Present numbered menu:
     1. Google Antigravity CLI (`agy:<model>`) — when `agy` is installed, run `agy models` (timeout 4 s) and display the live model list so the user can choose an exact ID (or leave blank for the CLI's own default). Offer to run `agy login` if not signed in.
     2. Claude Code CLI (`claude-cli:<model>`) — prompt for model (e.g., `sonnet`, `haiku`, `opus`, or blank). Offer `claude auth login` if signed out.
     3. Codex CLI (`codex:<model>`, optional) — prompt for model or blank. Offer `codex login` if signed out.
     4. Google Gemini API (`gemini:<model>`) — require model ID input + hidden prompt for `GEMINI_API_KEY`.
     5. OpenAI API (`openai:<model>`) — require model ID input + hidden prompt for `OPENAI_API_KEY`.
     6. Anthropic API (`anthropic:<model>`) — require model ID input + hidden prompt for `ANTHROPIC_API_KEY`.
     7. OpenRouter API (`openrouter:<model>`) — require model ID input + hidden prompt for `OPENROUTER_API_KEY`.
     8. Local OpenAI-compatible server — choose Ollama (`http://127.0.0.1:11434/v1`, listing `ollama list` when installed), LM Studio (`http://127.0.0.1:1234/v1`), or custom loopback/HTTPS URL, and enter a vision model name.
   - **No silent invalid fallback:** if the user enters an invalid menu choice, re-prompt (up to 3 tries) rather than silently picking a vendor/model.
   - Prompt for UI & voice language: `en-US` (English) or `pt-BR` (Português), defaulting to the current `$LANG`.
   - Write `~/.config/think-and-do/config.toml` (`chmod 600`) and any entered API key into `~/.config/think-and-do/env` (`chmod 600`, stripping CR/LF).
6. **Install Omarchy Shell Plugin:**
   - Copy `manifest.json` and `BarWidget.qml` to `~/.config/omarchy/plugins/<plugin-id>/` (`0644`).
   - Run `omarchy plugin enable <plugin-id> right` if `omarchy` CLI is available.
7. **Hyprland Keybindings & Safe Validation:**
   - Check `~/.config/hypr/bindings.lua` (back up to a timestamped temp copy inside `$XDG_RUNTIME_DIR/think-and-do/` before modifying).
   - Append only if missing (never clobber user bindings):
     - Emergency stop (GlobalShortcuts portal):
       ```lua
       hl.bind("SUPER + SHIFT + Escape", hl.dsp.global("io.thinkanddo.app:think-and-do-stop"), { description = "Stop Think and Do" })
       ```
     - Optional push-to-talk voice toggle:
       ```lua
       o.bind("SUPER + SHIFT + V", "Think and Do: Talk", "~/.local/bin/think-and-do-voice toggle")
       ```
       *(Expand `~` to the user's actual `$HOME` when writing the Lua file at install time.)*
   - **Mandatory validation sequence:**
     1. Run `luac -p ~/.config/hypr/bindings.lua` (when `luac` is installed).
     2. Run `hyprctl reload`.
     3. Run `hyprctl configerrors` and inspect output.
     4. If `luac -p` fails **or** `hyprctl configerrors` reports any error, **restore the backup immediately**, re-run `hyprctl reload`, print the exact error, and exit non-zero so the user's Hyprland config is never left broken.
   - Remove the temporary backup after validation succeeds.
8. **Start Engine Service & Verify:**
   - Install `~/.config/systemd/user/think-and-do-brain.service` (`UMask=0077`, `NoNewPrivileges=true`, `EnvironmentFile=-%h/.config/think-and-do/env`, `ExecStart=%h/.local/bin/think-and-do serve`).
   - Run `systemctl --user daemon-reload`, `enable`, and `restart think-and-do-brain.service`.
   - Restart Omarchy shell (`omarchy-restart-shell`) if present so the bar widget loads immediately.
   - Run `think-and-do doctor --ping` and display actionable next steps.

## 2. Trimmed Configuration Schema (`~/.config/think-and-do/config.toml`)

Mode `0600`, UTF-8 TOML. Unknown keys emit a warning (or fail strictly in tests) so typos are caught early. Only `~/.config/think-and-do/config.toml` (or an explicit `--config <path>`) is loaded—working-directory configs are **never** loaded automatically.

```toml
# ~/.config/think-and-do/config.toml (mode 0600)
# No default model is hardcoded; run `think-and-do setup` or `install.sh --configure-only`.
provider = ""
language = "en-US"                 # "en-US" or "pt-BR"
coord_space = "auto"               # "auto" | "norm1000" | "pixels"
frames_per_turn = 1                # 1 (fast) or 2 (previous + current comparison)
max_frame_width = 1280             # 640..=2560 px
jpeg_quality = 70                  # 40..=95
app_response_timeout_s = 1.8       # 0.5..=10.0

[loop]
max_turns_drive = 12               # 1..=40
max_turns_readonly = 6             # 1..=20 (guide and answer modes)
max_seconds_drive = 120            # 10..=600
max_seconds_readonly = 90          # 10..=300
max_new_tabs = 1                   # 0..=10 (default 1 unless prompt requests more)
verify_typing = true               # split type+return in search/address fields and check text
max_type_retries = 2               # 0..=5
max_identical_turns = 2            # 1..=5
max_tokens = 600                   # 128..=4096

[safety]
drive_allowed = true               # master switch permitting drive mode when stop shortcut exists
confirmations = false              # true = confirm send/delete/pay/multiline/risky keywords
confirm_close_quit = true          # true = always confirm Ctrl+W / Ctrl+Q / Alt+F4 even when confirmations=false
takeover_threshold_px = 48         # 16..=400 logical px mouse movement interrupt

[voice]
stt_backend = "superwhisper"       # "superwhisper" | "none"
max_seconds = 20                   # hard cap 5..=20 (never exceed 20 on fanless M3)
pause_ms = 1200                    # 600..=4000 end-of-speech pause
handsfree_wake_word = true
wake_words = ["hey do", "think and do", "think"]
handsfree_followup_s = 18          # 5..=60

[providers]
codex_bin = ""                     # optional trusted absolute path to codex CLI
reasoning_effort = ""              # optional pass-through for local OpenAI-compatible servers

[providers.base_urls]
# Optional overrides; non-loopback URLs MUST use https:// (no embedded credentials).
ollama = "http://127.0.0.1:11434/v1"
lmstudio = "http://127.0.0.1:1234/v1"
# openai-compatible = "https://..."

[providers.ollama]
think = false                      # bool or list of model IDs to keep thinking enabled
```

### 2.1 Validation Rules
- Strict type checking: reject quoted numbers/booleans (e.g., `"12"` for an integer).
- Range clamping or explicit `ConfigError` when numeric values fall outside the ranges above (`voice.max_seconds` **cannot** exceed `20` on low-RAM/Aurora builds).
- `provider`: empty string is valid on disk (engine reports `provider_unconfigured`); non-empty values must match `<vendor>:<model>` where `<vendor>` is a known adapter name.
- `providers.base_urls.*`: reject embedded `user:pass@`, reject non-`http(s)` schemes, reject cleartext `http://` to non-loopback hosts.
- `voice.wake_words`: non-empty strings only; if empty list with `handsfree_wake_word = true`, raise `ConfigError`.
- Environment overrides: `THINK_AND_DO_CONFIG`, `THINK_AND_DO_PROVIDER`, `THINK_AND_DO_LANGUAGE`, `THINK_AND_DO_MAX_FRAME_WIDTH`, `THINK_AND_DO_CONFIRMATIONS` (finite numbers / strict booleans only).

## 3. Environment Secrets File (`~/.config/think-and-do/env`)

- Created with `chmod 600` inside `~/.config/think-and-do/` (`chmod 700`).
- Simple `KEY=VALUE` lines (no `export` prefix, no CR/LF inside values) so systemd `EnvironmentFile=-%h/.config/think-and-do/env` parses it natively.
- Recognized secret variable names:
  - `GEMINI_API_KEY` (fallback `GOOGLE_API_KEY`)
  - `OPENAI_API_KEY`
  - `ANTHROPIC_API_KEY`
  - `OPENROUTER_API_KEY`
  - `OPENAI_COMPATIBLE_API_KEY`
- Updating a key replaces only that key's line atomically (write temp `0600` → rename). Never echo existing key values to stdout or stderr.

## 4. Python Engine CLI (`think-and-do`)

| Command | Purpose |
| :--- | :--- |
| `think-and-do serve [--config <path>] [--runtime-dir <path>]` | Start the Brain Engine daemon on `$XDG_RUNTIME_DIR/think-and-do/brain.sock`. |
| `think-and-do doctor [--ping] [--json]` | Inspect Wayland, portals, PipeWire, Hyprland binds, voice binaries, runtime dir perms, provider auth/local servers. With `--ping`, send a minimal text-only turn to verify live inference and detect quota/auth errors. |
| `think-and-do setup` | Alias invoking the interactive provider & language wizard (equivalent to `install.sh --configure-only`). |
| `think-and-do run --mode <drive\|guide\|answer> --text <prompt> [--wait]` | Convenience wrapper submitting a command to the running host via `control.sock`. |
| `think-and-do status` | Print merged engine/host/voice status summary. |
| `think-and-do stop` | Send `halt` to `control.sock`. |
| `think-and-do version` | Print version and protocol version (`tad.ipc/1`). |

## 5. Uninstaller (`scripts/omarchy/uninstall.sh`)

1. Stop the desktop host cleanly (`think-and-do-linux --quit` if present).
2. Stop any running voice/hands-free/queue workers (`think-and-do-voice handsfree-stop` and `queue-clear`).
3. `systemctl --user disable --now think-and-do-brain.service`.
4. Disable the Omarchy plugin (`omarchy plugin disable <plugin-id>`).
5. Remove installed files:
   - `~/.config/systemd/user/think-and-do-brain.service`
   - `~/.local/share/applications/io.thinkanddo.app.desktop`
   - `~/.local/bin/think-and-do`, `think-and-do-linux`, `think-and-do-voice`
   - `~/.config/omarchy/plugins/<plugin-id>/`
6. Reload systemd user daemon and restart Omarchy shell if present.
7. Preserve `~/.config/think-and-do/` (`config.toml`, `env`), `~/.config/hypr/bindings.lua`, and the git repository—printing a short reminder so the user decides whether to remove them manually (never auto-delete user data).
