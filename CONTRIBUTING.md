# Contributing to Think and Do

Thank you for contributing! Think and Do is an MIT-licensed, Wayland-native desktop copilot for Omarchy Linux.

## Architectural Principles

Please preserve these invariants in every pull request:

1. **Wayland + Omarchy only:** No X11 (`x11rb`) and no AT-SPI dependencies in `crates/think-and-do-linux`.
2. **Local Unix sockets only (`tad.ipc/1`):** No TCP servers, WebSockets, or HTTP listeners for IPC. Keep `$XDG_RUNTIME_DIR/think-and-do/` strictly `0700` with `0600` sockets, state files, and logs.
3. **Zero hardcoded default models:** `provider = ""` is the default on disk. Never hardcode a vendor model ID as a silent fallback in code or scripts.
4. **Hardware-friendly builds:** Pass `-j2` to `cargo` commands so contributors on 8 GiB fanless laptops do not hit OOM during compilation, and clean `crates/think-and-do-linux/target` afterward when disk is tight.
5. **Privacy hygiene:** Never commit personal home paths, usernames, private/CGNAT IP addresses, emails, tokens, logs, or screenshots. Automated tests must use deterministic fakes and mock sockets (never real LLMs or local Whisper transcription).
6. **Clean-room modularity:** Keep functions focused, typed, and well-tested; avoid pulling in unused dependencies.

## Development Setup

```bash
# Python virtualenv & editable install
uv venv .venv || python3 -m venv .venv
uv pip install --python .venv/bin/python -e ".[dev]" || .venv/bin/pip install -e ".[dev]"
```

## Required Checks Before Opening a PR

Run the exact same suite enforced by `.github/workflows/ci.yml`:

```bash
bash -n scripts/omarchy/*.sh
.venv/bin/ruff check src tests
.venv/bin/pytest -q -p no:cacheprovider
cargo test --manifest-path crates/think-and-do-linux/Cargo.toml -j2
rm -rf crates/think-and-do-linux/target   # optional: frees ~2-3 GiB
```

If `qmllint` is installed locally, `tests/test_plugin_and_scripts.py` runs it automatically against `plugin/omarchy/BarWidget.qml`.

## Pull Requests & Licensing

- Keep PRs small and single-purpose with clear commit messages (e.g., `feat(...)`, `fix(...)`, `docs(...)`).
- Include unit or mock-integration tests for behavior changes, especially around `tad.ipc/1` framing, `safety/`, provider error/quota classification, and `think-and-do-voice` barge-in rules.
- By submitting a contribution, you agree that it will be licensed under the repository's [MIT License](LICENSE).
