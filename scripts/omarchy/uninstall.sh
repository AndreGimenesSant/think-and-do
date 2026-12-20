#!/usr/bin/env bash
# Clean uninstaller for Think and Do on Omarchy Linux (preserves user config and git repo).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MANIFEST_FILE="${REPO_DIR}/plugin/omarchy/manifest.json"
DEFAULT_PLUGIN_ID="andregimenessant.think-and-do"
BIN_DIR="${HOME}/.local/bin"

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

echo "==> Stopping Think and Do voice workers and host daemon"
if [ -x "${BIN_DIR}/think-and-do-voice" ]; then
  "${BIN_DIR}/think-and-do-voice" handsfree-stop >/dev/null 2>&1 || true
  "${BIN_DIR}/think-and-do-voice" queue-clear >/dev/null 2>&1 || true
fi
if [ -x "${BIN_DIR}/think-and-do-linux" ]; then
  "${BIN_DIR}/think-and-do-linux" --quit >/dev/null 2>&1 || true
fi
systemctl --user disable --now think-and-do-brain.service >/dev/null 2>&1 || true

if command -v omarchy >/dev/null 2>&1; then
  omarchy plugin disable "${PLUGIN_ID}" >/dev/null 2>&1 || true
fi

rm -f \
  "${HOME}/.config/systemd/user/think-and-do-brain.service" \
  "${HOME}/.local/share/applications/io.thinkanddo.app.desktop" \
  "${BIN_DIR}/think-and-do" \
  "${BIN_DIR}/think-and-do-linux" \
  "${BIN_DIR}/think-and-do-voice"

rm -rf "${HOME}/.config/omarchy/plugins/${PLUGIN_ID}"

systemctl --user daemon-reload >/dev/null 2>&1 || true
if command -v omarchy-restart-shell >/dev/null 2>&1; then
  omarchy-restart-shell >/dev/null 2>&1 || true
fi

echo "Done! Removed binaries, service, desktop entry, and Omarchy plugin (${PLUGIN_ID})."
echo "Preserved for you to review or delete manually:"
echo "  - ~/.config/think-and-do/ (config.toml, env)"
echo "  - ~/.config/hypr/bindings.lua"
echo "  - ~/.local/state/think-and-do/"
echo "  - \$XDG_RUNTIME_DIR/think-and-do/ (ephemeral sockets/logs, cleared on logout)"
echo "  - ${REPO_DIR}"
