"""`think-and-do` CLI (`serve`, `doctor`, `setup`, `run`, `status`, `stop`, `version`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from think_and_do import PROTOCOL_NAME, PROTOCOL_VERSION, __version__
from think_and_do.config import ConfigError, load_config
from think_and_do.doctor import format_doctor_json, run_doctor
from think_and_do.protocol import CONTROL_MAX_LINE_BYTES, read_ndjson_line_sync
from think_and_do.providers import key_vendor_for_provider
from think_and_do.runtime import RuntimeDirError, read_json_file, resolve_runtime_dir
from think_and_do.server import BrainServer


def _key_vendor(spec: str) -> str | None:
    """Return vendor name requiring an API key, or `None` for keyless CLI/local providers."""
    info = key_vendor_for_provider(spec)
    return info[0] if info is not None else None


def _send_control(
    runtime_dir: str | None, payload: dict[str, Any], *, timeout_s: float = 10.0
) -> dict[str, Any]:
    root = resolve_runtime_dir(runtime_dir)
    sock_path = root / "control.sock"
    wire = (json.dumps({"v": PROTOCOL_VERSION, **payload}, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_s)
        sock.connect(str(sock_path))
        sock.sendall(wire)
        with sock.makefile("rb") as stream:
            raw = read_ndjson_line_sync(stream, max_bytes=CONTROL_MAX_LINE_BYTES)
    if raw is None:
        raise RuntimeError("control.sock returned empty reply")
    return json.loads(raw.decode("utf-8"))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="think-and-do")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run brain.sock engine daemon")
    serve.add_argument("--config", default=None)
    serve.add_argument("--runtime-dir", default=None)

    doc = sub.add_parser("doctor", help="Inspect session, runtime, and provider health")
    doc.add_argument("--ping", action="store_true")
    doc.add_argument("--json", action="store_true")
    doc.add_argument("--config", default=None)
    doc.add_argument("--runtime-dir", default=None)

    sub.add_parser("setup", help="Launch interactive provider and language wizard")

    run_p = sub.add_parser("run", help="Submit a prompt to control.sock")
    run_p.add_argument("--mode", choices=("drive", "guide", "answer"), default=None)
    run_p.add_argument("--text", required=True)
    run_p.add_argument("--wait", action="store_true")
    run_p.add_argument("--replace", action="store_true")
    run_p.add_argument("--runtime-dir", default=None)

    status_p = sub.add_parser("status", help="Show merged engine, host, and voice status")
    status_p.add_argument("--runtime-dir", default=None)
    status_p.add_argument("--config", default=None)

    stop_p = sub.add_parser("stop", help="Send halt to control.sock")
    stop_p.add_argument("--runtime-dir", default=None)

    sub.add_parser("version", help="Print engine and protocol version")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "version":
        print(f"think-and-do {__version__} ({PROTOCOL_NAME})")
        return 0

    if args.command == "setup":
        installer = Path(__file__).resolve().parents[2] / "scripts/omarchy/install.sh"
        if installer.is_file():
            return subprocess.call(["bash", str(installer), "--configure-only"])
        print("Run `scripts/omarchy/install.sh --configure-only` to configure a provider.")
        return 1

    try:
        if args.command == "serve":
            cfg = load_config(args.config)
            server = BrainServer(cfg, runtime_dir=args.runtime_dir)
            asyncio.run(server.serve_forever())
            return 0

        if args.command == "doctor":
            cfg = load_config(args.config)
            report = run_doctor(cfg, ping=args.ping, runtime_dir=args.runtime_dir)
            print(format_doctor_json(report) if args.json else report.to_text())
            return 0 if report.ok else 1

        if args.command == "run":
            if args.mode:
                _send_control(args.runtime_dir, {"op": "switch_mode", "mode": args.mode})
            reply = _send_control(
                args.runtime_dir,
                {
                    "op": "submit",
                    "text": args.text,
                    "wait": bool(args.wait),
                    "replace_active": bool(args.replace),
                    "source": "cli",
                },
                timeout_s=130.0 if args.wait else 10.0,
            )
            print(json.dumps(reply, indent=2))
            return 0 if reply.get("ok") else 1

        if args.command == "status":
            cfg = load_config(args.config)
            root = resolve_runtime_dir(args.runtime_dir)
            merged: dict[str, Any] = {"provider": cfg.provider, "language": cfg.language}
            for key, fname in (("desktop", "desktop.json"), ("voice", "voice.json")):
                fp = root / fname
                merged[key] = read_json_file(fp) if fp.is_file() else None
            print(json.dumps(merged, indent=2))
            return 0

        if args.command == "stop":
            reply = _send_control(args.runtime_dir, {"op": "halt", "reason": "cli"})
            print(json.dumps(reply, indent=2))
            return 0 if reply.get("ok") else 1
    except (ConfigError, RuntimeDirError, OSError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["_key_vendor", "main"]
