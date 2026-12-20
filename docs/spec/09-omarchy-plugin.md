# 09 — Omarchy Shell Plugin Specification

The Omarchy plugin is a Quickshell QML `bar-widget` providing instant visual feedback, mouse/keyboard control, the notch-safe companion pill, the permanent Listening badge, the floating answer card, and the click-through annotation overlay.

> Note: Refactored from the owner-authored plugin (`BarWidget.qml`, `manifest.json`) to add the third **Answer** mode selector, reflect the new `tad.ipc/1` state fields, follow Omarchy theme tokens consistently, and invoke the updated CLI entry points (see `reuse.md`).

## 1. Plugin Manifest & Placement

- **Kind:** `bar-widget` (`schemaVersion: 1`, `allowMultiple: false`, `defaultSection: "right"`).
- **Plugin ID:** `<owner>.think-and-do` (kept stable in the installed manifest; do not hardcode personal identifiers in source docs).
- **Install path:** `~/.config/omarchy/plugins/<plugin-id>/` containing `manifest.json` and `BarWidget.qml`.
- **Entry point:** `barWidget: "BarWidget.qml"`.

## 2. Visual Surfaces (4 Layer-Shell Components)

| Surface | Layer / Namespace | Keyboard Focus | Input Mask | Visibility |
| :--- | :--- | :--- | :--- | :--- |
| **Bar Orb** | Top bar slot | None | Full button | Always visible when plugin is enabled |
| **Control Popup** | `Overlay` / `omarchy-think-and-do-popup` | `OnDemand` (with `HyprlandFocusGrab`, Escape closes) | Full popup | Toggled by left-clicking Bar Orb |
| **Companion Orb + Pill + Notice Bubble** | `Overlay` / `omarchy-think-and-do-pill` | `None` | Only the orb/pill column (rest click-through) | Visible when busy, inline notice shown, hands-free active, queue non-empty, or error present while daemon runs |
| **Floating Answer Card** | `Overlay` / `omarchy-think-and-do-answer` | `None` | Card bounds | Visible when `answer_card` is non-empty |
| **Annotation & Second-Cursor Canvas** | `Overlay` / `omarchy-think-and-do-draw` | `None` | Empty `Region {}` (100% click-through) | Visible when `drawings.length > 0` or `active_cursor != null` |

All overlay surfaces set `exclusionMode: ExclusionMode.Ignore` and `color: "transparent"`.

## 3. Bar Orb & Mouse Actions

- Compact pulsing circular orb matching the floating companion orb's color semantics.
- Optional corner microphone status dot pulsing whenever `handsfree == true` (green while standby/follow-up; coral/amber while hearing/transcribing).
- Mouse bindings:
  - **Left-click:** Toggle Control Popup and poll immediately.
  - **Right-click:** Trigger single-shot push-to-talk (`think-and-do-voice toggle`).
  - **Middle-click:** Emergency stop (cancel voice if recording + halt host).
- Tooltip shows current localized state label plus click legend.

## 4. Control Popup

Anchored `top: true, right: true` (`margins.top: 8`, `margins.right: 14`, scaled width ~`376 px`). Focuses the command text field automatically ~`50 ms` after opening.

Sections (top to bottom):
1. **Header:** Status dot, product title (`Think and Do · Omarchy`), live state subtitle, and daemon power `ToggleSwitch`.
2. **Mode Selector (3 equal buttons):**
   - `Drive (Act)` / `Drive (Agir)` → `drive`
   - `Guide (Teach)` / `Guia (Instrutor)` → `guide`
   - `Answer` / `Resposta` → `answer`
   *(Switching mode calls `--set-mode` live without restarting capture.)*
3. **Talk Button (Single-Shot Voice):** Shows `Super+Shift+V` hint; disabled with clear hint when `voice_available == false`; displays a companion `Cancel` button while actively recording.
4. **Hands-Free Toggle Row:** `ToggleSwitch` + subtitle showing wake-word standby prompt, active follow-up countdown (`Ns`), barge-in hint, or live notice. Disabled when Superwhisper/`pw-record` is absent (unless currently running so user can turn it off).
5. **Silent Text Input Row:** `TextField` + `Go` button. Submitting closes the popup and routes through `think-and-do-voice send <text>` ~`180 ms` later so typing also gets automatic host launch, zero-token stop words, steering, and queue chaining.
6. **Approval Banner** (visible only when `pending_approval != null`): Shows action summary + `Allow` / `Deny` buttons.
7. **Status Summary** (visible when any request/reply/done/error exists): Last request (max 2 lines), latest reply or done summary (max 3 lines), and error/notice (including actionable quota-exhausted or auth-expired hints, max 2 lines).
8. **Queue Preview** (visible when `queue_count > 0`): Header `Up next (N)` / `Na fila (N)`, `Clear queue` button, and up to 3 preview items.
9. **Footer Controls** (visible when busy, overlay items exist, or answer card open): `Stop (Super+Shift+Esc)` and `Clear overlay`.

## 5. Floating Companion Orb, Status Pill & Notch-Safe Positioning

- **MacBook Air M3 Notch Clearance:** Anchored `top: true, left: true, right: true` with `margins.top: Style.space(44)` so the glowing orb and status pill always sit cleanly **below** the display notch and top bar.
- **Smart Horizontal Dodging:** Default horizontally centered. Whenever `active_cursor` (or the latest drawing) lies near the top band (`y < 0.34`):
  - If target `x < 0.55`, glide smoothly (~`280 ms`, `OutCubic`) to the top-right edge (`width - pillWidth - 24`).
  - Otherwise, glide smoothly to the top-left edge (`24`).
- **Permanent Hands-Free "Listening" Badge:**
  - While `handsfree == true` (and single-shot `recording == false`), display a compact pill badge directly inside the companion pill **even during `Acting on screen...` / `Thinking...`** so the user always has unmistakable proof the mic is listening.
  - Badge text & color:
    - Standby / follow-up / active barge-in: **Listening** / **Ouvindo** (success/accent green).
    - Hearing speech: **Hearing you...** / **Ouvindo você...** (coral/red).
    - Transcribing: **Transcribing...** / **Transcrevendo...** (amber).
- **Inline Controls Inside Pill:**
  - `Stop` button while busy (hidden when approval buttons are displayed).
  - Queue preview line (`Up next (+N): ...`) when `queue_count > 0`.
  - Inline `Allow` / `Deny` buttons when `state == confirming`.
- **Inline Notice Bubble:** Renders `last_say` or `done_summary` directly beneath the pill (`max width ~480 px`), auto-fading after `8.5 s` for normal completion notices and `20 s` for questions (`?`). Includes a dismiss `×` button when idle.

## 6. Floating Answer Card & Drawing Canvas

- **Answer Card:** Right-aligned (`margins.top: 72`, `margins.right: 20`, width ~`340 px`, max height ~`460 px` with scrolling if long). Displays header (`Think and Do · Answer` / `Think and Do · Resposta`), `Close` button (invokes `--clear-overlay`), and plain-text body (`Text.PlainText`, **never** rich HTML or clickable links).
- **Click-Through Canvas (`Canvas`):**
  - Renders normalized `[0.0, 1.0]` items scaled to screen width/height:
    - `box` / `highlight` (rounded rect + tinted fill + optional tag),
    - `ellipse` and `circle` (stroke + soft fill + optional tag),
    - `arrow` (curved quadratic Bezier + filled arrowhead + optional tag) and `line`,
    - `step` (numbered badge circle + optional tag),
    - `label` / `card` / `point` (clamped inside screen margins so tags never clip off-edge).
  - Renders the live **second cursor** pointer arrow plus an animated expanding click ripple (`460 ms`, `OutCubic`) whenever `active_cursor.seq` advances.
  - Redraws only when the serialized drawing/cursor key changes or while the ripple animation runs.

## 7. Displayed States & Visual Semantics

| Effective `state` | Status Label (EN / PT-BR) | Visual Accent |
| :--- | :--- | :--- |
| `offline` | Offline / Desligado | Muted slate |
| `starting` | Select your display... / Selecione seu monitor... | Teal |
| `listening` | Listening... go ahead / Ouvindo... pode falar (or `Hearing you...` when speaking) | Coral/rose |
| `transcribing` | Transcribing voice... / Transcrevendo voz... | Amber |
| `thinking` | Thinking... / Pensando... | Mode accent (cyan=drive, violet=guide, blue=answer) |
| `acting` | Acting · `<label>` / Agindo · `<label>` | Emerald (drive) / Violet (guide) |
| `confirming` | Confirm action / Confirmar ação (with voice hint in hands-free) | Yellow/gold |
| `reconnecting` | Reconnecting to brain... / Reconectando ao cérebro... | Amber |
| `idle` | Shows active notice, follow-up countdown, wake hint (`Say "Hey Do"`), or `Ready · <Mode>` | Mode accent |

## 8. Commands Invoked by the Plugin & Polling Cadence

All subprocess calls use `~/.local/bin/` executables via `Quickshell.execDetached` (zero shell string interpolation):

| Action | Command |
| :--- | :--- |
| Poll merged state | `think-and-do-voice state` (reads stdout JSON) |
| Toggle host daemon | `think-and-do-voice daemon-toggle` |
| Toggle single-shot voice | `think-and-do-voice toggle` |
| Cancel active voice capture | `think-and-do-voice cancel` |
| Toggle hands-free mode | `think-and-do-voice handsfree-toggle` |
| Submit typed text | `think-and-do-voice send <text>` |
| Clear FIFO queue | `think-and-do-voice queue-clear` |
| Stop active task | `think-and-do-linux --stop` |
| Switch mode | `think-and-do-linux --set-mode <drive\|guide\|answer>` |
| Answer approval | `think-and-do-linux --approve <id> <yes\|no>` |
| Clear overlay & answer card | `think-and-do-linux --clear-overlay` |

Polling cadence (via `Timer`):
- `220 ms` when busy, popup open, overlay items visible, or hands-free hearing/transcribing/follow-up/notice active.
- `750 ms` when hands-free is in quiet standby.
- `1000 ms` when idle with hands-free off.
- Plus a single `140 ms` quick-poll right after any button click or command dispatch.

## 9. Theme & Language Following

- **Omarchy theme integration:** Use `Commons.Color.popups.background`, `Commons.Color.popups.border`, `Commons.Color.popups.text`, `Style.font.*`, and `Style.space(...)` for surfaces, borders, spacing, typography, and high-DPI sizing so the widget adapts automatically whenever the user switches Omarchy themes. Keep high-contrast semantic accent colors only for status dots, Listening badge, and mode differentiation (verifying readability on both dark and light themes).
- **Language following:** Read `lang` (`"en"` | `"pt"`) from the `think-and-do-voice state` response (which respects `config.toml`'s `stt_language` first, then `LC_ALL` / `LANG`). Default to system locale before the first poll returns.
- **No rich-text injection:** Every `Text` element displaying dynamic strings (requests, model replies, errors, approval summaries, queue items) MUST set `textFormat: Text.PlainText`.
