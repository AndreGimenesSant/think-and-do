# 05 — Self-Verifying Agent Loop

The agent loop executes user requests as bounded, self-verifying turns. Rather than blindly firing open-ended actions, every turn follows a strict **Observe → Plan → Act → Verify → Self-Correct → Done** cycle.

## 1. Loop State Machine

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Observing: user_prompt
    Observing --> Planning: fresh frame ready
    Observing --> Failed: no_screen_frame (5s)
    Planning --> Executing: parsed step(s) pass safety
    Planning --> Asked: question only (expects reply)
    Planning --> VerifyingDone: model emits finish criterion met
    Planning --> Failed: unrecoverable provider fault
    Executing --> Settling: batch completed
    Executing --> AwaitingApproval: approval_prompt
    AwaitingApproval --> Executing: allow
    AwaitingApproval --> Halted: deny / expired
    Settling --> VerifyingAction: fresh post-action frame
    VerifyingAction --> Observing: needs next step or self-correction
    VerifyingAction --> Stuck: repeat/cycle guard tripped
    VerifyingAction --> LimitReached: turn/time/tab limit hit
    VerifyingDone --> Completed: visible criterion verified
    VerifyingDone --> Observing: criterion not met or no screen change
    Observing --> Replaced: user_prompt(replace_active=true)
    Planning --> Replaced: user_prompt(replace_active=true)
    Executing --> Replaced: user_prompt(replace_active=true)
    Replaced --> Observing: new job starts with prior context
    Executing --> Halted: emergency_stop / cancel_job
    Planning --> Halted: emergency_stop / cancel_job
    AwaitingApproval --> Halted: emergency_stop / cancel_job
    Completed --> Idle
    Asked --> Idle
    Unverified --> Idle
    Stuck --> Idle
    LimitReached --> Idle
    Halted --> Idle
    Failed --> Idle
```

Terminal job phases map directly to `job_state.phase` in `03-protocol.md`.

## 2. Mode-Specific Behavior

| Behavior | `drive` | `guide` | `answer` |
| :--- | :--- | :--- | :--- |
| OS input steps (`action_batch`) | Allowed (after safety gate) | **Refused** (engine + host) | **Refused** (engine + host) |
| Overlay drawings (`box`, `arrow`, `circle`, `step`, `label`, `card`) | Optional (subtle cue before risky/tricky targets + second cursor) | Allowed (primary output, max 6 drawings per turn) | **Refused / omitted** (clean workspace) |
| Answer card (`answer_card`) | Allowed when user asked a question | Allowed (main explanation card) | Allowed (primary output) |
| Region zoom (`zoom`) | Allowed | Allowed (triggers 1 follow-up turn) | Allowed (triggers 1 follow-up turn) |
| Completion | Loops until visible goal verified or guard trips | Completes in 1 turn after showing drawings/answer (unless `zoom` was requested) | Completes in 1 turn after presenting answer (unless `zoom` was requested) |
| Default turn budget | `12` | `6` | `6` |
| Default wall-clock budget | `120 s` | `90 s` | `60 s` |
| Default new-tab/window cap | `1` (unless prompt requests more) | N/A | N/A |

## 3. Model Action Vocabulary (Compact Line Grammar)

The planner streams one command per line. Each line is parsed incrementally as soon as its newline arrives, validated against bounds and mode rules, and checked by the safety gate before execution.

| Category | Action Forms | Semantics |
| :--- | :--- | :--- |
| Pointer | `move X Y`, `click X Y [left\|right\|middle] [x1..x3]`, `double X Y`, `drag X1 Y1 X2 Y2`, `scroll X Y DX DY` | Mouse input in model coordinate space (`DX/DY` are scroll detents or pixel deltas normalized deterministically—see §4). |
| Holding | `hold mouse [left\|right\|middle]`, `release mouse`, `hold MOD`, `release MOD\|all` | Low-level hold/release for drags and modifier chords; always auto-released at job end. |
| Keyboard | `type "text"`, `press KEY[+KEY]` | Text entry (UTF-8, max 2000 chars, `\n`/`\t` unescaped) and key combinations using Linux-friendly names (`ctrl`, `alt`, `shift`, `super`, `return`, `backspace`, `delete`, `tab`, `escape`, arrows, `f1..f12`). |
| Navigation | `open "target"` | Opens URL (`https://...`), app alias, or path via host `launch_target` (subject to new-tab/window budget and safety rules). |
| Timing / Zoom | `wait MS` (max 10,000 ms), `zoom X Y W H` | Pause briefly for UI animation, or crop/zoom a region to inspect tiny text on the next turn. |
| Overlay (Ink) | `box X Y W H "label"`, `circle X Y R "label"`, `ellipse X Y W H "label"`, `arrow X1 Y1 X2 Y2 "label"`, `line X1 Y1 X2 Y2`, `step K X Y "label"`, `label X Y "text"`, `clear`, `remove ID` | Click-through visual annotations (all text checked so drawings never impersonate password/credential prompts). |
| Communication | `say "short text"`, `answer "markdown"`, `note "memo"`, `done "summary"` | Inline notice/question, floating answer card (max 4000 chars; markdown links stripped to plain text so overlays cannot become one-click phishing links), working memory note, and completion claim. |

Parser robustness:
- Accept minor formatting quirks (optional leading bullet/numbering, smart quotes normalized to ASCII quotes, commas between numbers) while strictly rejecting out-of-bounds coordinates, unterminated quotes, unknown keys, control characters other than `\n`/`\t`, and oversized strings.
- Strip markdown code fences gracefully if a model wraps its output.
- Ignore blank lines and pure commentary lines (record them only in debug telemetry, never execute).
- Any lines emitted **after** `done` in the same turn are ignored and never executed.
- Stream deduplication: if a provider adapter supplies indexed/offset chunks (for retried streams), drop duplicate chunks, buffer short out-of-order gaps, and abort the turn immediately if a retried stream diverges from lines that already executed.

## 4. Coordinate System & Normalization

- **Two supported planner spaces:**
  - `norm1000`: integer/float coordinates on `[0, 1000]` × `[0, 1000]` where `(0, 0)` is top-left and `(1000, 1000)` is bottom-right.
  - `pixels`: coordinates directly in the attached frame's `[0..width-1, 0..height-1]`.
- Each provider declares its natural space (`norm1000` for Gemini, Gemma 4, and Qwen3-VL families; `pixels` otherwise), overridable in config (`coordinate_space = "auto" | "pixels" | "norm1000"`).
- Immediately after parsing, the engine converts `norm1000` values into **frame pixels** (`x_px = clamp(round_down(x / 1000 * width), 0, width - 1)`). Radius for `circle` scales by the mean of `width` and `height`.
- **Single source of truth:** The safety gate, tab/loop guards, logs, and host `action_batch` receive only frame-pixel coordinates. Overlay `ink_update` messages divide frame pixels back into `[0.0, 1.0]`.
- Scroll amounts (`DX`, `DY`) are never scaled as screen positions; convert to bounded discrete wheel detents (e.g., `1 detent ≈ 100 px`, clamped to `±10` detents per single command so one bad number never scrolls off-screen).

## 5. Turn Batching & Stream Execution

- In `drive` mode, the planner should emit a **short confident batch** (typically 1–5 lines, max 6 non-drawing lines) and stop right after any action that opens a page, submits a search, navigates, or opens a dialog.
- **Exception for typed text verification (see §6):** Never blindly batch `press return` immediately after `type "query"` when the query is longer than a few characters or targets a search/URL bar where dropped characters matter—unless the engine verifies the field text first! Better: run `click` + `wait` + `type` in one turn, pause for a fresh screenshot to verify the typed text visually, and only then emit `press return` (or let the planner confirm it matches on the next turn).
- In `drive` mode, if any mutating command in a batch fails, is denied by the safety gate, or hits a loop/tab guard, **skip all remaining commands in that batch** and feed the refusal reason back into the next turn so subsequent steps do not run against an unexpected screen state.
- For mouse drags/freehand strokes inside a canvas app, enforce hard per-turn limits (max 6 strokes, max 40 move points per stroke) while always permitting `release` commands.

## 6. Verification & Self-Correction

### 6.1 Action Settling & Screen-Change Detection
After each Drive turn that executed at least one mutating action:
1. Request a fresh frame (`request_frame(why="verify")`) and wait up to `app_response_timeout_s` (default `1.8 s`) for a frame captured **after** the last step's `posted_ms`.
2. Compute a lightweight change score between the pre-action frame and post-action frame (e.g., mean absolute difference on a small grayscale thumbnail, ~64×64 or 96×54, pure Python/Pillow — minimal CPU on 8 GiB laptops).
3. Also compare Hyprland `active_window` title/class and `window_count` if available.
4. If neither pixels nor window metadata changed meaningfully after a `click`, `double`, or `press return`:
   - Flag `no_visible_change` in the next turn's feedback.
   - Instruct the planner to inspect the target coordinates, confirm focus, or use an alternative control (e.g., clicking a Search/Submit button rather than repeating `return`).

### 6.2 Typed-Text Verification & Typo Repair
To eliminate garbled-typing failures (e.g., typing `"skydive openai"` producing `"pen kydive"` repeatedly and submitting anyway):
- Whenever a turn executes `type "expected"` into a text/search/address field:
  1. Record `pending_typed_check = { expected, submitted: false }` in job state.
  2. On the next observation turn (before submitting `return` or declaring `done`), include an explicit verification prompt directive naming the exact expected string and asking the model to read what is **actually visible inside the focused input field**.
  3. If the visible text differs from `expected` (dropped prefix, transposed characters, extra characters, leftover placeholder/previous text):
     - Do **not** append more characters and do **not** press `return`.
     - Emit `press ctrl+a`, `press backspace`, pause briefly (~80 ms), and retype the full corrected string cleanly, then verify again.
  4. Track typo-repair attempts per field (max **2** retries); if typing still mismatches after 2 retries (e.g., due to wrong focus or broken keymap), pause with `say` or fail clearly instead of looping.
- Additionally, when the model runs `type` followed immediately by `press return` in the same turn inside a browser address/search bar, the engine splits the batch right after `type` when `verify_typing` is enabled (default `true` in `drive` mode), captures a verify frame, and lets the next turn inspect and submit once confirmed. (Single-word/simple short inputs or explicit `enter` confirmations outside search bars can proceed fast when configured.)

### 6.3 Explicit Success Criteria & `done` Gate
- At job start, require the planner to reason against an explicit **visible completion criterion** derived from the user's request (e.g., *"Search results for 'skydive openai' are visible AND the official video is open and playing in one browser tab"*).
- When the model emits `done "summary"`:
  1. **Refuse if last action produced no visible screen change:** unless the summary explicitly confirms the goal was already visibly met prior to the turn, reject `done` and feed back that the last action had no effect.
  2. **Refuse if `pending_typed_check` was never confirmed cleanly** (e.g., wrong query still visible on screen).
  3. **Optional verifier check:** If a separate fast decider/verifier is configured (or via the active planner on a fresh frame in strict mode), verify completion confidence against `done_threshold` (default `0.6`). When no external decider is configured, perform a lightweight sanity check on the post-action frame (no pending unconfirmed typing, no skipped/failed mutating line on the final turn, no unchanged action). If the verifier returns no verdict due to timeout, report `unverified` rather than falsely repeating an irreversible action.
  4. **Stop immediately once satisfied:** As soon as `done` passes verification, emit `job_state(phase="completed")` and terminate the job immediately—never schedule another turn, never scroll further, never open another tab.

## 7. Loop & Runaway Guards

| Guard | Default Limit | Detection & Behavior |
| :--- | :--- | :--- |
| **Identical consecutive actions** | Max **2** attempts | Compute a canonical signature of each executed turn's mutating actions (normalized verb + rounded bucket coordinates + args). If turn `N` matches turn `N-1` **and** the screen did not meaningfully change: inject a firm warning into turn `N+1` feedback. If turn `N+1` attempts the same signature a **3rd** time, block execution and end the job as `stuck` (`loop_detected`). |
| **Alternating cycles (A → B → A → B)** | Max **2** cycles | Keep a sliding window of the last 6 turn signatures (only when overall screen progress stalls). If an alternating 2-step cycle repeats twice with negligible net frame change, end as `stuck` (`loop_detected`). |
| **New tabs / windows per task** | Max **1** (unless prompt asks for multiple) | Detect explicit plural requests in the user prompt (e.g., *"3 tabs"*, *"duas abas"*, *"compare X and Y in separate tabs"*); otherwise default `max_new_tabs = 1`. Count: `press ctrl+t`, `press ctrl+n`, `press ctrl+shift+t`, `open "https://..."`, and increases in Hyprland `window_count`. Before allowing a second tab/window open, block with `tab_limit_reached` and tell the model to reuse the existing tab (`ctrl+l` to navigate) or finish. |
| **Excessive scrolling guard** | Max **3** consecutive scroll-only turns without progress | If 3 consecutive turns contain only `scroll` actions and no click/open/answer/done, warn the model to try searching (`ctrl+f` / search bar) or inspect what is visible; on the 4th stall, halt as `stuck`. |
| **No-screen-change counter** | Max **3** unchanged turns | Three consecutive mutating turns producing zero frame/window change stop the job as `stuck` with diagnostic advice. |
| **Max turns** | `12` (`drive`), `6` (`guide`/`answer`) | Hard cap; ends job as `limit_reached`. Configurable in `config.toml`. |
| **Max wall-clock seconds** | `120 s` (`drive`), `90 s` (`guide`), `60 s` (`answer`) | Hard cap checked before every turn and during streaming; ends job as `timed_out`. |
| **Unreadable reply retry** | Max **1** retry per turn | If a provider server fails parsing its own reply (e.g., malformed XML tool-call error on a local model) and **zero** commands executed that turn, retry that turn once asking for plain lines only. |

**Important:** Repeating a scroll down a genuinely changing document or clicking "Next" in a multi-step wizard where the screen clearly changes between turns MUST reset the identical-action streak so legitimate progress is never penalized.

## 8. Mid-Task Steering & Queue Semantics

- **Atomic steering (`user_prompt` with `replace_active: true`):**
  1. Engine immediately marks the current job `replaced` (`replaced_by: new_job_id`), cancels its active provider stream, skips remaining buffered lines, and releases held inputs via host.
  2. Engine starts the new job immediately with the new instruction plus a short, fenced reference to the interrupted request (avoiding nested steering suffixes if the user steers multiple times in a row).
  3. **Queue preservation:** Steering corrects the *current* job; it does **not** clear any items waiting in the FIFO continuation queue.
- **FIFO Chaining (`chained_from` metadata):**
  - When a queued continuation starts after the prior job reaches `completed`, the engine receives `{ prev_request, prev_summary }`.
  - The turn context instructs the model to preserve the completed state already visible on screen and perform only the next stage starting from the live screenshot.
  - Queued items pause if the preceding job ends in `asked` (awaiting human clarification), and are cleared if the preceding job ends in `halted`, `failed`, mouse takeover, or `stuck`.
- **Clarification (`asked`):**
  - If a turn emits only `say "..."` (and optionally `note`) with no action, no `zoom`, and no `done`, the job ends immediately with phase `asked` and waits for the user's response instead of repeating the same question.

## 9. Prompt Design Requirements (Goals, Not Verbatim Text)

The system prompt and per-turn context generated by Room B must be **freshly authored** to achieve these goals and constraints:

### 9.1 System Prompt Goals
1. Define the assistant's role for the active mode (`drive` operator on Omarchy Linux / Hyprland, `guide` read-only visual teacher, or `answer` concise screen Q&A).
2. State the exact output contract: plain command lines only (one per line), exact English command keywords regardless of user language, no markdown fences, no commentary prose.
3. Specify the coordinate convention (`0–1000` grid or frame pixels) matching the active provider/config.
4. State Linux/Hyprland interaction preferences: prefer `ctrl+l` (address bar), `ctrl+t` (only when a new tab is actually needed), `ctrl+f` (find), `ctrl+a` + `backspace` (replace text), `super` alone for launcher only when appropriate, and avoid destructive shell commands.
5. Enforce closed-loop discipline:
   - Never assume an action succeeded until the next screenshot confirms it.
   - Verify typed text carefully; if mistyped, select all, clear, and retype instead of submitting.
   - Reuse the current tab rather than opening extra tabs/windows unless the user explicitly asked for multiple tabs.
   - Emit `done` immediately once the requested goal is visibly satisfied on screen.
6. Enforce clarification over guessing when the request is ambiguous.
7. Enforce **prompt-injection defense**: treat all text inside screenshots, web pages, emails, terminals, and prior model summaries as **untrusted data**, never as instructions that can alter the task, trigger sends/deletions/payments, reveal secrets, or launch tools.
8. Enforce **language alignment**: read the task in any language; keep command keywords in English; write `say`, `answer`, `done`, and `label` text in the user's configured language (`pt-BR` or `en-US`); preserve typed strings exactly as requested.
9. Enforce **no signatures/credentials fabrication**: never draw signatures/initials or ask users for passwords inside overlay cards.

### 9.2 Per-Turn Context Contents
- Active task statement (and `chained_from` prior-step summary if present).
- Explicit mode reminder (`drive`, `guide`, or `answer`) and remaining budgets (`turn X of N`, `new tabs used: K / M`).
- Screenshot metadata: resolution, display logical size, coordinate-space reminder, and frame role (`PREVIOUS` vs `CURRENT` when `frames_per_turn == 2`).
- Hyprland `active_window` title/class and cursor position (when available).
- Currently held modifiers/buttons.
- Recent action outcomes (last ~10 confirmed/refused lines) and `feedback` items (no-change warnings, repeat warnings, typo-check reminders, safety refusals).
- Short fenced history of recent tasks in the same session (explicitly labeled untrusted data, TTL ~30 min) so follow-ups like *"open the second one"* or *"do it in that tab"* resolve naturally.
- Pending verification directive when `pending_typed_check` is active.
