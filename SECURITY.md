# Security Policy

## Supported Versions

Think and Do is currently in active development for **Omarchy Linux** (Arch + Hyprland + Wayland):

| Version | Supported |
| :--- | :--- |
| `0.1.x` | Yes |

## Security Architecture

Think and Do is built with local-first, fail-closed defaults:

- **Local Unix sockets only (`tad.ipc/1`):** The Python engine (`brain.sock`) and Rust host (`control.sock`) communicate exclusively over Unix domain sockets inside `$XDG_RUNTIME_DIR/think-and-do/` (`0700` directory, `0600` files and sockets). Connections verify peer UID via `SO_PEERCRED`. No TCP port is ever opened.
- **No default AI model or silent credential fallback:** `provider` defaults to `""`. API keys live only in `~/.config/think-and-do/env` (`0600` inside a `0700` directory) and are never echoed to stdout, stderr, or logs.
- **Redaction before truncation:** Error strings and logs scrub API keys, bearer tokens, proxy credentials, opaque secret-like tokens, and query strings before truncating and writing to rotated `1 MiB` logs (`0600`).
- **Ephemeral screenshots:** Temporary frames written for CLI providers live in `$XDG_RUNTIME_DIR/think-and-do/ephemeral-frames/` (`0700`), are deleted immediately after each turn, and are swept on engine startup.
- **Layered safety policy in Drive mode:**
  - Hard-deny command rules with obfuscation normalization and rolling `typed_line` buffer inspection.
  - Mandatory confirmation for `Ctrl+W`, `Ctrl+Q`, and `Alt+F4` (`confirm_close_quit = true`).
  - Hardware emergency stop via `xdg-desktop-portal-hyprland` `GlobalShortcuts` (`Super + Shift + Escape`) plus `48 px` physical mouse-move takeover interrupt.
  - Strict read-only enforcement in `guide` and `answer` modes: the host daemon rejects any `action_batch` outright.
  - Self-launch guard blocking agent invocations targeting Think and Do itself or privileged shells.
- **URL and transport hygiene:** Custom OpenAI-compatible `base_urls` must use `https://` or loopback `http://` (`127.0.0.1`, `localhost`, `[::1]`) with zero embedded `user:pass@` credentials.
- **No rich-text injection:** Every dynamic text field in the Quickshell overlay sets `textFormat: Text.PlainText`.

## Reporting a Vulnerability

Please do **not** report security issues in public GitHub issues or pull requests.

1. Open a private report using GitHub **Private Vulnerability Reporting** (**Security → Report a vulnerability**) on this repository.
2. Include the affected component (`think-and-do`, `think-and-do-linux`, `think-and-do-voice`, or `plugin/omarchy`), minimal reproduction steps, and impact.
3. Scrub any API keys, emails, local usernames, IP addresses, or screenshots before attaching logs.

We aim to acknowledge reports within **72 hours** and coordinate remediation before any public disclosure.
