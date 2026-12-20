# Dropped & Future Features

This document records capabilities intentionally excluded from the clean-room Omarchy rebuild to keep the codebase compact (~10,000–14,000 lines), fast, safe, and easy to maintain.

## 1. Permanently Dropped (Out of Scope)

| Feature | Reason for Dropping |
| :--- | :--- |
| **macOS & Windows support** | Rebuild targets Omarchy Linux (Arch + Hyprland + Wayland) exclusively; removes Cocoa/Quartz/Win32 backends and platform-divergence complexity. |
| **X11 display backend** | Omarchy runs Wayland/Hyprland natively; dropping X11 removes `x11rb`, XTest, XInput2, Composite, and Damage code paths. |
| **TCP WebSocket transport (`127.0.0.1:8765`)** | Replaced by owner-only (`0600`) Unix domain sockets under `$XDG_RUNTIME_DIR/think-and-do/` to eliminate open local ports and browser CSRF/loopback attack surfaces. |
| **`.dmg`, `.msi`, and self-updater** | Updates on Omarchy happen cleanly via `git pull` + `install.sh` (or Arch packaging later), without bundled signing keys or binary auto-downloaders. |
| **Telemetry & analytics** | Zero outbound telemetry or usage reporting; local rotated logs inside RAM-backed `$XDG_RUNTIME_DIR/think-and-do/logs/` suffice for debugging. |
| **External pointer-model relay** | Specialized external pointer server integration adds network/msgpack complexity not needed with modern vision models and `norm1000` grounding. |
| **Benchmark harness** | Removed from the main runtime repo to cut dependencies and code size; optional evaluation scripts can live in a separate repo. |
| **Bundled vendor defaults / hardcoded models** | The repository ships no locked-in default model; users choose their provider and model during setup. |
| **Secondary niche providers** | DeepSeek, Vercel AI Gateway, vLLM-specific aliases, and specialized computer-use wrappers are excluded from the core set (`openai-compatible:` already covers compliant servers). |
| **On-device ONNX STT runtime** | Voice uses Superwhisper CLI (with hard 20 s cap) rather than bundling a second heavy ML runtime on an 8 GiB RAM laptop. |

## 2. Deferred to Future Phases (Candidates)

These features are intentionally deferred beyond v1.0 of the rebuild and may be revisited once F2–F6 pass full acceptance:

| Candidate Feature | Notes / Prerequisites for Re-Evaluation |
| :--- | :--- |
| **Per-app persistent notes** | Short user-authored tips injected only when a matching Hyprland window `class` is active (must sanitize notes against prompt injection and exclude them from logs). |
| **Saved routines / macros** | Replayable named multi-step workflows initiated explicitly by the user (must still enforce confirmations and safety checks on replay). |
| **Window-isolated Private capture mode** | Requires compositor window-picker stream verification plus a strict ownership check; Wayland portals do not expose owning PIDs reliably today. |
| **AT-SPI accessibility Background mode** | Element-tree inspection and background actions without moving the pointer (valuable for forms/accessibility, but adds significant D-Bus complexity and needs careful portal/app sandboxing). |
| **Live / Realtime bidirectional audio-video APIs** | Full-duplex voice+vision WebSocket models; deferred until latency, cost, privacy, and local barge-in guarantees match or beat the local VAD + Superwhisper pipeline. |
| **MCP server exposure** | Allowing external local agents to delegate desktop tasks via MCP; requires an explicit egress allowlist, scoped confirmation policy, and single-actor locking. |
| **Arch / Omarchy AUR packaging (`PKGBUILD`)** | Distributing `think-and-do` and `think-and-do-linux` as reproducible local packages once the CLI and plugin interfaces stabilize. |
| **Region zoom auto-trigger & multi-monitor hotplug** | Automatically refreshing `zxdg_output_v1` layout when external monitors attach/detach mid-session without reconnecting the daemon. |
| **Optional remote STT / LLM host offload** | Offloading longer audio transcription or heavy local vision inference over a private VPN/SSH tunnel to a secondary workstation on the user's LAN (explicit opt-in only). |
| **Interactive setup TUI / Omarchy Settings panel** | Graphical provider/model picker inside the Omarchy shell instead of running `install.sh --configure-only` in a terminal. |
