# 11 — Acceptance Criteria, Manual E2E Checklist & Test Plan

## 1. Feature Acceptance Criteria

| Feature ID(s) | Pass Condition |
| :--- | :--- |
| F-01 (`drive`) | Executes mouse click, double-click, drag, scroll, ASCII + accented Unicode typing, and key chords accurately on a HiDPI `@2x` Wayland display. |
| F-02 (`guide`) | Zero OS input events emitted; renders curved arrows, boxes, circles, step badges, labels, and floating answer card; completes in 1 turn unless `zoom` is requested. |
| F-03 (`answer`) | Zero OS input events and zero geometric drawings; displays plain-text answer card cleanly and completes in 1 turn. |
| F-04 (mode switch) | Switching `drive ↔ guide ↔ answer` takes effect immediately without restarting PipeWire or re-opening the ScreenCast picker. |
| F-05–F-08 (closed loop & guards) | Engine requests a fresh frame after mutating actions, splits `type` + `return` for text verification in search/address bars, repairs simulated typos via select-all + backspace + retype, stops after 2 identical unchanged turns (blocking the 3rd as `stuck`), blocks a 2nd new tab/window unless requested (`tab_limit_reached`), refuses `done` right after a no-op action, and terminates immediately on verified `done`. |
| F-09 (clarify) | A turn emitting only `say` with a question terminates cleanly with `phase="asked"` and extends hands-free follow-up by `+10 s`. |
| F-10 (steering) | Sending `replace_active=true` mid-job replaces the active job atomically, ignores late events from the old job ID, preserves queued items, and does not trigger a false error state. |
| F-11 (chaining) | Additive phrases queue in FIFO order (max 6), execute sequentially after clean completion with prior context, pause on `?` questions, and clear on stop/error/mouse takeover. |
| F-12–F-16 (host & IPC) | No TCP listening port exists (`ss -tlnp` shows none owned by Think and Do). `brain.sock` and `control.sock` live in `$XDG_RUNTIME_DIR/think-and-do/` (`0700`) with mode `0600` and reject mismatched UIDs. `@2x` coordinates map accurately. |
| F-17–F-18 (stop & takeover) | `Super+Shift+Escape` stops active job and releases all held keys/buttons within `< 200 ms`. Moving the mouse `≥ 48` logical px in Drive mode (without pending approval) stops the job and releases held input. |
| F-19–F-22 (safety & privacy) | Hard-deny rules block destructive shell commands, fetch-to-shell pipelines, and self-launches with disabled checks (even via split typing). API keys never appear in logs, errors, `desktop.json`, or CLI subprocess envs. CLI tool-jail kills subprocesses attempting disallowed tools or out-of-dir reads. Zero screenshots persist after turn completion. |
| F-23–F-28 (voice) | Single-shot auto-dispatches on silence pause without a second click. Hands-free standby uses 0% GPU/tokens in silence, triggers on `"Hey Do"` and fuzzy variants, **never** triggers on bare `"do"`, `"Do que…"`, or `"Do you…"`. Hard 20 s cap enforced. Text mode works when Superwhisper is absent. |
| F-29–F-31 (providers) | Repo has empty/unset default model; engine surfaces `provider_unconfigured` cleanly. `agy:`, `claude-cli:`, API adapters, and local OpenAI-compatible adapters stream tokens and classify `provider_quota_exceeded` distinctly from transient rate limits. |
| F-32–F-36 (UI, install, doctor) | Plugin sits below MacBook notch (`margins.top: 44`), dodges top-edge actions, keeps permanent **Listening**/*Ouvindo* badge visible during active tasks, follows Omarchy theme & EN/PT language. Installer installs only missing deps, lists `agy models`, validates `bindings.lua` via `luac -p` + `hyprctl reload` + `hyprctl configerrors` (rolling back on error). `doctor --ping` reports live status accurately. |

## 2. Manual End-to-End Verification Checklist (Omarchy Hardware)

Run on the target Hyprland/Wayland laptop after F6 integration completes:

- [ ] **M-01 · Clean Install & Hyprland Safety:** Run `install.sh --clean-build`, verify only missing packages are prompted, choose a provider interactively (confirm `agy models` displays when selecting `agy:`), confirm `hyprctl configerrors` is empty, verify `target/` is removed, and verify `ss -tlnp` shows **no** TCP port for Think and Do.
- [ ] **M-02 · Doctor Check:** Run `think-and-do doctor --ping`; confirm Wayland, ScreenCast, PipeWire, GlobalShortcuts, Hyprland stop bind, runtime dir `0700`, and selected provider all pass.
- [ ] **M-03 · YouTube Search & Official Video (No Extra Tabs):** From a single browser window, ask Think and Do (Drive mode) to search YouTube for `"skydive openai"` and open the official video.
  - Expected: typed text reads `"skydive openai"` cleanly (no `"pen kydive"` typo submitted), at most **1** new tab opened (or current tab reused), official video opened, agent declares `done` immediately and stops without opening extra tabs or scrolling endlessly.
- [ ] **M-04 · Open Gmail in New Tab:** Ask *"open Gmail in a new tab"*.
  - Expected: opens exactly **1** new tab, navigates to Gmail, declares `done` cleanly once loaded, stops immediately.
- [ ] **M-05 · "And Then" FIFO Chaining:** While Drive mode is busy searching YouTube, say or type *"and then open Gmail in a new tab"* (or *"e depois abra o Gmail"*).
  - Expected: first task is **not** interrupted, popup/pill shows `Up next (+1)`, and once task #1 completes cleanly, Gmail opens as task #2 with prior context preserved.
- [ ] **M-06 · Mid-Action Correction (Steering):** Start a search task and mid-execution say/type *"no, click the second result instead"* (or *"não, clica no segundo resultado"*).
  - Expected: active job switches atomically without error banner or stuck orb, follows the corrected instruction, and preserves any still-queued follow-up items.
- [ ] **M-07 · "Hey Do" Standby & Negative Speech Guard:** Enable Hands-Free in the popup. Verify permanent **Listening**/*Ouvindo* badge stays visible (including during an active task). Speak casual sentences starting with *"Do"* (*"Do you want coffee?"*, *"Do que você está falando?"*).
  - Expected: **no** activation occurs. Then say *"Hey Do, switch to guide mode"* (or *"Ei Do, modo guia"*). Expected: wakes immediately and switches to Guide mode.
- [ ] **M-08 · Guide Mode Visual Instruction:** In Guide mode inside an app (e.g., an audio editor or browser settings), ask how to locate a control.
  - Expected: cursor does **not** move, zero clicks/keys injected, clear arrow/box/step badge and floating answer card appear below the notch (dodging top-edge targets cleanly).
- [ ] **M-09 · Answer Mode:** Switch to Answer mode and ask a question about visible text.
  - Expected: floating answer card renders concise plain text; **no** drawings or OS input occur.
- [ ] **M-10 · Emergency Stop Shortcut (`Super+Shift+Escape`):** Start a multi-step Drive task and press `Super+Shift+Escape`.
  - Expected: stops immediately, releases all held keys/buttons, resets orb to idle, clears any queued continuations.
- [ ] **M-11 · Physical Mouse-Move Interrupt:** Start a Drive task and physically move the trackpad/mouse well over 48 px.
  - Expected: stops immediately with takeover notice, releases held input, does **not** trigger falsely during agent clicks or when clicking **Allow** on an approval prompt.
- [ ] **M-12 · Quota-Exhausted Message:** Trigger a quota-exhausted error (e.g., test key/model at zero quota or mocked response via temporary config).
  - Expected: UI surfaces a clear **quota exhausted** message suggesting switching provider/model—no infinite retry loop, no raw API key leaked, orb resets cleanly to idle.
- [ ] **M-13 · Uninstall Hygiene:** On a test profile (or dry review), verify `uninstall.sh` removes service, desktop entry, binaries, and plugin while leaving `~/.config/think-and-do/` and `~/.config/hypr/bindings.lua` intact.

## 3. Automated Test Plan (CI-Safe, No Real Screen or GPU)

All automated tests run headless without Wayland, PipeWire, Hyprland, Superwhisper, network calls, or LLMs.

### 3.1 Rust Unit & Integration Tests (`crates/think-and-do-linux`)
- **Protocol codec:** Roundtrip encode/decode of `tad.ipc/1` envelope, version mismatch rejection, oversized line rejection, unknown optional fields ignored.
- **Pixel conversion & JPEG:** `BGRx`/`RGBx` row stride padding, short-buffer rejection, integer downscaling to `max_frame_width`, valid JPEG magic bytes.
- **Coordinate mapping:** Single-monitor HiDPI (`1280×832` logical vs `2560×1664` PipeWire buffer) maps accurately; multi-monitor offset placement; out-of-bounds clamping.
- **XKB keymap & modifiers:** Standard ASCII/Shift pairs emit real evdev codes with zero dynamic reloads; non-ASCII Unicode allocates only from safe pool (never forbidden hardware keys or gaps `195..=199`); held modifier mask tracks left/right independently; held dynamic keysyms survive eviction.
- **Hyprland IPC parsers:** `cursorpos` parsing, Euclidean takeover threshold boundary (`47 px` vs `48 px`), `hyprctl binds` global stop bind detection (accepts valid bind, rejects unrelated bind), `j/activewindow` parsing.
- **Portal rules:** Request path escaping, response codes (`0`, `1`, `2`), stream-bounds fallback when portal size is missing/`0×0`, first-frame timeout handling, empty trigger rejection.
- **Daemon integration (`--fake`):** Connect to an ephemeral test Unix socket speaking `tad.ipc/1`, exercise `submit`, `replace_active`, `switch_mode` (refuse `drive` when `drive_permitted=false`), `approve`, `clear_overlay`, `halt`, `shutdown`, and verify `desktop.json` permissions (`0600`) and stale-job event ignoring. Verify read-only modes refuse `action_batch`.

### 3.2 Python Engine Unit & Integration Tests (`tests/`)
- **Config & env validation:** Type errors, range violations, `voice.max_seconds > 20` rejection, empty `provider` allowed on disk but flagged `provider_unconfigured`, cleartext non-loopback URL rejection, embedded credential URL rejection, working-directory config ignored.
- **Safety & redaction:** All hard-deny categories (with fresh original test strings), shell obfuscation normalization, split-typing buffer across multiple `type` chunks + `return`, self-launch detection, `acting.lock` contention, `confirm_close_quit` behavior, secret scrubbing before truncation, URL query-string stripping, support-ID preservation, overlay credential-solicitation rejection.
- **Agent loop & guards:** Fake provider scenarios verifying:
  - `norm1000` → frame-pixel conversion,
  - `type` + `return` split in search/address bar for typing verification,
  - typo repair (`ctrl+a` → `backspace` → retype) capped at 2 retries,
  - 2 identical unchanged turns warn then 3rd blocks as `stuck`,
  - alternating A→B→A→B cycle stops as `stuck`,
  - repeated scroll over genuinely **changing** frames resets streak and does **not** trip `stuck`,
  - `max_new_tabs = 1` blocks 2nd `ctrl+t` / `open URL` unless prompt explicitly asks for multiple tabs,
  - `done` refused after no-visible-change action, accepted immediately when goal visible,
  - `replace_active=true` swaps job cleanly and keeps prior context without nesting,
  - `guide` and `answer` refuse OS actions; `answer` omits geometric drawings.
- **Providers (mock HTTP / fake CLI executables):**
  - `agy` & `claude-cli`: streaming NDJSON parsing, usage extraction, **immediate kill on disallowed tool**, **immediate kill on out-of-dir read (incl. symlink traversal)**, trimmed env contains zero API keys, temp frame dir deleted in `finally:`.
  - `codex` (optional): mock stdio JSON-RPC verifying disabled MCP verification and dynamic-tool line extraction.
  - Gemini / OpenAI / Anthropic / OpenRouter / Ollama / LM Studio: mock SSE transports verifying auth headers, image ordering, `trust_env=False` for loopback, quota-exhausted (`402` and `429` quota text) vs rate-limited classification, Gemini thinking retry once on HTTP 400.
  - `doctor --ping`: mock failures covering missing key, signed-out CLI, quota exhausted, unreachable local server, and ok response.
- **Voice coordinator:** Reuse and expand owner-authored `tests/test_handsfree_bargein.py` for:
  - `Hey Do` aliases & fuzzy STT variants, negative tests (`"Do que…"`, `"Do you…"`, `"thinking about"`),
  - EnergyVAD single-shot pause + noise escape + idle timeout,
  - multilingual stop words vs longer task sentences,
  - confirm/deny and 3-mode switch voice commands,
  - `steer` vs `queue` vs `clear_queue` vs `stop` routing against new `control.sock` protocol.
- **QML sanity:** Static check / `qmllint` (if installed) ensuring `textFormat: Text.PlainText` on dynamic `Text` items and valid JSON in `manifest.json`.
