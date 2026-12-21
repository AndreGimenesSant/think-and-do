#!/usr/bin/env bash
# Installer & setup wizard for Think and Do on Omarchy Linux (Hyprland + Wayland).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MANIFEST_FILE="${REPO_DIR}/plugin/omarchy/manifest.json"
DEFAULT_PLUGIN_ID="andregimenessant.think-and-do"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
SYSTEMD_DIR="${HOME}/.config/systemd/user"
CONFIG_DIR="${HOME}/.config/think-and-do"
STATE_DIR="${HOME}/.local/state/think-and-do"
CONFIG_FILE="${CONFIG_DIR}/config.toml"
ENV_FILE="${CONFIG_DIR}/env"
BINDINGS_FILE="${HOME}/.config/hypr/bindings.lua"
SERVICE_NAME="think-and-do-brain.service"

read_plugin_id() {
  if [ -f "${MANIFEST_FILE}" ] && command -v python3 >/dev/null 2>&1; then
    local parsed=""
    parsed="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("id",""))' "${MANIFEST_FILE}" 2>/dev/null || true)"
    if [ -n "${parsed}" ]; then
      printf '%s' "${parsed}"
      return 0
    fi
  fi
  printf '%s' "${DEFAULT_PLUGIN_ID}"
}

PLUGIN_ID="$(read_plugin_id)"
PLUGIN_DIR="${HOME}/.config/omarchy/plugins/${PLUGIN_ID}"

CLEAN_BUILD=0
CONFIGURE_ONLY=0
NON_INTERACTIVE=0

for arg in "$@"; do
  case "$arg" in
    --clean-build) CLEAN_BUILD=1 ;;
    --configure-only|--reconfigure) CONFIGURE_ONLY=1 ;;
    --non-interactive|--yes|-y) NON_INTERACTIVE=1 ;;
    -h|--help)
      cat <<EOF
Usage: $0 [OPTIONS]

Options:
  --clean-build       Remove crates/think-and-do-linux/target after installing the binary.
  --configure-only    Re-run only the AI brain & language setup wizard and restart the service.
  --non-interactive   Skip interactive prompts (keep existing config or auto-detect CLI).
  -h, --help          Show this help message.
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $arg (use --help for usage)" >&2
      exit 2
      ;;
  esac
done

if [ ! -t 0 ]; then
  NON_INTERACTIVE=1
fi

# Include standard Omarchy/Linux user tool directories so mise/npm/bun/cargo CLIs are detected.
export PATH="${HOME}/.local/bin:${HOME}/.local/share/mise/shims:${HOME}/.npm-global/bin:${HOME}/.bun/bin:${HOME}/.cargo/bin:${PATH}"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
bold()  { printf '\033[1m%s\033[0m\n' "$*"; }
green() { printf '\033[1;32m%s\033[0m\n' "$*"; }
amber() { printf '\033[1;33m%s\033[0m\n' "$*"; }
red()   { printf '\033[1;31m%s\033[0m\n' "$*" >&2; }

prompt_yes_no() {
  local prompt="$1"
  local default="${2:-Y}"
  local hint="Y/n"
  [ "$default" = "N" ] && hint="y/N"
  local reply=""
  read -r -p "${prompt} [${hint}]: " reply
  reply="${reply:-$default}"
  [[ "$reply" =~ ^[YySs]$ ]]
}

prompt_required() {
  local prompt="$1"
  local reply=""
  local tries=0
  while [ "${tries}" -lt 3 ]; do
    read -r -p "${prompt}: " reply
    reply="${reply#"${reply%%[![:space:]]*}"}"
    reply="${reply%"${reply##*[![:space:]]}"}"
    if [ -n "${reply}" ]; then
      printf '%s' "${reply}"
      return 0
    fi
    tries=$((tries + 1))
    amber "    A value is required (attempt ${tries}/3)."
  done
  return 1
}

validate_local_or_https_url() {
  local raw="$1"
  if command -v python3 >/dev/null 2>&1; then
    python3 - "${raw}" <<'PY'
import ipaddress
import sys
from urllib.parse import urlparse

raw = sys.argv[1].strip()
parsed = urlparse(raw)
if parsed.username or parsed.password:
    sys.exit(1)
if parsed.scheme == "https":
    sys.exit(0 if parsed.hostname else 1)
if parsed.scheme == "http":
    host = (parsed.hostname or "").lower()
    if host == "localhost":
        sys.exit(0)
    try:
        sys.exit(0 if ipaddress.ip_address(host).is_loopback else 1)
    except ValueError:
        sys.exit(1)
sys.exit(1)
PY
    return $?
  fi
  case "${raw}" in
    https://*|http://127.0.0.1*|http://localhost*|http://\[::1\]*) return 0 ;;
    *) return 1 ;;
  esac
}

save_env_var() {
  local key="$1"
  local val="$2"
  # Strip any CR/LF so systemd EnvironmentFile stays valid.
  val="${val//$'\r'/}"
  val="${val//$'\n'/}"
  mkdir -p -m 700 "${CONFIG_DIR}"
  chmod 700 "${CONFIG_DIR}"
  touch "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  local tmp="${ENV_FILE}.tmp.$$"
  grep -v "^${key}=" "${ENV_FILE}" > "${tmp}" 2>/dev/null || true
  printf '%s=%s\n' "${key}" "${val}" >> "${tmp}"
  chmod 600 "${tmp}"
  mv "${tmp}" "${ENV_FILE}"
}

has_saved_env_var() {
  local key="$1"
  if [ -n "${!key:-}" ]; then
    return 0
  fi
  [ -f "${ENV_FILE}" ] && grep -q "^${key}=.\+" "${ENV_FILE}" 2>/dev/null
}

cli_badge() {
  local bin="$1"
  shift
  if ! command -v "$bin" >/dev/null 2>&1; then
    printf '[not installed]'
    return
  fi
  if [ "$#" -gt 0 ] && command -v timeout >/dev/null 2>&1; then
    if timeout 5 "$bin" "$@" >/dev/null 2>&1; then
      printf '[detected & signed in]'
      return
    fi
    printf '[detected - login needed]'
    return
  fi
  printf '[detected]'
}

claude_badge() {
  if ! command -v claude >/dev/null 2>&1; then
    printf '[not installed]'
    return
  fi
  if command -v timeout >/dev/null 2>&1; then
    local out=""
    out="$(timeout 5 claude auth status 2>/dev/null || true)"
    if printf '%s' "$out" | grep -q '"loggedIn"[[:space:]]*:[[:space:]]*true'; then
      printf '[detected & signed in]'
      return
    fi
    printf '[detected - login needed]'
    return
  fi
  printf '[detected]'
}

# ---------------------------------------------------------------------------
# 1. Smart system dependency installer (only installs what is missing)
# ---------------------------------------------------------------------------
install_missing_deps() {
  local missing_pkgs=()
  local missing_desc=()

  if ! command -v python3 >/dev/null 2>&1; then
    missing_pkgs+=("python")
    missing_desc+=("python3")
  fi
  if ! command -v cargo >/dev/null 2>&1 || ! command -v rustc >/dev/null 2>&1; then
    missing_pkgs+=("rust")
    missing_desc+=("rust/cargo")
  fi
  if ! command -v clang >/dev/null 2>&1; then
    missing_pkgs+=("clang")
    missing_desc+=("clang")
  fi
  if ! command -v pkg-config >/dev/null 2>&1; then
    missing_pkgs+=("pkgconf")
    missing_desc+=("pkg-config")
  fi
  if ! command -v cc >/dev/null 2>&1; then
    missing_pkgs+=("gcc")
    missing_desc+=("gcc")
  fi
  if [ ! -f /usr/include/pipewire-0.3/pipewire/pipewire.h ]; then
    missing_pkgs+=("libpipewire")
    missing_desc+=("libpipewire headers")
  fi
  if ! command -v pw-record >/dev/null 2>&1; then
    missing_pkgs+=("pipewire" "pipewire-audio")
    missing_desc+=("pipewire/pw-record")
  fi
  if ! command -v grim >/dev/null 2>&1; then
    missing_pkgs+=("grim")
    missing_desc+=("grim (zero-picker Hyprland capture)")
  fi

  if [ "${#missing_pkgs[@]}" -eq 0 ]; then
    green "✓ All required system dependencies are already installed."
    return 0
  fi

  amber "==> Missing system dependencies: ${missing_desc[*]}"
  echo "    Arch packages to install: ${missing_pkgs[*]}"
  echo "    Note: Superwhisper, agy, claude, codex, and ollama are optional and not auto-installed."

  if ! command -v pacman >/dev/null 2>&1; then
    red "ERROR: pacman not found. Please install: ${missing_desc[*]}"
    exit 1
  fi

  if [ "${NON_INTERACTIVE}" -eq 1 ]; then
    sudo pacman -S --needed --noconfirm "${missing_pkgs[@]}"
  else
    if prompt_yes_no "Install missing packages automatically with pacman?" "Y"; then
      sudo pacman -S --needed "${missing_pkgs[@]}"
    else
      red "ERROR: Cannot continue without required dependencies: ${missing_pkgs[*]}"
      exit 1
    fi
  fi
}

# ---------------------------------------------------------------------------
# 2. Interactive AI Brain & Language Setup Wizard (no default model)
# ---------------------------------------------------------------------------
write_config() {
  local provider="$1"
  local lang="$2"
  local custom_base_url="${3:-}"
  local stt_backend="superwhisper"
  if ! command -v superwhisper >/dev/null 2>&1; then
    stt_backend="none"
  fi
  mkdir -p -m 700 "${CONFIG_DIR}"
  chmod 700 "${CONFIG_DIR}"

  local custom_url_line="# openai-compatible = \"https://...\""
  if [ -n "${custom_base_url}" ]; then
    custom_url_line="openai-compatible = \"${custom_base_url}\""
  fi

  cat > "${CONFIG_FILE}" <<EOF
# ~/.config/think-and-do/config.toml (mode 0600)
# No default model is hardcoded; re-run \`think-and-do setup\` or \`install.sh --configure-only\`.
provider = "${provider}"
language = "${lang}"
coord_space = "auto"
frames_per_turn = 1
max_frame_width = 1152
jpeg_quality = 65
app_response_timeout_s = 1.8

[loop]
max_turns_drive = 12
max_turns_readonly = 6
max_seconds_drive = 120
max_seconds_readonly = 90
max_new_tabs = 1
verify_typing = false
max_type_retries = 2
max_identical_turns = 2
max_tokens = 600

[safety]
drive_allowed = true
confirmations = false
confirm_close_quit = true
takeover_threshold_px = 48

[voice]
stt_backend = "${stt_backend}"
max_seconds = 20
pause_ms = 1200
handsfree_wake_word = true
wake_words = ["hey do", "think and do", "think"]
handsfree_followup_s = 45

[providers]
codex_bin = ""
reasoning_effort = ""

[providers.base_urls]
ollama = "http://127.0.0.1:11434/v1"
lmstudio = "http://127.0.0.1:1234/v1"
${custom_url_line}

[providers.ollama]
think = false
EOF
  chmod 600 "${CONFIG_FILE}"
  green "✓ Saved configuration to ${CONFIG_FILE} (provider=${provider:-<unconfigured>}, language=${lang})"
}

configure_api_key_prompt() {
  local env_var="$1"
  local label="$2"
  local key_input=""
  if has_saved_env_var "${env_var}"; then
    echo "    ${env_var} is already configured (press Enter to keep existing key)."
  fi
  read -r -s -p "    Paste your ${label} (${env_var}): " key_input
  echo ""
  if [ -n "${key_input}" ]; then
    save_env_var "${env_var}" "${key_input}"
    green "✓ Saved ${env_var} securely in ${ENV_FILE} (chmod 600)"
  elif ! has_saved_env_var "${env_var}"; then
    amber "⚠ No key entered yet. Add '${env_var}=...' to ${ENV_FILE} later and restart ${SERVICE_NAME}."
  fi
}

run_setup_wizard() {
  local default_lang="en-US"
  if [[ "${LANG:-}" == pt* ]]; then
    default_lang="pt-BR"
  fi

  # Non-interactive path: keep existing config, or detect local CLI without inventing a paid model.
  if [ "${NON_INTERACTIVE}" -eq 1 ]; then
    if [ -f "${CONFIG_FILE}" ] && [ "${CONFIGURE_ONLY}" -eq 0 ]; then
      green "✓ Keeping existing configuration at ${CONFIG_FILE}"
      return 0
    fi
    local auto_provider=""
    if command -v agy >/dev/null 2>&1; then
      auto_provider="agy:"
    elif command -v codex >/dev/null 2>&1; then
      auto_provider="codex:"
    elif command -v claude >/dev/null 2>&1; then
      auto_provider="claude-cli:"
    fi
    write_config "${auto_provider}" "${default_lang}"
    if [ -z "${auto_provider}" ]; then
      amber "⚠ No AI provider CLI was detected, so provider was left empty (\"\")."
      echo "    Configure your model with: ${REPO_DIR}/scripts/omarchy/install.sh --configure-only"
      echo "    or edit ${CONFIG_FILE} and add API keys to ${ENV_FILE} (chmod 600)."
    fi
    return 0
  fi

  # If config already exists during normal install, ask before overwriting.
  if [ -f "${CONFIG_FILE}" ] && [ "${CONFIGURE_ONLY}" -eq 0 ]; then
    local existing_provider=""
    existing_provider="$(grep -E '^[[:space:]]*provider[[:space:]]*=' "${CONFIG_FILE}" 2>/dev/null | head -n 1 || true)"
    echo ""
    bold "==> Existing configuration found (${CONFIG_FILE})"
    [ -n "${existing_provider}" ] && echo "    ${existing_provider}"
    if prompt_yes_no "Keep your current AI brain configuration?" "Y"; then
      return 0
    fi
  fi

  local agy_status codex_status claude_status ollama_status
  agy_status="$(cli_badge agy login --status)"
  codex_status="$(cli_badge codex login status)"
  claude_status="$(claude_badge)"
  ollama_status="$(cli_badge ollama)"

  echo ""
  bold "============================================================"
  bold "  Think and Do — AI Brain Setup (No Default Model)"
  bold "============================================================"
  echo "Choose which AI model powers your desktop copilot:"
  echo ""
  echo "  --- Subscription CLIs (no API key needed) ---"
  echo "  1) Google Antigravity CLI  (agy:<model>)         ${agy_status}"
  echo "  2) Claude Code CLI         (claude-cli:<model>)  ${claude_status}"
  echo "  3) Codex CLI (optional)    (codex:<model>)       ${codex_status}"
  echo ""
  echo "  --- Direct API Keys (saved in chmod 600 ~/.config/think-and-do/env) ---"
  echo "  4) Google Gemini API       (gemini:<model>)      [GEMINI_API_KEY]"
  echo "  5) OpenAI API              (openai:<model>)      [OPENAI_API_KEY]"
  echo "  6) Anthropic API           (anthropic:<model>)   [ANTHROPIC_API_KEY]"
  echo "  7) OpenRouter API          (openrouter:<model>)  [OPENROUTER_API_KEY]"
  echo ""
  echo "  --- Local / Custom OpenAI-Compatible Server ---"
  echo "  8) Local Server            (Ollama / LM Studio / custom URL) ${ollama_status}"
  echo ""

  local choice=""
  local tries=0
  while [ "${tries}" -lt 3 ]; do
    read -r -p "Select provider [1-8]: " choice
    case "${choice}" in
      1|2|3|4|5|6|7|8) break ;;
      *)
        tries=$((tries + 1))
        amber "    Invalid selection '${choice}'. Please enter a number from 1 to 8 (${tries}/3)."
        choice=""
        ;;
    esac
  done
  if [ -z "${choice}" ]; then
    red "ERROR: No valid provider selection entered. Aborting without modifying ${CONFIG_FILE}."
    exit 1
  fi

  local selected_provider=""
  local custom_base_url=""

  case "${choice}" in
    1)
      echo "    Leave blank to use your Antigravity CLI's own active model, or enter an exact ID from 'agy models'."
      if command -v agy >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1; then
        timeout 4 agy models 2>/dev/null | head -n 20 | sed 's/^/      /' || true
      fi
      local m=""
      read -r -p "    Antigravity model [leave blank for CLI default]: " m
      selected_provider="agy:${m}"
      if ! command -v agy >/dev/null 2>&1; then
        amber "    Note: 'agy' CLI not found yet. Install it and run 'agy login'."
      elif [[ "${agy_status}" == *"login needed"* ]]; then
        if prompt_yes_no "    Antigravity CLI is installed but not signed in. Run 'agy login' now?" "Y"; then
          agy login || true
        fi
      fi
      ;;
    2)
      echo "    Enter a Claude model alias/ID or leave blank for the CLI's own setting."
      local m=""
      read -r -p "    Claude Code model (e.g. opus, sonnet, haiku, or leave blank for CLI default): " m
      selected_provider="claude-cli:${m}"
      if ! command -v claude >/dev/null 2>&1; then
        amber "    Note: 'claude' CLI not found yet. Install Claude Code CLI and run 'claude auth login'."
      elif [[ "${claude_status}" == *"login needed"* ]]; then
        if prompt_yes_no "    Claude Code CLI is installed but not signed in. Run 'claude auth login' now?" "Y"; then
          claude auth login || true
        fi
      fi
      ;;
    3)
      echo "    Enter a Codex model ID or leave blank for the CLI's own setting."
      local m=""
      read -r -p "    Codex model [leave blank for CLI default]: " m
      selected_provider="codex:${m}"
      if ! command -v codex >/dev/null 2>&1; then
        amber "    Note: 'codex' CLI not found yet. Install Codex CLI and run 'codex login'."
      elif [[ "${codex_status}" == *"login needed"* ]]; then
        if prompt_yes_no "    Codex CLI is installed but not signed in. Run 'codex login' now?" "Y"; then
          codex login || true
        fi
      fi
      ;;
    4)
      local m=""
      m="$(prompt_required "    Enter exact Gemini model ID")" || {
        red "ERROR: Model ID is required for Gemini API."
        exit 1
      }
      selected_provider="gemini:${m}"
      configure_api_key_prompt "GEMINI_API_KEY" "Google Gemini API key"
      ;;
    5)
      local m=""
      m="$(prompt_required "    Enter exact OpenAI model ID")" || {
        red "ERROR: Model ID is required for OpenAI API."
        exit 1
      }
      selected_provider="openai:${m}"
      configure_api_key_prompt "OPENAI_API_KEY" "OpenAI API key"
      ;;
    6)
      local m=""
      m="$(prompt_required "    Enter exact Anthropic model ID")" || {
        red "ERROR: Model ID is required for Anthropic API."
        exit 1
      }
      selected_provider="anthropic:${m}"
      configure_api_key_prompt "ANTHROPIC_API_KEY" "Anthropic API key"
      ;;
    7)
      local m=""
      m="$(prompt_required "    Enter exact OpenRouter model ID")" || {
        red "ERROR: Model ID is required for OpenRouter API."
        exit 1
      }
      selected_provider="openrouter:${m}"
      configure_api_key_prompt "OPENROUTER_API_KEY" "OpenRouter API key"
      ;;
    8)
      echo "    1) Ollama    (http://127.0.0.1:11434/v1)"
      echo "    2) LM Studio (http://127.0.0.1:1234/v1)"
      echo "    3) Custom loopback or HTTPS OpenAI-compatible URL"
      local local_choice=""
      local ltries=0
      while [ "${ltries}" -lt 3 ]; do
        read -r -p "    Select local server [1-3]: " local_choice
        case "${local_choice}" in
          1|2|3) break ;;
          *)
            ltries=$((ltries + 1))
            amber "    Invalid selection '${local_choice}'. Enter 1, 2, or 3 (${ltries}/3)."
            local_choice=""
            ;;
        esac
      done
      if [ -z "${local_choice}" ]; then
        red "ERROR: No valid local server choice entered."
        exit 1
      fi
      if [ "${local_choice}" = "1" ]; then
        if command -v ollama >/dev/null 2>&1; then
          echo "    Installed Ollama models:"
          ollama list 2>/dev/null | head -n 15 | sed 's/^/      /' || true
        fi
        local m=""
        m="$(prompt_required "    Enter Ollama vision model name")" || {
          red "ERROR: Vision model name is required."
          exit 1
        }
        selected_provider="ollama:${m}"
      elif [ "${local_choice}" = "2" ]; then
        local m=""
        m="$(prompt_required "    Enter LM Studio vision model name")" || {
          red "ERROR: Vision model name is required."
          exit 1
        }
        selected_provider="lmstudio:${m}"
      else
        local url=""
        local utries=0
        while [ "${utries}" -lt 3 ]; do
          read -r -p "    Enter loopback http:// or https:// base URL (no credentials): " url
          if validate_local_or_https_url "${url}"; then
            break
          fi
          utries=$((utries + 1))
          amber "    URL must use https:// or loopback http:// (127.0.0.1/localhost/[::1]) with no embedded credentials (${utries}/3)."
          url=""
        done
        if [ -z "${url}" ]; then
          red "ERROR: No valid custom URL entered."
          exit 1
        fi
        custom_base_url="${url}"
        local m=""
        m="$(prompt_required "    Enter vision model name for custom server")" || {
          red "ERROR: Vision model name is required."
          exit 1
        }
        selected_provider="openai-compatible:${m}"
      fi
      ;;
  esac

  echo ""
  local default_lang_idx="1"
  [ "${default_lang}" = "pt-BR" ] && default_lang_idx="2"
  echo "  Interface & voice language:"
  echo "    1) English (en-US)"
  echo "    2) Português (pt-BR)"
  local lang_choice=""
  read -r -p "  Select language [1-2] (default ${default_lang_idx}): " lang_choice
  lang_choice="${lang_choice:-$default_lang_idx}"
  local selected_lang="en-US"
  [ "${lang_choice}" = "2" ] && selected_lang="pt-BR"

  write_config "${selected_provider}" "${selected_lang}" "${custom_base_url}"
}

# ---------------------------------------------------------------------------
# 3. Install hardened Unix-socket systemd user unit (no TCP ports)
# ---------------------------------------------------------------------------
install_systemd_service() {
  mkdir -p -m 700 "${STATE_DIR}"
  chmod 700 "${STATE_DIR}"
  mkdir -p "${SYSTEMD_DIR}"
  cat > "${SYSTEMD_DIR}/${SERVICE_NAME}" <<EOF
[Unit]
Description=Think and Do AI Brain Engine (local Unix socket)
After=graphical-session.target network-online.target

[Service]
Type=simple
WorkingDirectory=%h/.local/state/think-and-do
EnvironmentFile=-%h/.config/think-and-do/env
Environment="PATH=%h/.local/bin:%h/.local/share/mise/shims:%h/.npm-global/bin:%h/.bun/bin:%h/.cargo/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=%h/.local/bin/think-and-do serve
UMask=0077
NoNewPrivileges=true
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

  systemctl --user daemon-reload
  systemctl --user enable "${SERVICE_NAME}" >/dev/null 2>&1 || true
  systemctl --user restart "${SERVICE_NAME}"
  green "✓ Started ${SERVICE_NAME} (think-and-do serve over private Unix socket)"
}

# ---------------------------------------------------------------------------
# 4. Safe Hyprland bindings.lua update with backup + rollback validation
# ---------------------------------------------------------------------------
install_hyprland_bindings() {
  if [ ! -f "${BINDINGS_FILE}" ]; then
    return 0
  fi

  local need_stop=0
  local need_voice=0
  if ! grep -q "io.thinkanddo.app:think-and-do-stop" "${BINDINGS_FILE}"; then
    need_stop=1
  fi
  if ! grep -q "think-and-do-voice toggle" "${BINDINGS_FILE}"; then
    need_voice=1
  fi
  if [ "${need_stop}" -eq 0 ] && [ "${need_voice}" -eq 0 ]; then
    return 0
  fi

  local backup_dir=""
  if [ -n "${XDG_RUNTIME_DIR:-}" ]; then
    backup_dir="${XDG_RUNTIME_DIR}/think-and-do"
  else
    backup_dir="${STATE_DIR}/backups"
  fi
  mkdir -p -m 700 "${backup_dir}"
  chmod 700 "${backup_dir}"
  local backup_file="${backup_dir}/bindings.lua.bak.$(date +%Y%m%d%H%M%S).$$"
  cp -p "${BINDINGS_FILE}" "${backup_file}"
  chmod 600 "${backup_file}"

  if [ "${need_stop}" -eq 1 ]; then
    cat >> "${BINDINGS_FILE}" <<EOF

-- Emergency stop shortcut for Think and Do (GlobalShortcuts portal).
hl.bind("SUPER + SHIFT + Escape", hl.dsp.global("io.thinkanddo.app:think-and-do-stop"), { description = "Stop Think and Do" })
EOF
  fi
  if [ "${need_voice}" -eq 1 ]; then
    cat >> "${BINDINGS_FILE}" <<EOF

-- Push-to-talk voice toggle for Think and Do (optional; requires Superwhisper).
o.bind("SUPER + SHIFT + V", "Think and Do: Talk", "${BIN_DIR}/think-and-do-voice toggle")
EOF
  fi

  local validation_err=""
  if command -v luac >/dev/null 2>&1; then
    if ! validation_err="$(luac -p "${BINDINGS_FILE}" 2>&1)"; then
      cp -p "${backup_file}" "${BINDINGS_FILE}"
      rm -f "${backup_file}"
      if command -v hyprctl >/dev/null 2>&1; then
        hyprctl reload >/dev/null 2>&1 || true
      fi
      red "ERROR: luac syntax check failed on ${BINDINGS_FILE}; restored backup."
      red "       ${validation_err}"
      exit 1
    fi
  fi

  if command -v hyprctl >/dev/null 2>&1; then
    hyprctl reload >/dev/null 2>&1 || true
    local cfg_errors=""
    cfg_errors="$(hyprctl configerrors 2>&1 || true)"
    cfg_errors="$(printf '%s' "${cfg_errors}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
    if [ -n "${cfg_errors}" ] && [ "${cfg_errors}" != "ok" ]; then
      cp -p "${backup_file}" "${BINDINGS_FILE}"
      hyprctl reload >/dev/null 2>&1 || true
      rm -f "${backup_file}"
      red "ERROR: hyprctl configerrors reported problems after editing ${BINDINGS_FILE}; restored backup."
      red "       ${cfg_errors}"
      exit 1
    fi
  fi

  rm -f "${backup_file}"
  green "✓ Updated Hyprland keybindings safely (${BINDINGS_FILE})"
}

# ---------------------------------------------------------------------------
# 5. Run doctor check (safe env parser, zero shell eval)
# ---------------------------------------------------------------------------
run_health_check() {
  local cli_bin="${REPO_DIR}/.venv/bin/think-and-do"
  if [ ! -x "${cli_bin}" ]; then
    return 0
  fi
  sleep 1
  echo ""
  bold "==> Verifying your AI brain connection (think-and-do doctor --ping)"
  (
    if [ -f "${ENV_FILE}" ]; then
      while IFS= read -r line || [ -n "${line}" ]; do
        line="${line%$'\r'}"
        [[ -z "${line}" || "${line}" == \#* ]] && continue
        [[ "${line}" == *=* ]] || continue
        local k="${line%%=*}"
        local v="${line#*=}"
        [[ "${k}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
        export "${k}=${v}"
      done < "${ENV_FILE}"
    fi
    "${cli_bin}" doctor --ping || true
  )
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
if [ "${CONFIGURE_ONLY}" -eq 1 ]; then
  bold "==> Think and Do — Reconfigure AI Brain"
  run_setup_wizard
  install_systemd_service
  run_health_check
  exit 0
fi

bold "==> Installing Think and Do from ${REPO_DIR}"

# Step 1: System dependencies (only installs what is missing)
install_missing_deps

# Step 2: Python brain virtualenv
bold "==> Setting up Python brain environment (.venv)"
if [ ! -x "${REPO_DIR}/.venv/bin/python" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv "${REPO_DIR}/.venv"
  else
    python3 -m venv "${REPO_DIR}/.venv"
  fi
fi

if command -v uv >/dev/null 2>&1; then
  uv pip install --python "${REPO_DIR}/.venv/bin/python" -e "${REPO_DIR}"
else
  "${REPO_DIR}/.venv/bin/pip" install -e "${REPO_DIR}"
fi

# Step 3: Build single Wayland-only Rust host crate (memory-safe -j2)
bold "==> Building think-and-do-linux (grim zero-picker + Wayland virtual input + PipeWire fallback, -j2)"
cargo build \
  --manifest-path "${REPO_DIR}/crates/think-and-do-linux/Cargo.toml" \
  --release \
  -j2

mkdir -p "${BIN_DIR}" "${APP_DIR}" "${SYSTEMD_DIR}" "${PLUGIN_DIR}"
mkdir -p -m 700 "${CONFIG_DIR}" "${STATE_DIR}"

install -m 755 "${REPO_DIR}/crates/think-and-do-linux/target/release/think-and-do-linux" "${BIN_DIR}/think-and-do-linux"
install -m 755 "${REPO_DIR}/scripts/omarchy/think-and-do-voice" "${BIN_DIR}/think-and-do-voice"
ln -sfn "${REPO_DIR}/.venv/bin/think-and-do" "${BIN_DIR}/think-and-do"

if [ "${CLEAN_BUILD}" -eq 1 ]; then
  echo "==> Cleaning Rust build cache (crates/think-and-do-linux/target)"
  rm -rf "${REPO_DIR}/crates/think-and-do-linux/target"
fi

# Step 4: Desktop entry for xdg-desktop-portal-hyprland GlobalShortcuts registration
cat > "${APP_DIR}/io.thinkanddo.app.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Think and Do
Comment=Real-time AI desktop copilot with Drive, Guide, and Answer modes for Omarchy Linux
Exec=${BIN_DIR}/think-and-do-linux --daemon --mode drive --allow-drive
Terminal=false
NoDisplay=true
Categories=Utility;
EOF

# Step 5: Interactive AI brain & language setup
run_setup_wizard

# Step 6: Install Omarchy Quickshell bar plugin
bold "==> Installing Omarchy shell plugin (${PLUGIN_ID})"
install -m 644 "${REPO_DIR}/plugin/omarchy/manifest.json" "${PLUGIN_DIR}/manifest.json"
install -m 644 "${REPO_DIR}/plugin/omarchy/BarWidget.qml" "${PLUGIN_DIR}/BarWidget.qml"

# Step 7: Add Hyprland keybindings safely with backup + rollback validation
install_hyprland_bindings

# Step 8: Start hardened Unix-socket systemd brain service & reload Omarchy shell
install_systemd_service

if command -v omarchy >/dev/null 2>&1; then
  omarchy plugin enable "${PLUGIN_ID}" right >/dev/null 2>&1 || true
fi
if command -v omarchy-restart-shell >/dev/null 2>&1; then
  omarchy-restart-shell >/dev/null 2>&1 || true
fi

# Step 9: Live verification
run_health_check

echo ""
green "Done! Think and Do is installed and ready."
echo "  - Click the orb in your Omarchy top bar for Drive, Guide, or Answer mode."
echo "  - Emergency stop: move your mouse (>48 px) in Drive mode or press Super + Shift + Esc."
echo "  - Push-to-talk (optional, requires Superwhisper): Super + Shift + V."
echo "  - Change AI brain anytime: ${REPO_DIR}/scripts/omarchy/install.sh --configure-only"
echo "  - Brain service: systemctl --user status ${SERVICE_NAME}"
echo "  - Config: ${CONFIG_FILE}"
echo "  - Disk tip: re-run with --clean-build to remove crates/think-and-do-linux/target."
