# Owner-Authored Files — Reuse & Protocol Adaptation Guide

The files listed below were authored directly by the project owner and are **exempt from clean-room exclusion**: Room B may copy and refactor them into the new repository layout. Every other file from any prior repository is off-limits to Room B.

**Seed location inside this workspace:** Audited copies of ONLY these 10 owner-authored files are staged in `.handoff/owner-seed/` (matching the relative paths below). Read them exclusively from `.handoff/owner-seed/<path>` — never attempt to access any directory outside this workspace.

Even where reused, these files currently reference the **old** socket path, **old** TCP brain endpoint, **old** config schema, and **old** CLI flags. Adapt every item noted below to match `tad.ipc/1` (`03-protocol.md`), the runtime layout (`02-architecture.md`), and the trimmed config schema (`10-install-config-cli.md`).

---

## 1. `scripts/omarchy/think-and-do-voice` → `scripts/omarchy/think-and-do-voice`

**What to reuse as-is:**
- Pure-Python `EnergyVAD` (noise-floor EMA, pre-roll ring, dynamic idle/busy hangover, steady-noise escape, 0% GPU in silence).
- `clean_transcript`, `normalize_utterance`, `is_stop_command`, `match_confirm_reply`, `match_mode_switch`, `is_clear_queue_command`.
- Multi-word `Hey Do` wake matching (`_WAKE_PHONETIC_ALIASES`, `_HEY_DO_PREFIXES`, `_HEY_DO_SUFFIXES`, joined pattern, whole-word prefix check, and bare-`"do"` negative safety).
- `classify_midtask_intent`, `build_steered_prompt` (non-nesting suffix logic), `build_chained_prompt`, `should_abort_queue`.
- Single-shot `voice-run` loop (`SIGUSR1` early finish, `10 s` idle timeout, `20 s` hard cap, `_extract_voice_once_pcm`), hands-free `handsfree-run` loop (mic arbitration, pipe drain, `400 ms` GPU cooldown, follow-up timer + `+10 s` on `?`), FIFO `queue-run` watcher (`flock`, `steering_until` preservation, `400 ms` settle).
- `_clamp_wav_duration`, `_write_pcm_wav` (`0600`), `transcribe_wav` (`superwhisper transcribe` + polling `superwhisper status`).

**What to adapt to the new design:**
1. **Runtime directory & paths:** Move all sockets, state JSON, PID, lock, WAV, and log files into `$XDG_RUNTIME_DIR/think-and-do/` (create with `0700`, reject symlink/wrong UID; do **not** fall back silently to `/tmp` outside explicit test override).
   - `think-and-do-client.sock` → `control.sock`
   - `think-and-do-state.json` → `desktop.json`
   - `think-and-do-voice.json` → `voice.json`, `think-and-do-handsfree.json` → `handsfree.json`, `think-and-do-queue.json` → `queue.json`
   - `think-and-do-daemon.lock` → `host.lock`, logs under `logs/` (`voice.log`, `handsfree.log`, `queue.log`, `host.log`) with 1 MiB rotation.
2. **Control socket protocol (`control.sock`):** Replace `{"cmd":"status"}` probe with `{"v":1,"op":"status"}`; optionally send `submit`/`halt`/`approve`/`switch_mode` directly over `control.sock` or invoke the updated `think-and-do-linux` flags (`--send --replace`, `--send --chained`, `--approve <id> <yes|no>`, `--set-mode <drive|guide|answer>`, `--stop`, `--quit`).
3. **Config schema:** Read `[voice]` (`pause_ms`, `handsfree_wake_word`, `wake_words`, `handsfree_followup_s`, `max_seconds` clamped `<= 20`) and top-level `language` (replacing `stt_language`).
4. **Add `answer` mode voice phrases:** Extend `match_mode_switch` to recognize `"answer mode"` / `"switch to answer"` / `"modo resposta"` → `"answer"`.
5. **State snapshot alignment:** Update `combined_state()` to read `pending_approval` (instead of `pending_confirm`), `error_code`, and `steps_total` from `desktop.json`, and expose them cleanly to `BarWidget.qml`.
6. **Steering flag:** Replace legacy fallback-on-`busy` logic with explicit `--replace` (`replace_active: true`) on `control.sock` so mid-action steering is always atomic.
7. **Notice/label check in `should_abort_queue`:** Match canonical state/error fields (`error_code` / `phase` / localized takeover notice) rather than relying solely on display label strings.

---

## 2. `scripts/omarchy/install.sh` → `scripts/omarchy/install.sh`

**What to reuse as-is:**
- `--clean-build`, `--configure-only`, `--non-interactive` CLI options and TTY auto-detection.
- Missing-only system dependency detection (`python`, `rust`/`cargo` honoring `~/.cargo/bin`, `clang`, `pkgconf`, `gcc`, `libpipewire`, `pipewire`, `pipewire-audio`) skipping `pacman` when all are present.
- `save_env_var` (`0600` atomic write stripping CR/LF) and `has_saved_env_var`.
- Interactive CLI status badges (`agy login --status`, `claude auth status`, `codex login status`, `ollama`) and dynamic `agy models` listing + `ollama list`.
- `.venv` setup via `uv` (or `python3 -m venv` fallback).
- Desktop entry creation (`io.thinkanddo.app.desktop`) for `GlobalShortcuts`.

**What to adapt to the new design:**
1. **Single Rust crate & `-j2`:** Build `crates/think-and-do-linux/Cargo.toml --release -j2` (instead of `clients/Cargo.toml -p think-and-do-linux --features pipewire`); adjust `--clean-build` to delete `crates/think-and-do-linux/target`.
2. **Remove ALL default/hardcoded models:** Delete fallback strings like `gemini:gemini-2.5-flash` in non-interactive mode and invalid-menu handling. In non-interactive mode with no CLI detected, write `provider = ""` and print setup instructions; on invalid interactive choice, re-prompt. Require explicit model entry for API providers (`gemini:`, `openai:`, `anthropic:`, `openrouter:`).
3. **Config writer:** Emit the trimmed TOML schema from `10-install-config-cli.md` (`language`, `[loop]`, `[safety]`, `[voice]`, `[providers]`).
4. **Systemd unit (no TCP port):** Remove `--host 127.0.0.1 --port 8765` from `ExecStart` and description; run `think-and-do serve` with `UMask=0077` and `NoNewPrivileges=true`.
5. **Plugin source path:** Copy from `plugin/omarchy/` (instead of `clients/linux/omarchy-plugin/`).
6. **Hyprland `bindings.lua` validation + rollback:** Back up `bindings.lua` before appending; validate with `luac -p` (if present), run `hyprctl reload`, then check `hyprctl configerrors`. Roll back and exit non-zero if any error occurs. Also ensure the stop bind uses `SUPER + SHIFT + Escape` and the push-to-talk bind expands `$HOME` cleanly.
7. **Health check:** Pass no stale TCP env; simply run `think-and-do doctor --ping` (which reads `~/.config/think-and-do/env` or inherit the env securely without `export`ing malformed lines containing spaces/quotes).

---

## 3. `scripts/omarchy/uninstall.sh` → `scripts/omarchy/uninstall.sh`

**What to reuse as-is:**
- Non-destructive uninstall pattern (stops service/daemon, removes installed unit, desktop entry, binaries, and plugin; preserves user config, `bindings.lua`, and git repo).

**What to adapt to the new design:**
- Stop `think-and-do-voice handsfree-stop` and `queue-clear` before quitting the host daemon.
- Read plugin ID consistently from `plugin/omarchy/manifest.json` (or constant configured at build/install time) rather than hardcoding personal identifiers in docs.
- Optionally print cleanup hint for `$XDG_RUNTIME_DIR/think-and-do/`.

---

## 4. `clients/linux/omarchy-plugin/manifest.json` → `plugin/omarchy/manifest.json`

**What to reuse:** Entire JSON structure (`schemaVersion`, `kinds: ["bar-widget"]`, `entryPoints`, `barWidget` metadata).
**What to adapt:** Keep the public GitHub-handle plugin `id` (`"andregimenessant.think-and-do"`) and `author` (`"AndreGimenesSant"`); update `description` to mention Drive, Guide, and Answer modes.

---

## 5. `clients/linux/omarchy-plugin/BarWidget.qml` → `plugin/omarchy/BarWidget.qml`

**What to reuse as-is:**
- Mini bar orb + pulsing hands-free microphone dot + left/right/middle mouse bindings.
- Control popup layout, `HyprlandFocusGrab`, Escape-to-close, `50 ms` input auto-focus, `180 ms` send-delay timer routing through `think-and-do-voice send`.
- Companion pill anchored below MacBook notch (`margins.top: Style.space(44)`), horizontal smart dodging (`y < 0.34`, `x < 0.55`, `280 ms` `OutCubic`), inline notice bubble (`8.5 s` / `20 s` for questions), permanent **Listening**/*Ouvindo* badge staying visible during active tasks.
- Floating answer card (right-aligned, plain text only) and 100% click-through `Canvas` (`mask: Region {}`) with curved arrows, boxes, circles, ellipses, numbered steps, labels, live second cursor, and `460 ms` click ripple.
- Dynamic polling cadence (`220 ms` / `750 ms` / `1000 ms` + `140 ms` quick-poll) and `textFormat: Text.PlainText` everywhere.

**What to adapt to the new design:**
1. **3-mode selector:** Expand the 2-button Drive/Guide row to 3 buttons adding `Answer` / `Resposta` (`setAgentMode("answer")`), with distinct visual accent color and tooltip/status labels.
2. **CLI flags:** Replace `--confirm` with `--approve` (matching `04-linux-client.md`).
3. **JSON fields:** Read `pending_approval` (with `approval_id`, `summary`, `risk_category`) instead of `pending_confirm` (`confirm_id`), plus `error_code` for tailored quota-exhausted / auth-expired banners.
4. **Theme consistency:** Route answer card and notice bubble surface/text/border colors through `Commons.Color.popups.*` tokens (or high-contrast theme-aware helpers) instead of hardcoded dark hex backgrounds, while preserving clear accent contrast.

---

## 6. `src/think_and_do/providers/antigravity.py` → `src/think_and_do/providers/antigravity.py`

**What to reuse as-is:**
- `_find_agy`, `_trimmed_env`, `parse_stream_event`, `extract_tool_violation` (allow only `read_file`/`view_file` inside resolved `frame_dir`), subprocess lifecycle with `asyncio.timeout(90.0)` and `finally:` kill/cleanup, token usage extraction, markdown fence stripping.

**What to adapt to the new design:**
1. **Remove old module imports:** Replace `from ..commands import NORM1000, model_space` and `.base` imports with the new package's `grammar` and `providers.base` modules.
2. **Ephemeral frame directory:** Place temp `workdir` and `framedir` under `$XDG_RUNTIME_DIR/think-and-do/ephemeral-frames/` (`0700` dirs, `0600` files) using the shared runtime helper.
3. **Error classification:** Map CLI errors and non-zero exits through the unified `ProviderFailure` classifier (`provider_quota_exceeded`, `provider_auth_failed`, `provider_rate_limited`, `provider_timeout`, `provider_tool_violation`, `provider_bad_output`).
4. **Fresh preamble:** Rewrite `_PLANNER_PREAMBLE` cleanly from `05-agent-loop.md` §9 goals (covering `drive`, `guide`, and `answer` modes, typing verification, tab cap, and prompt-injection defense; do not keep old prompt wording referencing third-party brand names).
5. **Executable trust check:** Validate resolved `agy` binary ownership/permissions (not world-writable) before spawning.
6. **Symlink-safe read check:** Ensure `Path(target).resolve()` runs cleanly and rejects missing/unresolvable paths or symlinks escaping `frame_dir`.

---

## 7. `src/think_and_do/providers/claude_cli.py` → `src/think_and_do/providers/claude_cli.py`

**What to reuse as-is:**
- `_find_claude`, `_trimmed_env`, `parse_stream_event`, `extract_tool_violation` (`Read` inside `frame_dir` only), `extract_assistant_text`, `--allowedTools Read` + `--disallowedTools ...` + `--no-session-persistence` CLI flags, `asyncio.timeout(90.0)` and `finally:` cleanup.

**What to adapt to the new design:**
1. **No hardcoded default model assumption in config:** Keep `DEFAULT_MODEL = ""` (pass `--model` only when user configured a model, deferring to CLI default otherwise) so the repo ships no default model string.
2. **Imports & paths:** Point to new `grammar`, `providers.base`, and `$XDG_RUNTIME_DIR/think-and-do/ephemeral-frames/`.
3. **Unified errors:** Classify `is_error` / non-zero stderr through unified `ProviderFailure` codes (especially `provider_quota_exceeded` and `provider_auth_failed`).
4. **Fresh preamble:** Align preamble goals with `05-agent-loop.md` §9 (3 modes, typing verification, tab limit).
5. **Executable trust check:** Validate binary ownership/permissions before spawning.

---

## 8. Owner-Authored Test Files

| Old Path | New Path | Adaptation Needed |
| :--- | :--- | :--- |
| `tests/test_handsfree_bargein.py` | `tests/test_handsfree_bargein.py` | Drop import of old `think_and_do.audio.utterance.is_stop`; test `think-and-do-voice`'s own `is_stop_command`; switch config fixture to `[voice]` TOML schema; switch mock CLI calls from `--confirm` to `--approve` and `--send --replace` / `control.sock`; add negative bare-`"do"` cases (`"Do you want coffee?"`, `"Do que..."`) and `answer` mode switch cases. |
| `tests/test_antigravity_provider.py` | `tests/test_antigravity_provider.py` | Update imports to new `providers.antigravity`, `grammar`, and `doctor` key-vendor helper; add tests for `provider_quota_exceeded`, symlink escape outside `frame_dir`, trimmed env excluding `GEMINI_API_KEY`/`OPENAI_API_KEY`, and `ephemeral-frames/` deletion after error. |
| `tests/test_claude_cli_provider.py` | `tests/test_claude_cli_provider.py` | Update imports to new package; verify empty model omits `--model`; add quota-exhausted error test, symlink traversal test, trimmed env test, and `ephemeral-frames/` cleanup test. |
