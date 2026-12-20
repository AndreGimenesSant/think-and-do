# 12 — Room B Build Plan (Phases F2–F6)

Room B implements the entire **Think and Do** codebase strictly from `docs/spec/` (plus owner-authored files explicitly listed in `reuse.md`). Room B must **never** read the old non-owner implementation files.

## Hardware & Memory Discipline (8 GiB RAM Fanless Laptop)

- **Every Rust build:** pass `-j2` (never unconstrained parallel jobs) to prevent OOM during LLVM/bindgen steps:
  ```bash
  cargo build --manifest-path crates/think-and-do-linux/Cargo.toml -j2
  cargo test --manifest-path crates/think-and-do-linux/Cargo.toml -j2
  ```
- **Release build (F6 / install):**
  ```bash
  cargo build --manifest-path crates/think-and-do-linux/Cargo.toml --release -j2
  ```
- **At the end of every Rust-touching phase (F3, F6):** remove build artifacts after confirming tests pass and any needed binary is installed:
  ```bash
  rm -rf crates/think-and-do-linux/target
  ```
- **Never** run local Whisper/STT or large local LLM inference in automated tests. Use deterministic fake adapters and mock sockets only.
- Commit after each completed task inside the phase. Never push to a remote unless explicitly authorized by the owner.

---

## Phase F2 — Repository Skeleton, Protocol Codec, Config & Redaction (Python)

**Goal:** Establish the new Python package, `tad.ipc/1` Unix-socket framing, trimmed TOML config loader, secret redactor, and unit-test harness.

Ordered tasks:
1. Create `pyproject.toml` (Python `>=3.11`, minimal pinned dependencies: `httpx`, `pillow`, `pytest`, `ruff` in dev; no `mcp`, no `websockets`, no `msgpack`, no `mss`, no macOS/Windows deps).
2. Implement `src/think_and_do/runtime.py`: `$XDG_RUNTIME_DIR/think-and-do/` creation with ownership/symlink check and `0700` enforcement; atomic `0600` JSON writes; bounded log rotation (`1 MiB`).
3. Implement `src/think_and_do/config.py`: TOML schema from `10-install-config-cli.md`, strict type/range validation, `voice.max_seconds <= 20` cap, base URL checks (HTTPS or loopback, no embedded creds), no default model (`provider = ""`).
4. Implement `src/think_and_do/redact.py`: credential/proxy/token/URL scrubbing before truncation (preserving support IDs).
5. Implement `src/think_and_do/protocol.py`: `tad.ipc/1` envelope builder/validator, NDJSON line reader/writer with 2 MiB (`brain.sock`) and 64 KiB (`control.sock`) limits, `SO_PEERCRED` UID verification helper, error code enum.
6. Implement `src/think_and_do/safety/`: hard-deny rules with obfuscation normalization, rolling `typed_line` buffer, self-launch guard, confirmation policy (`confirm_close_quit` defaults to `confirmations` unless explicitly set in `[safety]`), `acting.lock`, overlay credential-solicitation check, and URL scheme validator.
7. Create `.github/workflows/ci.yml` (Linux CI running `ruff check src tests`, `pytest -q`, `bash -n scripts/omarchy/*.sh`, and `cargo test --manifest-path crates/think-and-do-linux/Cargo.toml -j2`) and `.github/dependabot.yml` (valid ecosystems only: `github-actions` on `/`, `pip` on `/`, and `cargo` on `/crates/think-and-do-linux` — no stale directories or legacy Make targets).

**Definition of Done:**
- All F2 unit tests pass (`pytest -q`).
- `ruff check src tests` clean.
- No TCP sockets, no default model string, zero dependencies from dropped features.
- Target size so far: ~1,500–2,000 LOC.

---

## Phase F3 — Linux Desktop Host Crate (`crates/think-and-do-linux`, Rust)

**Goal:** Build the single Wayland-only Rust host daemon speaking `tad.ipc/1` on `brain.sock` and serving `control.sock`.

Ordered tasks:
1. Create `crates/think-and-do-linux/Cargo.toml` with minimal pinned dependencies (`serde`, `serde_json`, `jpeg-encoder`, `zbus`, `pipewire` feature). No `x11rb`, no AT-SPI crates, no separate `core`/`protocol` workspace crates.
2. Implement `protocol.rs`: `tad.ipc/1` envelope/messages, `control.sock` request/reply structs, `SO_PEERCRED` peer check, version/size validation.
3. Implement `frame_codec.rs`: `BGRx`/`BGRA`/`RGBx`/`RGBA` stride-safe conversion to RGB, integer downscaling to `max_frame_width` (`1280`), pure-Rust in-memory JPEG encoding (`Q70`), `1.4 MiB` cap fallback.
4. Implement `keymap.rs` + `wl_input.rs`: Wayland wire codec, `zxdg_output_v1` logical output discovery, single-monitor `@2x` + multi-monitor absolute coordinate mapping, real evdev XKB v1 keymap with safe dynamic Unicode pool, `SCM_RIGHTS` unlinked keymap fd in runtime dir, modifier state restore on reload, guaranteed key/button release, `launch_target`.
5. Implement `portal_rules.rs` + `portals.rs` + `pipewire_stream.rs`: `ScreenCast` session (`multiple: false`, embedded cursor fallback), `OpenPipeWireRemote`, `RemoteDesktop` fallback input, background PipeWire capture thread (SHM-only, 5 s first-frame timeout), `GlobalShortcuts` registration & `Activated` monitor with thread-death stop guarantee.
6. Implement `hyprland.rs`: direct Unix socket queries (`cursorpos`, `j/activewindow`, `j/clients`, `binds`), `think-and-do-stop` verification, 48 px Euclidean mouse-move takeover check.
7. Implement `overlay.rs` + `host.rs` + `main.rs`: CLI flags (`04-linux-client.md`), `desktop.json` atomic `0600` projection (cap 24 drawings, stale replaced-job filter), 50 ms main loop, reconnect backoff preserving PipeWire stream, `--fake` headless backend.
8. Add Rust unit tests + fake-socket daemon integration test.

**Commands & Cleanup (never overwrite live `~/.local/bin` during build phases):**
```bash
cargo test --manifest-path crates/think-and-do-linux/Cargo.toml -j2
cargo build --manifest-path crates/think-and-do-linux/Cargo.toml --release -j2
install -m 755 crates/think-and-do-linux/target/release/think-and-do-linux .handoff/bin/think-and-do-linux
rm -rf crates/think-and-do-linux/target
```
*(If PipeWire headers are absent in a minimal CI container, verify pure modules + `--no-default-features` check, and full build on the Omarchy target.)*

**Definition of Done:**
- All Rust unit and `--fake` daemon tests pass.
- Standalone binary builds cleanly and installs to `~/.local/bin/think-and-do-linux` (remember to delete `target/` afterward).
- Read-only enforcement verified: `action_batch` rejected in `guide` and `answer` modes.
- Zero X11/AT-SPI/TCP code present.

---

## Phase F4 — Providers, Closed-Loop Agent Engine & CLI (`think_and_do`)

**Goal:** Deliver the self-verifying agent loop, all kept provider adapters, the `brain.sock` server, and `doctor --ping`.

Ordered tasks:
1. Implement `src/think_and_do/providers/base.py` and `http_client.py`: streaming adapter protocol, `IndexedDelta`, `ProviderFailure` with unified codes including **quota-exhausted detection**, pooled `httpx` client bypassing proxy on loopback, SSE line parser.
2. Refactor/adapt owner-authored `antigravity.py` and `claude_cli.py` (see `reuse.md`) to use `ephemeral-frames/`, unified error/quota classification, and fresh preamble goals (no old text).
3. Implement `gemini.py`, `openai_responses.py`, `anthropic.py`, `openrouter.py`, `openai_compatible.py` (covering `ollama:`, `lmstudio:`, `openai-compatible:`), optional `codex.py` (trust-checked JSON-RPC with disabled MCP verification), and `fake.py`.
4. Implement `src/think_and_do/grammar.py`: incremental line parser, `norm1000` ↔ frame-pixel conversion, scroll clamping, ink options, markdown link stripping, and offset-based stream deduplication (drops duplicates, buffers short gaps, aborts on divergent retry).
5. Implement `src/think_and_do/prompts.py`: freshly authored system prompt & per-turn context builders satisfying all goals in `05-agent-loop.md` §9 (drive/guide/answer, EN/PT language alignment, prompt-injection fencing, typing-check directive, tab budget status).
6. Implement `src/think_and_do/loop.py`: closed-loop agent engine with screen-change scoring (grayscale thumbnail MAD), `type` + `return` split & typo self-correction (max 2 retries), identical-action guard (max 2 unchanged), alternating-cycle guard, scroll-stall guard, `max_new_tabs = 1` guard (Hyprland `window_count` + chords + `open`), explicit `done` gate, atomic `replace_active` steering, `chained_from` continuation context, `asked` early exit, and `guide`/`answer` enforcement.
7. Implement `src/think_and_do/server.py`: `brain.sock` asyncio Unix socket server (`0600`), session lifecycle, `approval_prompt` wait (60 s expiry), `emergency_stop` immediate stream cancel, `provider_unconfigured` graceful fault, startup sweep of `ephemeral-frames/`.
8. Implement `src/think_and_do/doctor.py` and `src/think_and_do/cli.py`: `serve`, `doctor [--ping] [--json]`, `setup`, `run`, `status`, `stop`, `version`.

**Definition of Done:**
- Full Python unit + mock-integration test suite passes (`pytest -q`), covering every scenario in `11-acceptance.md` §3.2 (including typing typo repair, tab cap, loop detection, CLI tool-jail kill, quota-exhausted mapping, and `brain.sock` ↔ fake-host roundtrip).
- `ruff check src tests` clean.
- No default model configured anywhere in code or package data.

---

## Phase F5 — Voice Coordinator, Omarchy Plugin & Installer/Uninstaller

**Goal:** Adapt the owner-authored voice controller, Omarchy shell plugin, and install/uninstall scripts to the new `tad.ipc/1` protocol and runtime paths.

Ordered tasks:
1. Adapt `scripts/omarchy/think-and-do-voice` (see `reuse.md`):
   - Switch socket/state paths to `$XDG_RUNTIME_DIR/think-and-do/` (`control.sock`, `desktop.json`, `voice.json`, `handsfree.json`, `queue.json`, `logs/`).
   - Speak `control.sock` JSON ops (`submit`, `halt`, `switch_mode`, `approve`, `clear_overlay`, `status`, `shutdown`).
   - Support `answer` mode voice switch phrases (`"answer mode"`, `"modo resposta"`).
   - Load trimmed `config.toml` (`[voice]` table + `language`), honoring hard `20 s` cap.
   - Verify `Hey Do` aliases/fuzzy matching and negative bare-`"do"` tests.
2. Adapt `plugin/omarchy/manifest.json` and `plugin/omarchy/BarWidget.qml` (see `reuse.md`):
   - Add **Answer** mode button to the 3-mode selector.
   - Read updated field names (`pending_approval`, `error_code`, etc.) from `think-and-do-voice state`.
   - Pass `--approve` (matching `04-linux-client.md`) and `--set-mode answer`.
   - Keep `margins.top: Style.space(44)`, horizontal dodging, permanent **Listening**/*Ouvindo* badge, `textFormat: Text.PlainText`, Omarchy theme tokens, and EN/PT switching.
3. Adapt `scripts/omarchy/install.sh` and `scripts/omarchy/uninstall.sh`:
   - Build single crate with `cargo build --release -j2` and honor `--clean-build`.
   - Remove all default-model fallbacks; list `agy models` dynamically when `agy` is chosen; re-prompt on invalid selection.
   - Update systemd unit to `think-and-do serve` (`UMask=0077`, `NoNewPrivileges=true`, no `--host`/`--port`).
   - Add backup + `luac -p` + `hyprctl reload` + `hyprctl configerrors` rollback check when editing `~/.config/hypr/bindings.lua`.
   - Update `uninstall.sh` to stop voice/hands-free/queue workers cleanly as well.
4. Update/adapt `tests/test_handsfree_bargein.py` for the new `control.sock` and `[voice]` TOML schema. Add QML static check (`qmllint` if installed, plus script checking `textFormat: Text.PlainText` and valid `manifest.json`).

**Definition of Done:**
- All Python tests including voice/barge-in/queue tests pass.
- `bash -n scripts/omarchy/install.sh scripts/omarchy/uninstall.sh` passes.
- `manifest.json` valid; QML passes lint/static checks.

---

## Phase F6 — Public Docs, MIT License, Isolated Installer Check & Final Polish

**Goal:** Deliver complete public documentation, clean MIT licensing, isolated dry-run/temp-HOME installer verification (without touching the owner's live `~/.config` or `~/.local/bin`, which happens at final cutover), and leave the repository audit-ready.

Ordered tasks:
1. Write `LICENSE` (MIT License, sole copyright line `Copyright (c) 2026 AndreGimenesSant`).
2. Write `README.md` (clear architecture, quick-start one-liner, interactive provider setup, `Hey Do` hands-free guide, Drive/Guide/Answer modes, safety & privacy model, concise Portuguese quick-start section), `SECURITY.md`, and `CONTRIBUTING.md`.
3. Verify `scripts/omarchy/install.sh` and `scripts/omarchy/uninstall.sh` with `bash -n` and an isolated temporary-`HOME` test under `/tmp` (`--non-interactive` config generation, systemd unit rendering, desktop entry generation) — **never** modify the real `~/.config`, `~/.local/bin`, or user systemd during F6.
4. Run full automated verification: `.venv/bin/ruff check src tests`, `.venv/bin/pytest -q`, `cargo test --manifest-path crates/think-and-do-linux/Cargo.toml -j2`, and delete `crates/think-and-do-linux/target` immediately afterward.
5. Verify line-count budget (~10k–14k LOC excluding tests/lockfiles) and confirm zero secrets, home paths, logs, or temporary frames exist in git status or tracked files.

**Definition of Done:**
- Every automated suite passes (`pytest`, `cargo test -j2`, `ruff check`, `bash -n`).
- `LICENSE`, `README.md`, `SECURITY.md`, `CONTRIBUTING.md`, `.github/workflows/ci.yml`, and `.github/dependabot.yml` are complete and clean.
- `crates/think-and-do-linux/target` deleted; memory and disk clean.
