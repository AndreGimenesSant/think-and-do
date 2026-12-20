# 07 — Model Provider Adapters

## 1. No Default Model Policy

The repository ships **no default provider or model**. If `provider` is empty or omitted in `~/.config/think-and-do/config.toml`:
- The engine still starts and binds `brain.sock` so the UI reports clearly why jobs cannot run.
- Any submitted job fails fast with `provider_unconfigured` and instructs the user to run `think-and-do setup` (or `install.sh --configure-only`).
- Providers are specified using `<vendor>:<model>` syntax (case-insensitive vendor prefix). CLI providers allow an empty `<model>` (`agy:`, `codex:`, `claude-cli:`) to defer to that CLI's own configured default model.

## 2. Shared Adapter Contract

Every provider implements one streaming adapter interface:

- **Metadata properties:**
  - `name`: string identifier (`"<vendor>:<model>"`).
  - `supports_images`: boolean (`true` for all screen-planning providers).
  - `coord_space`: `"norm1000"` or `"pixels"` (overridable via `coordinate_space` config).
  - `requires_key`: boolean (`false` for CLI and loopback local servers).
  - `timing`: per-call telemetry record (`request_start`, `headers_at`, `first_token_at`, `done_at`, `input_tokens`, `output_tokens`).
- **Method:** `stream(messages, images, max_tokens) -> AsyncIterator[str | IndexedDelta]`
  - Must yield text incrementally as tokens arrive (never buffer the full reply when streaming is supported).
  - May yield `IndexedDelta(text, offset, attempt)` when the underlying transport can resend or restart a reply, enabling stream deduplication.
  - Uses `httpx` directly for HTTP/SSE adapters (**no vendor SDKs**).
  - Never puts API keys, bearer tokens, or raw auth outputs in exceptions or logs.
  - Must clean up subprocesses and temporary frame dirs inside `finally:` even on cancellation.

## 3. Unified Error Classification (Including Quota Exhausted)

Every adapter maps failures into a structured `ProviderFailure(code, message, recoverable)`:

| Error Code | Trigger Conditions | User-Facing Guidance |
| :--- | :--- | :--- |
| `provider_unconfigured` | Empty `provider` in config | Run setup to choose a provider and model. |
| `provider_missing_key` | Required API key env var is unset or blank | Add `<ENV_VAR>=...` to `~/.config/think-and-do/env` and restart the engine. |
| `provider_auth_failed` | HTTP `401`/`403`; CLI reports signed-out / login required / invalid token | Re-authenticate (`agy login`, `claude auth login`, `codex login`, or replace API key). |
| `provider_quota_exceeded` | HTTP `402`; HTTP `429` or SSE/CLI error text indicating billing, credit exhaustion, insufficient quota, usage cap, or daily/monthly limit reached (distinct from short-term RPM bursts) | Quota exhausted on `<provider>`. Wait for reset, top up credits, or switch provider/model via setup. |
| `provider_rate_limited` | Transient HTTP `429` with burst/per-minute throttling (no quota-exhaustion signal) | Temporarily rate limited; retry shortly. |
| `provider_model_not_found` | HTTP `404` or vendor error reporting unknown/unavailable model ID | Check available models (e.g., `agy models`, `ollama list`) and update `config.toml`. |
| `provider_timeout` | Connect/read/turn deadline exceeded | Model timed out; retry or choose a faster model. |
| `provider_unreachable` | DNS/TCP/TLS failure or connection refused on local server | Check network or start Ollama / LM Studio. |
| `provider_tool_violation` | CLI adapter invoked a disallowed tool or read outside `frame_dir` | Terminated subprocess for safety; retry or pick another model. |
| `provider_bad_output` | Invalid JSON/SSE, empty reply, or model-server XML/tool-call parse crash | Engine retries once if zero steps ran that turn. |

Quota-exhaustion detection heuristics (case-insensitive substring checks on vendor/CLI error messages, checked **before** generic rate-limit classification):
- Look for explicit billing/quota terms such as `quota`, `insufficient_quota`, `exceeded your current quota`, `billing`, `out of credits`, `usage limit`, `limit reached`, `resource_exhausted` (when paired with quota/limit), or HTTP `402 Payment Required`.
- Do **not** hide quota exhaustion behind a generic retry loop—surface `provider_quota_exceeded` immediately to `desktop.json` and the inline notice bubble so the user knows to switch models.

## 4. Supported Providers

### 4.1 Google Antigravity CLI — `agy:<model>` (alias `antigravity:`)
- **Binary discovery:** `$PATH`, `/usr/bin/agy`, `/usr/local/bin/agy`, `~/.local/bin/agy`.
- **Auth detection:** Run `agy login --status` (timeout 5 s, trimmed env, cwd `~`); exit code `0` → `signed_in`, else `signed_out`. Never inspect credential files or print CLI output.
- **Model listing (for setup wizard):** `agy models` (timeout 4 s, display selectable IDs).
- **Invocation (one subprocess per turn):**
  - Flags: optional `--model <model>`, `--disable-slash-commands`, `--sandbox`, `--output-format stream-json`, `--add-dir <frame_dir>` (when frames are attached), `--print=<prompt>`.
  - `cwd`: empty `0700` temp dir under `$XDG_RUNTIME_DIR/think-and-do/ephemeral-frames/`.
  - `env`: trimmed allowlist (`DBUS_SESSION_BUS_ADDRESS` allowed only if required by CLI login keyring, never API keys).
  - `stdin`: `/dev/null`.
  - **Timeout:** `90 s` per turn.
- **Image passing:** Write JPEG frames as `frame_<idx>_seq<seq>.jpg` (`0600`) inside `<frame_dir>`. List `PREVIOUS` and `CURRENT` paths in the prompt and instruct the model to read `CURRENT` first. Delete `<frame_dir>` and `<workdir>` immediately in `finally:`.
- **Coordinate space:** `norm1000` for Gemini / Gemma 4 model IDs and empty default; `pixels` for Claude model IDs served via `agy`.
- **Streaming & Tool-jail:** Parse NDJSON lines:
  - `event == "init"` → mark headers timing.
  - `event == "step_update"` with `step_type == "tool"`: allow **only** `read_file` / `view_file` targeting a resolved path inside `<frame_dir>`. Any other tool or out-of-dir path immediately SIGKILLs the process and raises `provider_tool_violation`.
  - `event == "step_update"` with `step_type == "agent_response"` → yield `text_delta` (strip markdown fences).
  - `event == "result"` → extract token usage; non-`SUCCESS` status maps to unified error codes (checking quota/auth/rate-limit signals); fall back to `result.response` only if no deltas were streamed.

### 4.2 Claude Code CLI — `claude-cli:<model>` (alias `claude-code:`)
- **Binary discovery:** `$PATH`, `/usr/bin/claude`, `/usr/local/bin/claude`, `~/.local/bin/claude`, `~/.npm-global/bin/claude`.
- **Auth detection:** Run `claude auth status` (timeout 5 s, trimmed env); parse JSON `loggedIn` boolean; never print raw output (may contain emails).
- **Invocation (one subprocess per turn):**
  - Flags: `--print`, `--output-format stream-json`, `--verbose`, `--model <model>` (if specified), `--allowedTools Read`, `--disallowedTools Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch,Glob,Grep,Task,Agent,TodoWrite`, `--no-session-persistence`, `--add-dir <frame_dir>` (when frames exist), `<prompt>`.
  - `cwd`: empty `0700` temp dir under `ephemeral-frames/`; trimmed env (no API keys); `stdin`: `/dev/null`.
  - **Timeout:** `90 s` per turn.
- **Image passing:** Ephemeral `0600` JPEGs in `<frame_dir>`, deleted in `finally:`.
- **Coordinate space:** `pixels`.
- **Streaming & Tool-jail:** Parse NDJSON lines:
  - `type == "system"` → mark headers timing.
  - `type == "assistant"` → inspect every `tool_use` block; allow **only** `Read` targeting a resolved path inside `<frame_dir>`. Kill immediately on violation. Extract `text` blocks and yield incrementally.
  - `type == "result"` → capture usage; if `is_error` is true, classify error (quota/auth/etc.).

### 4.3 Codex CLI (Optional) — `codex:<model>` (alias `chatgpt:`)
- **Binary discovery:** Trust-checked absolute path (`codex_bin` override, common install dirs, absolute `PATH` entries; owner root or current UID, not world-writable).
- **Auth detection:** Run `codex login status` (timeout 5 s); classify into `signed_in` (ChatGPT), `api_key_only`, `signed_out`, or `unknown`. Never print raw output.
- **Invocation (persistent ephemeral app-server over stdio JSON-RPC):**
  - Inspect `codex features list` and disable shell, exec, browser, apps, plugins, computer-use, image-gen, view-image, multi-agent, hooks, memories, web search, and permission tools; fail closed if shell execution cannot be disabled.
  - Read `codex mcp list --json`; disable every listed MCP server via config overrides and confirm via runtime `mcpServerStatus/list` that zero MCP tools are active before starting any turn (fail closed on failure).
  - Run with `sandbox: "read-only"`, `approvalPolicy: "never"`, `ephemeral: true`, empty `0700` workdir, trimmed env.
  - Expose exactly one dynamic tool returning `{ "lines": [...] }` command strings; reject any other tool/item type immediately.
  - **Turn timeout:** `90 s` (RPC init timeout `30 s`).
- **Image passing:** Inline `data:image/jpeg;base64,...` URLs (never written to disk).
- **Coordinate space:** `pixels`.
- **Deduplication:** Emit `IndexedDelta` offsets per tool call ID so retried calls never double-execute.

### 4.4 Google Gemini API — `gemini:<model>`
- **Endpoint:** `POST {base_url}/models/{model}:streamGenerateContent?alt=sse` (default base `https://generativelanguage.googleapis.com/v1beta`).
- **Auth:** `GEMINI_API_KEY` (fallback `GOOGLE_API_KEY`) sent in `x-goog-api-key` header (never in URL query string).
- **Image passing:** `inline_data` base64 JPEG parts before the user text part.
- **Thinking tuning:** For low-latency control loops, request lowest supported thinking setting (`thinkingBudget: 0` on 2.x Flash, `thinkingLevel: "minimal"` on 3.x Flash < 3.8, `thinkingLevel: "low"` on 3.8+ / 4.x non-specialized models). If HTTP 400 rejects `thinkingConfig` before any output arrived, retry once without `thinkingConfig`.
- **Coordinate space:** `norm1000`.
- **Timeouts:** connect `10 s`, read `60 s`, write `30 s`.
- **Streaming:** Parse SSE `data:` JSON objects; yield non-thought `text` parts; capture `usageMetadata`; map inline `error` objects (especially `RESOURCE_EXHAUSTED` / quota messages).

### 4.5 OpenAI Responses API — `openai:<model>`
- **Endpoint:** `POST {base_url}/responses` (default base `https://api.openai.com/v1`).
- **Auth:** `OPENAI_API_KEY` in `Authorization: Bearer <key>` header.
- **Image passing:** `input_image` parts with `data:image/jpeg;base64,...` URLs; send `store: false`.
- **Coordinate space:** `pixels`.
- **Timeouts:** connect `10 s`, read `60 s`, write `30 s`.
- **Streaming:** Handle `response.output_text.delta`, `response.completed` (usage), and terminal error events (`error`, `response.failed`, `response.incomplete`, `response.refusal.done`).

### 4.6 Anthropic Messages API — `anthropic:<model>`
- **Endpoint:** `POST {base_url}/messages` (default base `https://api.anthropic.com/v1`).
- **Auth:** `ANTHROPIC_API_KEY` in `x-api-key` header + `anthropic-version: 2023-06-01`.
- **Image passing:** `image` content blocks (`source: { type: "base64", media_type: "image/jpeg", data }`) placed before text in the final user message.
- **Coordinate space:** `pixels`.
- **Timeouts:** connect `10 s`, read `60 s`, write `30 s`.
- **Streaming:** Handle `message_start` (input usage), `content_block_delta` (`text_delta`), `message_delta` (output usage), `error`, and `message_stop`. Error if stream closes before `message_stop`.

### 4.7 OpenRouter — `openrouter:<model>`
- **Endpoint:** `POST {base_url}/chat/completions` (default base `https://openrouter.ai/api/v1`).
- **Auth:** `OPENROUTER_API_KEY` as Bearer token; include `x-title: Think and Do`.
- **Payload options:** Request `stream: true`, `stream_options: { include_usage: true }`, `reasoning: { enabled: false }` (for low control-loop latency), `usage: { include: true }`.
- **Coordinate space:** Derived from model ID (`norm1000` for Gemini / Gemma 4 / Qwen3-VL; `pixels` otherwise).
- **Timeouts:** connect `10 s`, read `60 s`, write `30 s`.

### 4.8 Local OpenAI-Compatible — `ollama:<model>`, `lmstudio:<model>`, `openai-compatible:<model>`
- **Default endpoints:**
  - `ollama:` → `http://127.0.0.1:11434/v1/chat/completions`
  - `lmstudio:` → `http://127.0.0.1:1234/v1/chat/completions`
  - `openai-compatible:` → user-configured `base_urls.openai-compatible` (validated by `https://` or loopback rule).
- **Auth:** Optional API key for `openai-compatible` (`OPENAI_COMPATIBLE_API_KEY`); none required for loopback Ollama/LM Studio. Always set `trust_env=False` (bypass HTTP proxies) for loopback URLs.
- **Ollama thinking toggle:** Disable thinking by default (`think: false`, `reasoning_effort: "none"`) so vision models emit commands immediately; allow opt-in via `[ollama] think = true` or a list of model names in `config.toml`.
- **Image passing:** `image_url` content parts with `data:image/jpeg;base64,...`.
- **Coordinate space:** Derived from model ID (`norm1000` for Gemini / Gemma 4 / Qwen3-VL; `pixels` otherwise).
- **Timeouts:** connect `10 s`, read `60 s`, write `30 s`.

### 4.9 Test Double — `fake:<scenario>`
- Deterministic scripted replies for unit tests, CI, and offline demos. Sends no network traffic and invokes no subprocesses. Never selectable as a silent fallback for a broken real provider.

## 5. Health Check & `doctor --ping`

1. **`doctor` (no network tokens spent):**
   - Check Wayland session (`WAYLAND_DISPLAY`, `XDG_CURRENT_DESKTOP`).
   - Probe compositor globals (`wl_seat`, `zwlr_virtual_pointer_manager_v1`, `zwp_virtual_keyboard_manager_v1`).
   - Check installed portal backend interfaces (`ScreenCast`, `GlobalShortcuts`, optional `RemoteDesktop`).
   - Check `pipewire`, `pw-record`, and `superwhisper` binaries.
   - Check Hyprland IPC connectivity and verify `think-and-do-stop` global bind in `hyprctl binds`.
   - Check runtime dir permissions (`0700`) and host binary presence.
   - Check configured provider:
     - Unconfigured → report setup command.
     - API-key vendor → report **only** whether the env var is set (never print value or prefix).
     - CLI vendor → run status check concurrently (5 s deadline each) and report category (`signed_in`, `signed_out`, `missing`, `timed_out`).
     - Local vendor → `GET {base_url}/models` (500 ms timeout, no proxy) and report reachability + model count.
2. **`doctor --ping`:**
   - Sends one minimal text-only request (no screenshot, `max_tokens: 20`) asking for the single word `ok`.
   - Prints: pass/fail, time-to-first-token (ms), total latency (ms), short reply snippet (max 20 chars), or exact classified failure (`provider_quota_exceeded`, `provider_auth_failed`, `provider_model_not_found`, etc.).
   - Returns exit code `0` on success, `1` if the selected provider failed or is unconfigured.
