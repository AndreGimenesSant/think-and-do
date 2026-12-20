# 08 — Voice, Hands-Free, Wake Word, and Queue Chaining

The Voice Coordinator (`think-and-do-voice`) provides optional voice input over PipeWire (`pw-record`) and Superwhisper CLI while keeping text-only operation fully working without Superwhisper. Because the target machine is an 8 GiB RAM fanless laptop, silence detection runs entirely in pure-Python CPU code (**0% GPU, 0 LLM tokens**), and every transcription clip is hard-capped at **20 seconds**.

> Note: This module is refactored from the owner-authored voice script (see `reuse.md`) to speak the new `control.sock` (`tad.ipc/1`) protocol and write state under `$XDG_RUNTIME_DIR/think-and-do/`.

## 1. Dependencies & Graceful Degradation

- Required for voice: `pw-record` (PipeWire audio tools) and `superwhisper` CLI.
- Audio format: mono, 16 kHz, signed 16-bit little-endian raw PCM (`s16`), `40 ms` latency.
- If either binary is missing:
  - Text commands (`send`), daemon control, and overlay control continue to work normally.
  - Voice actions (`start`, `toggle`, `handsfree-start`) fail gracefully and publish a localized error in `voice.json`.

## 2. Single-Shot Voice State Machine (`Super+Shift+V` / Right-Click)

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> StartingHost: toggle / start (host offline)
    StartingHost --> Listening: host ready
    StartingHost --> Idle: timeout / picker cancelled
    Idle --> Listening: toggle / start (host ready)
    Listening --> Speaking: VAD start (90 ms voiced)
    Speaking --> Transcribing: end-of-speech pause OR noise escape OR 20s cap OR SIGUSR1
    Listening --> Idle: idle timeout (10 s, no speech) OR cancel
    Speaking --> Idle: cancel OR duration < 250 ms
    Transcribing --> Dispatching: non-empty cleaned text
    Transcribing --> Idle: empty / error / cancel
    Dispatching --> Idle: routed via control.sock (stop / confirm / mode / queue / steer / start)
```

Key single-shot rules:
- Triggering `toggle` while `listening` sends `SIGUSR1` to finish early (still discarding pure silence below `-43 dBFS` or shorter than `250 ms`). Triggering `toggle` while already `transcribing` is a no-op so it never cancels an in-flight transcription.
- **No second click required:** once the user finishes speaking and pauses past `voice_pause_ms` (default `1200 ms`, configurable `600–4000 ms`), the utterance closes, transcribes, and dispatches automatically.
- **Hard 20 s cap:** abort recording after `20 s` (wall safety guard `22 s`), keeping at most the trailing `20 s` of PCM before invoking Superwhisper.
- **Idle timeout:** close cleanly after `10 s` if speech never starts.

## 3. Continuous Hands-Free State Machine

```mermaid
stateDiagram-v2
    [*] --> Off
    Off --> Standby: handsfree-start (host ready)
    Standby --> Hearing: VAD start (90 ms voiced)
    Hearing --> Transcribing: pause / noise escape / 15 s cap
    Transcribing --> Standby: empty OR no wake word (in Standby)
    Transcribing --> FollowUp: wake word matched (or cmd routed)
    Transcribing --> ActiveBargeIn: host still busy after mid-task speech
    Standby --> ActiveBargeIn: host transitions to busy
    ActiveBargeIn --> FollowUp: host completes job (opens follow-up timer)
    FollowUp --> Hearing: VAD start (no wake word needed)
    FollowUp --> Standby: timer expires OR bare stop word
    Standby --> Off: handsfree-stop OR host offline > 6 s
    FollowUp --> Off: handsfree-stop OR host offline > 6 s
    ActiveBargeIn --> Off: handsfree-stop OR host offline > 6 s
```

Key hands-free rules:
- **Microphone arbitration:** Whenever manual single-shot recording (`voice.pid`) is active, hands-free clears its VAD state and PCM buffer and pauses polling until single-shot exits.
- **Post-transcription pipe drain:** Right after Superwhisper returns, discard stale PCM accumulated in both Python buffers and the OS pipe while transcription ran, then reset VAD. This prevents double-processing old speech or speaker echo.
- **Transcription cooldown:** Enforce a `400 ms` minimum cooldown between consecutive Superwhisper invocations to protect the laptop GPU.
- **Max utterance length:** `15.0 s` in hands-free mode (strictly below the `20 s` hard cap).
- **Host-offline self-exit:** If the desktop host stays unreachable for `> 6 s`, terminate hands-free cleanly and set `handsfree.json` to `off`.

## 4. Adaptive EnergyVAD Parameters

Pure-Python RMS dBFS energy detector running on `30 ms` frames (`480` PCM16 samples = `960` bytes at `16 kHz`).

| Parameter | Single-Shot Default | Hands-Free Default | Purpose |
| :--- | :--- | :--- | :--- |
| Sample rate / chunk | `16000 Hz` / `30 ms` | `16000 Hz` / `30 ms` | Standard speech bandwidth, low latency. |
| `margin_db` | `11.0 dB` | `10.5 dB` | Required margin above adaptive noise floor. |
| `min_db` | `-43.0 dBFS` | `-45.0 dBFS` | Absolute minimum floor so digital hiss never triggers. |
| `noise_db` (init / EMA) | `-60.0 dBFS` (`0.95/0.05`) | `-60.0 dBFS` (`0.95/0.05`) | Smoothly adapts to room hum while silent. |
| `start_ms` | `90 ms` (3 frames) | `90 ms` (3 frames) | Minimum continuous voiced audio to open utterance. |
| Pre-roll buffer | Last `10` frames (`300 ms`) | Last `10` frames (`300 ms`) | Preserves word-initial consonants before VAD fires. |
| `hangover_ms` (end pause) | `voice_pause_ms` (`1200 ms`, `600–4000`) | Idle: `max(700, voice_pause_ms - 200)`<br>Busy: `min(idle, 850 ms)` | Dynamic latency: natural thinking pauses when idle, fast `< 1 s` barge-in while a task is running. |
| `noise_escape_ms` | `900 ms` | `750 ms` | Closes utterance even under steady background fan/traffic noise (when audio sits ≥ `10 dB` below peak within a `6 dB` steady band) and raises `noise_db` to that level. |
| `min_utterance_s` | `0.25 s` | `0.25 s` | Accepts short commands (*"para"*, *"sim"*) while ignoring bumps/clicks. |
| `max_utterance_s` | `20.0 s` | `15.0 s` | Hard cap protecting fanless GPU. |

## 5. Text Normalization & Wake Word ("Hey Do") Matching

Before matching any phrase:
1. Strip STT non-speech annotations (`[...]`, `(...)`, `*...*`, musical note symbols `♪♫`). If no Unicode letter or number remains, treat as empty transcript.
2. Normalize for comparison: lowercase, Unicode NFD decomposition, strip combining accent marks, replace curly apostrophes, convert punctuation (except internal `'` and `-`) to spaces, collapse whitespace, trim leading/trailing spaces/apostrophes/hyphens.
3. Preserve original casing and accents in the remaining command text after stripping the wake prefix.

### 5.1 Wake Word Rules (Standby Only)
- Default `wake_words`: `["hey do", "think and do", "think"]` (configurable in `config.toml`; setting `handsfree_wake_word = false` bypasses wake requirement).
- **Whole-word prefix matching only** (longest candidate first so `"think and do"` strips fully before `"think"`):
  - Optional leading greetings before aliases: `ei`, `oi`, `hey`, `ok`, `okay`, `ola`, `fala`, `yo`, `alo`.
  - Multi-word phonetic aliases for `"hey do"`: e.g. `"hey do"`, `"ei do"`, `"ei du"`, `"hey du"`, `"hey doo"`, `"ei doo"`, `"oi do"`, `"oi du"`, `"ok do"`, `"ok du"`, `"ola do"`, `"ola du"`, `"e ai do"`, `"rei do"`.
  - Fuzzy two-word / joined STT variants **only when `"hey do"` is in `wake_words`**:
    - Prefix token in `{hey, hei, hay, ei, ey, eii, oi, ok, okay, rei, he, ai, ae}` (or two-word greeting `e ai`, `ei ei`, `hey hey`) followed by suffix token in `{do, du, doo, dou, doe, dough, duh, dew, dhu, dho}`; OR
    - Single joined hyphenated/fused token matching those prefix+suffix roots (e.g., `eidu`, `hey-do`, `heidou`).
  - Aliases for `"think and do"`: `"think and do"`, `"think in do"`, `"think n do"`, `"tink and do"`, `"fink and do"`, `"sink and do"`.
  - Aliases for `"think"`: `"think"`, `"tink"`, `"fink"`.
- **CRITICAL negative constraint:** A bare `"do"`—or casual speech starting with `"do"` such as `"Do que você está falando?"`, `"Do you want coffee?"`, `"Do nothing"`, or mid-sentence occurrences like `"I'm thinking about lunch"`—must **never** trigger Standby activation.
- **Wake word alone** (empty remainder): do not call the LLM; open a `15 s` follow-up window and show a localized listening confirmation (*"Yes, I'm listening!"* / *"Sim, pode falar!"*).

## 6. Post-Task Follow-Up Window

- Default duration: `handsfree_followup_s = 18.0` (clamped `5.0–60.0`).
- Opens automatically whenever:
  - A job finishes (transitions from `thinking`/`acting`/`confirming` to `idle`),
  - The wake word matches in Standby, or
  - Any valid voice command routes while Hands-Free is on.
- **Question extension:** If `last_say` contains `"?"`, add **+10 s** to the follow-up timer so the user has time to read and answer.
- During follow-up, no wake word is required (if the user still says *"Hey Do"*, strip it politely). Saying a bare stop word during follow-up closes the window back to Standby immediately without disturbing idle state.
- Refresh live host state right before routing a transcript: if a running job finished **during** Superwhisper transcription, open the follow-up window and pass `chained_from` metadata when the transcript is a continuation so speech is never lost in the race window.

## 7. Zero-Token Local Commands & Multilingual Stop Words

Evaluated locally **before** invoking the engine/LLM (**0 LLM tokens**):

| Intent | Rule | Examples (Non-Exhaustive) | Effect |
| :--- | :--- | :--- | :--- |
| **Confirm Allow** (only when `state == confirming`) | Whole normalized utterance | EN: `yes`, `yeah`, `yep`, `allow`, `approve`, `confirm`, `ok`, `okay`, `go ahead`<br>PT: `sim`, `pode`, `permitir`, `permite`, `autorizo`, `autorizar`, `confirma`, `confirmar`, `vai`, `manda ver` | Sends `approve(allow=true)` on `control.sock`. |
| **Confirm Deny** (only when `state == confirming`) | Whole normalized utterance | EN: `no`, `nope`, `deny`, `reject`, `cancel`, `don't`<br>PT: `nao`, `negar`, `nega`, `nao pode`, `recusar`, `recusa`, `cancela`, `cancelar` | Sends `approve(allow=false)` on `control.sock`. |
| **Stop / Abort** | Whole normalized utterance (optional polite prefix/suffix like `hey`/`please`/`por favor`, or 2–3× repetition like `"stop stop"`). **Never** matches longer task sentences like *"stop the timer"* or *"para o vídeo"*. | EN: `stop`, `stop it`, `stop now`, `stop that`, `cancel`, `cancel that`, `abort`, `halt`, `never mind`, `freeze`<br>PT/ES: `para`, `pare`, `parar`, `para tudo`, `pode parar`, `para agora`, `cancela`, `cancelar`, `chega`, `basta`, `esquece`, `deixa pra la`, `interrompe`, `detente`, `alto`<br>Other common languages supported equivalently (FR `arrête`/`annule`, DE `stopp`/`abbrechen`, RU `стоп`/`отмена`, JA `止めて`/`やめて`/`ストップ`, ZH `停`/`停止`/`取消`, KO `멈춰`/`그만`, HI `रुको`, AR `توقف`/`إلغاء`) | Clears FIFO queue, stops queue watcher, sends `halt` on `control.sock`. |
| **Clear Queue** | Whole normalized utterance | EN: `clear queue`, `cancel queue`, `drop queue`<br>PT: `limpa a fila`, `limpar fila`, `cancela a fila`, `apaga a fila`, `esvazia a fila` | Empties `queue.json` without interrupting the active job. |
| **Mode Switch** | Whole normalized utterance | `guide mode`, `switch to guide`, `instructor mode`, `modo guia`, `modo instrutor`, `drive mode`, `switch to drive`, `modo drive`, `answer mode`, `modo resposta` | Starts host if offline, sends `switch_mode` on `control.sock`. |

## 8. Mid-Action Routing: Barge-In vs. FIFO Queue Chaining

When a user command (voice **or** typed text via `think-and-do-voice send`) arrives while `state` is `thinking`, `acting`, or `confirming`:

1. Check zero-token local intents above first (`confirm`, `stop`, `clear_queue`, `switch_mode`).
2. **Correction / Override (`steer`):** Matches correction starters/infixes (e.g., PT: `nao `, `na verdade`, `espera`, `pera`, `para e`, `em vez disso`, `ao inves`, `melhor`, `muda pra`, `errado`, `esse nao`; EN: `no `, `wait`, `actually`, `instead`, `rather`, `stop and`, `not that`, `wrong`, `change it`) — or any mid-task phrase that does not match an additive continuation.
   - Set `steering_until = now + 3.0 s` in `voice.json` so the queue watcher **preserves** queued items during the handoff.
   - Send `submit(text, replace_active=true, source=...)` over `control.sock` in a single atomic call.
   - Strip any prior steering suffix before attaching the interrupted request summary so repeated corrections never nest.
3. **Additive Continuation (`queue`):** Matches additive starters (e.g., PT: `e depois`, `depois`, `logo depois`, `em seguida`, `na sequencia`, `tambem`, `e tambem`, `alem disso`, `e quando`, `quando terminar`, `assim que`, `por fim`, `e abre/clica/fecha/pesquisa/digita/envia/...`; EN: `and then`, `then`, `after that`, `afterwards`, `once done`, `when done`, `when finished`, `as soon as`, `next`, `also`, `and also`, `plus`, `additionally`, `finally`, `and open/click/close/search/find/play/type/send/check/go/show/read/reply`).
   - Append to `queue.json` (under `flock` `queue.lock`, max **6** items; reject silently beyond cap with current count notice).
   - Ensure `queue-run` watcher process is running.
   - Show short notice (`"Queued next (#N)"` / `"Na fila (#N)"`). Active job continues uninterrupted.

### 8.1 Queue Watcher (`queue-run`) Lifecycle
- Polls every `150–350 ms` while `queue.json` is non-empty; exits immediately when empty or if host stays unreachable `> 6 s`.
- Honors `steering_until`: waits without clearing queue while an active correction restarts the job.
- When host returns to `idle`:
  - **Clear queue** (after `600 ms` debounce) if `last_error` is non-empty, or `label` indicates stopped / denied / mouse takeover / paused-without-done.
  - **Pause queue** (wait for human input) if `last_say` contains `"?"` (assistant asked a question).
  - **Continue** if previous job completed cleanly: wait `400 ms` settle time, re-verify host is still `idle`, pop item 0, submit via `control.sock` with `chained_from = { prev_request, prev_summary }`, then wait up to `4 s` until host acknowledges `thinking`/`acting`/`confirming` before watching for the next completion.

## 9. Superwhisper Invocation

- Write utterance PCM to an ephemeral `0600` WAV file inside `$XDG_RUNTIME_DIR/think-and-do/` (`voice.wav` or `hf-utt.wav`), clamped to at most `20 s` (trailing audio retained if longer).
- **Privacy & safety:** Delete the WAV file unconditionally inside `finally:` right after transcription finishes or fails.
- Invoke `superwhisper transcribe <wav_path>` (timeout `10 s`, no auto-paste into active windows).
- Parse JSON reply `{ "ok": true, "session_id": ... }`.
- Poll `superwhisper status` every `80 ms` (timeout `20 s`) until `last.session_id` matches; extract `last.text` or `last.error`.
- **Cloud STT (optional):** Managed exclusively through Superwhisper's own user-configured mode (Offline / Offline Lite / Cloud). Think and Do never uploads audio on its own and defaults to short local phrases.

## 10. State Files & Logs

- All runtime files live in `$XDG_RUNTIME_DIR/think-and-do/` (`0700`), written atomically with mode `0600`:
  - `voice.json`: `{ phase, recording, speaking, text, error, steering_until, updated }` (transient errors auto-expire after `6 s` in UI projection).
  - `handsfree.json`: `{ enabled, status, followup_left, wake_hint, notice, notice_ts, updated }` (notices auto-expire after `4.5 s`).
  - `queue.json`: `[ { id, text, context, added_at } ]`.
- `think-and-do-voice state` merges `desktop.json`, `voice.json`, `handsfree.json`, and `queue.json` (plus `voice_available` and `lang`) into one JSON object on stdout for the Omarchy plugin.
- Logs under `$XDG_RUNTIME_DIR/think-and-do/logs/`: `voice.log`, `handsfree.log`, `queue.log` (timestamped concise routing lines: duration, wake match boolean, mode switch, error code — rotated at 1 MiB, never logging raw audio or secrets).
