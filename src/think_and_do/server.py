"""`brain.sock` asyncio Unix socket server speaking `tad.ipc/1` (`0600` inside `0700`)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import socket
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from think_and_do import __version__
from think_and_do.config import Config
from think_and_do.loop import AgentLoop, HostSnapshot, JobResult, new_job_id
from think_and_do.protocol import (
    BRAIN_MAX_LINE_BYTES,
    HOST_TO_ENGINE_MESSAGES,
    MAX_ERROR_CHARS,
    ErrorCode,
    ProtocolError,
    build_envelope,
    build_fault_envelope,
    decode_envelope,
    read_ndjson_line_async,
    validate_open_session,
    validate_screen_frame,
    validate_switch_mode,
    validate_user_prompt,
    verify_peer_uid,
    write_ndjson_line_async,
)
from think_and_do.providers import ProviderFailure, get_provider
from think_and_do.providers.base import ProviderAdapter, ScreenShot
from think_and_do.redact import sanitize_error_message
from think_and_do.runtime import ensure_runtime_layout, sweep_ephemeral_frames
from think_and_do.safety.lock import ActorLock
from think_and_do.safety.policy import SafetyPolicy

HANDSHAKE_TIMEOUT_S = 5.0
APPROVAL_TIMEOUT_S = 60.0
FRAME_RING_SIZE = 8


@dataclass(eq=False)
class ClientSession:
    """Per-connection session state implementing `LoopTransport` over `brain.sock`."""

    server: BrainServer
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    session_id: str
    mode: str = "guide"
    drive_permitted: bool = False
    ui_lang: str = "en"
    safety: SafetyPolicy = field(default_factory=SafetyPolicy)
    frames: deque[ScreenShot] = field(default_factory=lambda: deque(maxlen=FRAME_RING_SIZE))
    frame_event: asyncio.Event = field(default_factory=asyncio.Event)
    snapshot: HostSnapshot = field(default_factory=HostSnapshot)
    active_job_id: str = ""
    active_request: str = ""
    active_task: asyncio.Task[Any] | None = None
    pending_outcomes: dict[str, tuple[asyncio.Event, list[dict[str, Any]], int]] = field(
        default_factory=dict
    )
    pending_approvals: dict[str, asyncio.Future[bool]] = field(default_factory=dict)
    session_history: list[tuple[float, str, str]] = field(default_factory=list)
    _write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _apr_seq: int = 0

    async def send(self, msg: str, body: dict[str, Any]) -> None:
        env = build_envelope(msg, body, sid=self.session_id)
        async with self._write_lock:
            await write_ndjson_line_async(self.writer, env, max_bytes=BRAIN_MAX_LINE_BYTES)

    async def send_fault(
        self,
        code: ErrorCode,
        message: str,
        *,
        recoverable: bool = True,
        job_id: str | None = None,
        action_hint: str | None = None,
    ) -> None:
        clean = sanitize_error_message(message, max_len=MAX_ERROR_CHARS)
        env = build_fault_envelope(
            code,
            clean,
            recoverable=recoverable,
            sid=self.session_id,
            job_id=job_id,
            action_hint=action_hint,
        )
        async with self._write_lock:
            await write_ndjson_line_async(self.writer, env, max_bytes=BRAIN_MAX_LINE_BYTES)

    # --- LoopTransport implementation ---
    async def get_latest_frame(
        self, *, min_captured_ms: int = 0, timeout_s: float = 5.0
    ) -> ScreenShot | None:
        def _match() -> ScreenShot | None:
            for fr in reversed(self.frames):
                if fr.captured_ms >= min_captured_ms:
                    return fr
            return None

        found = _match()
        if found is not None:
            return found

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while loop.time() < deadline:
            self.frame_event.clear()
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(self.frame_event.wait(), timeout=remaining)
            except TimeoutError:
                break
            found = _match()
            if found is not None:
                return found
        return self.frames[-1] if self.frames and min_captured_ms == 0 else None

    async def request_frame(self, job_id: str, why: str) -> None:
        await self.send("request_frame", {"job_id": job_id, "why": why})

    async def emit_job_state(self, result: JobResult, *, replaced_by: str | None = None) -> None:
        body: dict[str, Any] = {
            "job_id": result.job_id,
            "phase": result.phase,
            "summary": result.summary or None,
            "error_code": result.error_code,
            "error": sanitize_error_message(result.error, max_len=MAX_ERROR_CHARS)
            if result.error
            else None,
            "turns": result.turns,
            "verified": result.verified,
            "replaced_by": replaced_by,
        }
        await self.send("job_state", body)

    async def emit_phase_hint(self, job_id: str, label: str) -> None:
        await self.send("phase_hint", {"job_id": job_id, "label": label[:48]})

    async def emit_action_batch(
        self,
        job_id: str,
        batch_id: str,
        frame_size: tuple[int, int],
        steps: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        done_ev = asyncio.Event()
        collected: list[dict[str, Any]] = []
        self.pending_outcomes[batch_id] = (done_ev, collected, len(steps))
        try:
            await self.send(
                "action_batch",
                {
                    "job_id": job_id,
                    "batch_id": batch_id,
                    "frame_size": [frame_size[0], frame_size[1]],
                    "steps": steps,
                },
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(done_ev.wait(), timeout=30.0)
            return collected
        finally:
            self.pending_outcomes.pop(batch_id, None)

    async def emit_ink_update(
        self,
        op: str,
        *,
        items: list[dict[str, Any]] | None = None,
        answer_text: str | None = None,
        cursor: dict[str, Any] | None = None,
    ) -> None:
        await self.send(
            "ink_update",
            {
                "op": op,
                "items": items if items is not None else [],
                "cursor": cursor,
                "answer_text": answer_text,
            },
        )

    async def emit_assistant_note(
        self,
        job_id: str | None,
        kind: str,
        text: str,
        *,
        expects_reply: bool = False,
    ) -> None:
        await self.send(
            "assistant_note",
            {
                "job_id": job_id,
                "kind": kind,
                "text": text,
                "expects_reply": expects_reply,
            },
        )

    async def request_approval(self, job_id: str, step_summary: str, risk_category: str) -> bool:
        self._apr_seq += 1
        apr_id = f"apr_{self._apr_seq}"
        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.pending_approvals[apr_id] = fut
        try:
            await self.send(
                "approval_prompt",
                {
                    "approval_id": apr_id,
                    "job_id": job_id,
                    "step_summary": step_summary[:200],
                    "risk_category": risk_category,
                    "expires_s": int(APPROVAL_TIMEOUT_S),
                },
            )
            try:
                return await asyncio.wait_for(fut, timeout=APPROVAL_TIMEOUT_S)
            except TimeoutError:
                return False
        finally:
            self.pending_approvals.pop(apr_id, None)

    async def emit_fault(
        self,
        code: ErrorCode,
        message: str,
        *,
        recoverable: bool,
        job_id: str | None = None,
    ) -> None:
        await self.send_fault(code, message, recoverable=recoverable, job_id=job_id)

    def host_snapshot(self) -> HostSnapshot:
        return self.snapshot

    def resolve_pending_approvals(self, allow: bool) -> None:
        for fut in list(self.pending_approvals.values()):
            if not fut.done():
                fut.set_result(allow)
        self.pending_approvals.clear()

    async def cancel_active_job(
        self, *, phase: str = "halted", replaced_by: str | None = None
    ) -> str | None:
        task = self.active_task
        old_id = self.active_job_id
        old_req = self.active_request
        self.active_task = None
        self.active_job_id = ""
        self.active_request = ""
        self.resolve_pending_approvals(False)

        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if old_id:
            await self.emit_job_state(
                JobResult(job_id=old_id, phase=phase),
                replaced_by=replaced_by,
            )
        return old_req or None


class BrainServer:
    """Asyncio Unix domain socket server managing `brain.sock` (`0600`) and sessions."""

    def __init__(
        self,
        config: Config,
        *,
        runtime_dir: Path | str | None = None,
        provider_factory: Callable[[Config], ProviderAdapter] | None = None,
        actor_lock_factory: Callable[[], ActorLock] = ActorLock,
    ) -> None:
        self.config = config
        self.paths = ensure_runtime_layout(explicit=runtime_dir)
        self._provider_factory = provider_factory
        self._actor_lock_factory = actor_lock_factory
        self._server: asyncio.Server | None = None
        self._sessions: set[ClientSession] = set()
        self._stop_event = asyncio.Event()

    def _build_provider(self) -> ProviderAdapter:
        if self._provider_factory is not None:
            return self._provider_factory(self.config)
        return get_provider(self.config.provider, self.config)

    def _session_ready_body(self, session: ClientSession) -> dict[str, Any]:
        provider_label = self.config.provider or "unconfigured"
        coord = self.config.coord_space if self.config.coord_space != "auto" else "norm1000"
        return {
            "session_id": session.session_id,
            "engine_version": __version__,
            "mode": session.mode,
            "provider_label": provider_label,
            "coord_space": coord,
            "limits": {
                "max_turns": self.config.loop.max_turns_drive
                if session.mode == "drive"
                else self.config.loop.max_turns_readonly,
                "max_seconds": self.config.loop.max_seconds_drive
                if session.mode == "drive"
                else self.config.loop.max_seconds_readonly,
                "max_new_tabs": self.config.loop.max_new_tabs,
            },
        }

    async def start(self) -> None:
        sweep_ephemeral_frames(self.paths.root)
        sock_path = self.paths.brain_sock
        if sock_path.exists():
            # Unlink stale socket only if no live listener accepts connections.
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(str(sock_path))
            except OSError:
                with contextlib.suppress(FileNotFoundError):
                    sock_path.unlink()
            else:
                probe.close()
                raise RuntimeError(f"brain.sock is already in use: {sock_path}")
            finally:
                probe.close()

        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(sock_path),
            limit=BRAIN_MAX_LINE_BYTES,
        )
        os.chmod(sock_path, 0o600)

    async def serve_forever(self) -> None:
        if self._server is None:
            await self.start()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, self._stop_event.set)
        await self._stop_event.wait()
        await self.close()

    async def close(self) -> None:
        self._stop_event.set()
        for sess in list(self._sessions):
            await sess.cancel_active_job(phase="halted")
            sess.writer.close()
            with contextlib.suppress(OSError):
                await sess.writer.wait_closed()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(OSError):
                await self._server.wait_closed()
            self._server = None
        with contextlib.suppress(FileNotFoundError):
            self.paths.brain_sock.unlink()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        raw_sock = writer.get_extra_info("socket")
        if raw_sock is not None:
            try:
                verify_peer_uid(raw_sock)
            except ProtocolError:
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()
                return

        session = ClientSession(
            server=self,
            reader=reader,
            writer=writer,
            session_id=f"sess_{uuid.uuid4().hex[:8]}",
            safety=SafetyPolicy.from_config(self.config.safety),
        )
        self._sessions.add(session)

        try:
            # Handshake (`open_session` within 5 s).
            first_raw = await asyncio.wait_for(
                read_ndjson_line_async(reader, max_bytes=BRAIN_MAX_LINE_BYTES),
                timeout=HANDSHAKE_TIMEOUT_S,
            )
            if first_raw is None:
                return
            first_env = decode_envelope(first_raw, allowed_messages=HOST_TO_ENGINE_MESSAGES)
            if first_env.msg != "open_session":
                await session.send_fault(
                    ErrorCode.INVALID_PAYLOAD,
                    "expected open_session first",
                    recoverable=False,
                )
                return
            validate_open_session(first_env.body)
            session.drive_permitted = bool(first_env.body["drive_permitted"]) and (
                self.config.safety.drive_allowed
            )
            req_mode = str(first_env.body["mode"])
            session.mode = (
                "guide" if (req_mode == "drive" and not session.drive_permitted) else req_mode
            )
            if isinstance(first_env.body.get("ui_lang"), str):
                session.ui_lang = first_env.body["ui_lang"]
            displays = first_env.body.get("displays") or []
            if displays and isinstance(displays[0], dict):
                session.snapshot.logical_w = float(displays[0].get("logical_w", 1280.0))
                session.snapshot.logical_h = float(displays[0].get("logical_h", 832.0))

            await session.send("session_ready", self._session_ready_body(session))

            while True:
                try:
                    raw = await read_ndjson_line_async(reader, max_bytes=BRAIN_MAX_LINE_BYTES)
                except ProtocolError as pe:
                    await session.send_fault(pe.code, pe.message, recoverable=pe.recoverable)
                    if not pe.recoverable:
                        return
                    continue
                if raw is None:
                    break
                try:
                    env = decode_envelope(raw, allowed_messages=HOST_TO_ENGINE_MESSAGES)
                except ProtocolError as pe:
                    await session.send_fault(pe.code, pe.message, recoverable=pe.recoverable)
                    if not pe.recoverable:
                        return
                    continue

                if not await self._dispatch(session, env.msg, env.body):
                    break
        except (TimeoutError, ProtocolError, OSError):
            pass
        finally:
            await session.cancel_active_job(phase="halted")
            self._sessions.discard(session)
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def _dispatch(self, session: ClientSession, msg: str, body: dict[str, Any]) -> bool:
        if msg == "ping":
            await session.send("pong", {})
            return True
        if msg == "close_session":
            await session.cancel_active_job(phase="halted")
            return False
        if msg == "screen_frame":
            try:
                jpeg = validate_screen_frame(body)
            except ProtocolError as pe:
                await session.send_fault(pe.code, pe.message, recoverable=True)
                return True
            frame = ScreenShot(
                seq=int(body["seq"]),
                width=int(body["width"]),
                height=int(body["height"]),
                jpeg=jpeg,
                captured_ms=int(body["captured_ms"]),
            )
            session.frames.append(frame)
            session.snapshot.logical_w = float(body["logical_w"])
            session.snapshot.logical_h = float(body["logical_h"])
            if body.get("cursor") is not None:
                session.snapshot.cursor = dict(body["cursor"])
            session.frame_event.set()
            return True
        if msg == "host_status":
            if isinstance(body.get("held_keys"), list):
                session.snapshot.held_keys = [str(k) for k in body["held_keys"]]
            if "cursor" in body:
                session.snapshot.cursor = body["cursor"]
            if "active_window" in body:
                session.snapshot.active_window = body["active_window"]
            if "window_count" in body:
                session.snapshot.window_count = body["window_count"]
            if body.get("drive_permitted") is False and session.mode == "drive":
                session.drive_permitted = False
                await session.cancel_active_job(phase="halted")
                session.mode = "guide"
                await session.send("session_ready", self._session_ready_body(session))
            return True
        if msg == "step_outcome":
            batch_id = str(body.get("batch_id") or "")
            entry = session.pending_outcomes.get(batch_id)
            if entry is not None:
                done_ev, collected, expected = entry
                collected.append(dict(body))
                if not body.get("ok") or len(collected) >= expected:
                    done_ev.set()
            return True
        if msg == "approval_response":
            apr_id = str(body.get("approval_id") or "")
            decision = body.get("decision")
            fut = session.pending_approvals.get(apr_id)
            if fut is not None and not fut.done():
                fut.set_result(decision == "allow")
            return True
        if msg == "cancel_job":
            await session.cancel_active_job(phase="halted")
            return True
        if msg == "emergency_stop":
            await session.cancel_active_job(phase="halted")
            return True
        if msg == "switch_mode":
            try:
                validate_switch_mode(body)
            except ProtocolError as pe:
                await session.send_fault(pe.code, pe.message, recoverable=True)
                return True
            target = str(body["mode"])
            if target == "drive" and not session.drive_permitted:
                await session.send_fault(
                    ErrorCode.DRIVE_NOT_PERMITTED,
                    "drive mode requires consent and verified stop shortcut",
                    recoverable=True,
                )
                return True
            await session.cancel_active_job(phase="halted")
            session.safety.reset_typed_buffer()
            session.mode = target
            await session.send("session_ready", self._session_ready_body(session))
            return True
        if msg == "ink_feedback":
            return True
        if msg == "user_prompt":
            try:
                validate_user_prompt(body)
            except ProtocolError as pe:
                await session.send_fault(pe.code, pe.message, recoverable=True)
                return True
            await self._start_prompt(session, body)
            return True
        return True

    async def _start_prompt(self, session: ClientSession, body: dict[str, Any]) -> None:
        text = str(body["text"]).strip()
        replace_active = bool(body.get("replace_active", False))
        chained_from = body.get("chained_from")
        mode_override = body.get("mode_override")
        job_mode = str(mode_override) if mode_override else session.mode
        if job_mode == "drive" and not session.drive_permitted:
            await session.send_fault(
                ErrorCode.DRIVE_NOT_PERMITTED,
                "cannot run drive job without drive_permitted",
                recoverable=True,
            )
            return

        new_id = new_job_id()
        steered_from: str | None = None
        if session.active_task is not None and not session.active_task.done():
            if not replace_active:
                await session.send_fault(
                    ErrorCode.ACTOR_LOCKED,
                    "another job is already active in this session",
                    recoverable=True,
                    job_id=session.active_job_id,
                )
                return
            steered_from = await session.cancel_active_job(phase="replaced", replaced_by=new_id)

        try:
            provider = self._build_provider()
        except ProviderFailure as exc:
            await session.send_fault(
                exc.code,
                exc.message,
                recoverable=False,
                job_id=new_id,
                action_hint="Run `think-and-do setup` to select a provider and model.",
            )
            await session.emit_job_state(
                JobResult(
                    job_id=new_id,
                    phase="failed",
                    error_code=exc.code.value,
                    error=exc.message,
                )
            )
            return

        loop_engine = AgentLoop(
            config=self.config,
            provider=provider,
            transport=session,
            safety=session.safety,
            actor_lock_factory=self._actor_lock_factory,
            session_history=session.session_history,
        )
        session.active_job_id = new_id
        session.active_request = text

        async def _runner() -> None:
            try:
                await loop_engine.run_job(
                    job_id=new_id,
                    prompt=text,
                    mode=job_mode,
                    chained_from=chained_from,
                    steered_from=steered_from,
                )
            except asyncio.CancelledError:
                raise
            finally:
                if session.active_job_id == new_id:
                    session.active_job_id = ""
                    session.active_request = ""
                    session.active_task = None

        session.active_task = asyncio.create_task(_runner())


__all__ = ["APPROVAL_TIMEOUT_S", "BrainServer", "ClientSession", "HANDSHAKE_TIMEOUT_S"]
