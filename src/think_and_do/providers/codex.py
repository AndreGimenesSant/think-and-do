"""Optional Codex CLI adapter (`codex:` / `chatgpt:`) with fail-closed tool & MCP checks."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from think_and_do.grammar import PIXELS
from think_and_do.protocol import ErrorCode
from think_and_do.providers.base import (
    CallTelemetry,
    IndexedDelta,
    PlanRequest,
    ProviderFailure,
    classify_error,
    find_trusted_binary,
    make_ephemeral_cli_dirs,
)

DEFAULT_MODEL = ""
DYNAMIC_TOOL_NAME = "emit_commands"
_SAFE_ENV_KEYS = frozenset(
    {
        "HOME",
        "USER",
        "LOGNAME",
        "PATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "TMPDIR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
        "CODEX_HOME",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "https_proxy",
        "http_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
)
_DISALLOWED_FEATURE_KEYWORDS = (
    "shell",
    "exec",
    "browser",
    "app",
    "plugin",
    "computer",
    "image_gen",
    "view_image",
    "multi_agent",
    "hook",
    "memor",
    "web_search",
    "search",
    "permission",
)


def _find_codex(explicit: str | None = None) -> str:
    return find_trusted_binary(
        "codex",
        explicit=explicit or None,
        extra_candidates=(
            "/usr/bin/codex",
            "/usr/local/bin/codex",
            str(Path.home() / ".local/bin/codex"),
            str(Path.home() / ".local/share/mise/shims/codex"),
            str(Path.home() / ".npm-global/bin/codex"),
            str(Path.home() / ".bun/bin/codex"),
        ),
    )


def _trimmed_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}


def probe_codex_auth(codex_bin: str | None = None, *, timeout_s: float = 5.0) -> str:
    """Classify `codex login status` safely without echoing raw stdout or stderr."""
    try:
        exe = _find_codex(codex_bin)
    except ProviderFailure:
        return "missing"
    try:
        res = subprocess.run(
            [exe, "login", "status"],
            cwd=str(Path.home()),
            env=_trimmed_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
        out = (res.stdout + b"\n" + res.stderr).decode("utf-8", errors="replace").lower()
        if res.returncode != 0 or "not logged in" in out or "logged out" in out:
            return "signed_out"
        if "api key" in out and "chatgpt" not in out:
            return "api_key_only"
        if "logged in" in out or "chatgpt" in out:
            return "signed_in"
        return "unknown"
    except subprocess.TimeoutExpired:
        return "timed_out"
    except OSError:
        return "missing"


def build_disabled_feature_args(features_output: str) -> list[str]:
    """Parse `codex features list` and emit `--disable` args; fail closed if shell missing."""
    names: list[str] = []
    for raw in features_output.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        tok = line.split()[0].strip().rstrip(":")
        if tok:
            names.append(tok)

    if not any("shell" in n.lower() for n in names):
        raise ProviderFailure(
            "codex: cannot confirm shell execution feature can be disabled (fail-closed)",
            code=ErrorCode.PROVIDER_TOOL_VIOLATION,
            recoverable=False,
        )

    args: list[str] = []
    for name in names:
        low = name.lower()
        if any(kw in low for kw in _DISALLOWED_FEATURE_KEYWORDS):
            args.extend(["--disable", name])
    return args


def build_disabled_mcp_args(mcp_list_json: str) -> list[str]:
    """Parse `codex mcp list --json` and return config override flags disabling every server."""
    raw = mcp_list_json.strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProviderFailure(
            f"codex: invalid JSON from mcp list: {exc}",
            code=ErrorCode.PROVIDER_TOOL_VIOLATION,
            recoverable=False,
        ) from exc

    servers: list[Any]
    if isinstance(parsed, list):
        servers = parsed
    elif isinstance(parsed, dict) and isinstance(parsed.get("servers"), list):
        servers = parsed["servers"]
    elif isinstance(parsed, dict):
        servers = [{"name": k} for k in parsed]
    else:
        raise ProviderFailure(
            "codex: unexpected mcp list structure",
            code=ErrorCode.PROVIDER_TOOL_VIOLATION,
            recoverable=False,
        )

    overrides: list[str] = []
    for entry in servers:
        name = entry.get("name") if isinstance(entry, dict) else entry
        if isinstance(name, str) and name.strip():
            overrides.extend(["-c", f"mcp_servers.{name.strip()}.enabled=false"])
    return overrides


def verify_no_active_mcp(status_result: Any) -> None:
    """Fail closed if runtime `mcpServerStatus/list` reports any enabled server or tool."""
    if not isinstance(status_result, dict):
        raise ProviderFailure(
            "codex: malformed mcpServerStatus/list payload",
            code=ErrorCode.PROVIDER_TOOL_VIOLATION,
            recoverable=False,
        )
    servers = status_result.get("data") or status_result.get("servers") or []
    if not isinstance(servers, list):
        raise ProviderFailure(
            "codex: invalid mcpServerStatus/list server list",
            code=ErrorCode.PROVIDER_TOOL_VIOLATION,
            recoverable=False,
        )
    for srv in servers:
        if not isinstance(srv, dict):
            continue
        tools = srv.get("tools") or []
        enabled = srv.get("enabled")
        if enabled is True or (isinstance(tools, list) and len(tools) > 0):
            raise ProviderFailure(
                "codex: active MCP server/tool detected; aborting for isolation",
                code=ErrorCode.PROVIDER_TOOL_VIOLATION,
                recoverable=False,
            )


def extract_dynamic_tool_lines(item: dict[str, Any]) -> list[str]:
    """Extract command lines strictly from our single allowed dynamic tool call."""
    tool_name = str(item.get("tool") or item.get("name") or "")
    if tool_name != DYNAMIC_TOOL_NAME:
        raise ProviderFailure(
            f"codex: disallowed tool/item attempted: {tool_name!r}",
            code=ErrorCode.PROVIDER_TOOL_VIOLATION,
            recoverable=False,
        )
    args = item.get("arguments") or item.get("input") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError as exc:
            raise ProviderFailure(
                f"codex: invalid dynamic tool JSON: {exc}",
                code=ErrorCode.PROVIDER_BAD_OUTPUT,
                recoverable=True,
            ) from exc
    if not isinstance(args, dict):
        raise ProviderFailure(
            "codex: dynamic tool arguments must be an object",
            code=ErrorCode.PROVIDER_BAD_OUTPUT,
            recoverable=True,
        )
    lines = args.get("lines")
    if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
        raise ProviderFailure(
            "codex: dynamic tool requires 'lines' string array",
            code=ErrorCode.PROVIDER_BAD_OUTPUT,
            recoverable=True,
        )
    return list(lines)


class CodexCliAdapter:
    supports_images = True
    requires_key = False
    coordinate_space = PIXELS

    def __init__(
        self,
        model: str = "",
        *,
        codex_bin: str | None = None,
        timeout_s: float = 90.0,
        init_timeout_s: float = 30.0,
        runtime_dir: Path | str | None = None,
    ) -> None:
        self.model = model.strip() or DEFAULT_MODEL
        self.name = f"codex:{self.model}" if self.model else "codex:"
        self.codex_bin = codex_bin
        self.timeout_s = timeout_s
        self.init_timeout_s = init_timeout_s
        self.runtime_dir = runtime_dir
        self.telemetry = CallTelemetry()

    async def _run_probe(self, exe: str, args: list[str], cwd: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            exe,
            *args,
            cwd=cwd,
            env=_trimmed_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise ProviderFailure(
                f"{self.name}: probe timed out",
                code=ErrorCode.PROVIDER_TIMEOUT,
                recoverable=True,
            ) from None
        if proc.returncode != 0:
            raise classify_error(
                err.decode("utf-8", errors="replace") or f"codex probe failed ({proc.returncode})",
                provider_label=self.name,
            )
        return out.decode("utf-8", errors="replace")

    async def stream_plan(self, req: PlanRequest) -> AsyncIterator[str | IndexedDelta]:
        self.telemetry = CallTelemetry()
        exe = _find_codex(self.codex_bin)
        work_ctx, frame_ctx = make_ephemeral_cli_dirs(prefix="codex", runtime_dir=self.runtime_dir)
        with work_ctx as workdir, frame_ctx:
            features_out = await self._run_probe(exe, ["features", "list"], workdir)
            feature_args = build_disabled_feature_args(features_out)
            mcp_out = await self._run_probe(exe, ["mcp", "list", "--json"], workdir)
            mcp_args = build_disabled_mcp_args(mcp_out)

            cmd = [exe, "app-server", *feature_args, *mcp_args]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=workdir,
                env=_trimmed_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=4 * 1024 * 1024,
            )
            assert proc.stdin is not None
            assert proc.stdout is not None

            async def send_rpc(payload: dict[str, Any]) -> None:
                line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
                proc.stdin.write(line)
                await proc.stdin.drain()

            async def read_rpc() -> dict[str, Any]:
                raw = await proc.stdout.readline()
                if not raw:
                    raise ProviderFailure(
                        f"{self.name}: app-server closed unexpectedly",
                        code=ErrorCode.PROVIDER_BAD_OUTPUT,
                        recoverable=True,
                    )
                obj = json.loads(raw.decode("utf-8", errors="replace"))
                if not isinstance(obj, dict):
                    raise ProviderFailure(
                        f"{self.name}: invalid JSON-RPC message",
                        code=ErrorCode.PROVIDER_BAD_OUTPUT,
                        recoverable=True,
                    )
                return obj

            try:
                async with asyncio.timeout(self.init_timeout_s):
                    await send_rpc(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {
                                "sandbox": "read-only",
                                "approvalPolicy": "never",
                                "ephemeral": True,
                            },
                        }
                    )
                    init_reply = await read_rpc()
                    if "error" in init_reply:
                        raise classify_error(str(init_reply["error"]), provider_label=self.name)
                    await send_rpc({"jsonrpc": "2.0", "id": 2, "method": "mcpServerStatus/list"})
                    mcp_status = await read_rpc()
                    if "error" in mcp_status:
                        raise ProviderFailure(
                            f"{self.name}: mcpServerStatus/list failed (fail-closed)",
                            code=ErrorCode.PROVIDER_TOOL_VIOLATION,
                            recoverable=False,
                        )
                    verify_no_active_mcp(mcp_status.get("result"))

                input_parts: list[dict[str, Any]] = []
                for shot in req.screenshots:
                    b64 = base64.b64encode(shot.jpeg).decode("ascii")
                    input_parts.append(
                        {"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"}
                    )
                blocks: list[str] = []
                if req.system_prompt.strip():
                    blocks.append(f"[SYSTEM]\n{req.system_prompt.strip()}")
                for entry in req.history:
                    if entry.text.strip():
                        blocks.append(f"[{entry.role.upper()}]\n{entry.text.strip()}")
                input_parts.append({"type": "input_text", "text": "\n\n".join(blocks)})

                await send_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "turn/start",
                        "params": {
                            "model": self.model or None,
                            "sandbox": "read-only",
                            "approvalPolicy": "never",
                            "ephemeral": True,
                            "input": input_parts,
                            "dynamicTools": [
                                {
                                    "name": DYNAMIC_TOOL_NAME,
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {
                                            "lines": {"type": "array", "items": {"type": "string"}}
                                        },
                                        "required": ["lines"],
                                    },
                                }
                            ],
                        },
                    }
                )

                offset = 0
                seen_calls: set[str] = set()
                async with asyncio.timeout(self.timeout_s):
                    while True:
                        msg = await read_rpc()
                        if "error" in msg:
                            raise classify_error(str(msg["error"]), provider_label=self.name)
                        method = str(msg.get("method") or "")
                        params = msg.get("params") or {}
                        if method == "item/toolCall":
                            call_id = str(params.get("callId") or "")
                            if call_id and call_id in seen_calls:
                                continue
                            lines = extract_dynamic_tool_lines(params)
                            if call_id:
                                seen_calls.add(call_id)
                            payload = "\n".join(lines) + ("\n" if lines else "")
                            if payload:
                                self.telemetry.on_first_chunk()
                                yield IndexedDelta(text=payload, offset=offset, attempt=0)
                                offset += len(payload)
                        elif method == "item/outputText/delta":
                            delta = params.get("delta")
                            if isinstance(delta, str) and delta:
                                self.telemetry.on_first_chunk()
                                yield IndexedDelta(text=delta, offset=offset, attempt=0)
                                offset += len(delta)
                        elif method == "item/started":
                            item_type = str((params.get("item") or {}).get("type") or "")
                            if item_type and item_type not in (
                                "message",
                                "reasoning",
                                "dynamicToolCall",
                            ):
                                proc.kill()
                                await proc.wait()
                                raise ProviderFailure(
                                    f"codex: disallowed item type {item_type!r}",
                                    code=ErrorCode.PROVIDER_TOOL_VIOLATION,
                                    recoverable=False,
                                )
                        elif method == "turn/completed" or msg.get("id") == 3 and "result" in msg:
                            self.telemetry.on_finish()
                            return
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise ProviderFailure(
                    f"{self.name}: timed out",
                    code=ErrorCode.PROVIDER_TIMEOUT,
                    recoverable=True,
                ) from None
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()


def create(model: str, config: Any = None) -> CodexCliAdapter:
    codex_bin = None
    if config is not None and hasattr(config, "providers"):
        codex_bin = getattr(config.providers, "codex_bin", None) or None
    return CodexCliAdapter(model, codex_bin=codex_bin)


__all__ = [
    "DEFAULT_MODEL",
    "DYNAMIC_TOOL_NAME",
    "CodexCliAdapter",
    "build_disabled_feature_args",
    "build_disabled_mcp_args",
    "create",
    "extract_dynamic_tool_lines",
    "probe_codex_auth",
    "verify_no_active_mcp",
]
