"""Closed-loop self-verifying agent engine (`05-agent-loop.md`)."""

from __future__ import annotations

import asyncio
import io
import re
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from PIL import Image

from think_and_do.config import Config
from think_and_do.grammar import (
    GrammarError,
    ParsedCommand,
    StreamDeduplicator,
    StreamDivergenceError,
    canonical_action_signature,
    parse_line,
    resolve_coord_space,
    to_action_step,
    to_ink_item,
)
from think_and_do.prompts import build_system_prompt, build_turn_prompt
from think_and_do.protocol import ErrorCode
from think_and_do.providers.base import (
    IndexedDelta,
    PlanRequest,
    ProviderAdapter,
    ProviderFailure,
    ScreenShot,
    TurnEntry,
)
from think_and_do.safety.lock import ActorLock, ActorLockError
from think_and_do.safety.policy import RiskDecision, SafetyPolicy, normalize_key_chord

CHANGE_MAD_THRESHOLD = 1.5
MAX_GUIDE_DRAWINGS_PER_TURN = 6
MAX_NON_DRAWING_DRIVE_STEPS = 6
MAX_SESSION_HISTORY_ITEMS = 8
SESSION_HISTORY_TTL_S = 1800.0

_NUMBER_WORDS: dict[str, int] = {
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "duas": 2,
    "dois": 2,
    "três": 3,
    "tres": 3,
    "quatro": 4,
    "cinco": 5,
    "seis": 6,
}
_EXPLICIT_TABS_NUM_RE = re.compile(r"(?i)\b(\d+)\s+(?:new\s+)?(?:tabs?|windows?|abas?|janelas?)\b")
_EXPLICIT_TABS_WORD_RE = re.compile(
    r"(?i)\b(two|three|four|five|six|duas|dois|tr[eê]s|quatro|cinco|seis)\s+"
    r"(?:new\s+)?(?:tabs?|windows?|abas?|janelas?)\b"
)
_SEPARATE_TABS_RE = re.compile(
    r"(?i)\b(?:separate|different)\s+(?:tabs?|windows?)\b|\b(?:abas?|janelas?)\s+separadas?\b"
)


def frame_change_score(prev_jpeg: bytes, curr_jpeg: bytes) -> float:
    """Compute lightweight grayscale `64x64` thumbnail MAD (`0.0..=255.0`)."""
    if prev_jpeg == curr_jpeg:
        return 0.0
    try:
        with Image.open(io.BytesIO(prev_jpeg)) as img_a, Image.open(io.BytesIO(curr_jpeg)) as img_b:
            ga = img_a.convert("L").resize((64, 64))
            gb = img_b.convert("L").resize((64, 64))
            pa = ga.tobytes()
            pb = gb.tobytes()
    except OSError:
        return 255.0
    total = sum(abs(a - b) for a, b in zip(pa, pb, strict=True))
    return total / len(pa)


def detect_requested_tab_budget(prompt: str, default_max: int) -> int:
    """Allow > `default_max` tabs only when the prompt explicitly asks for multiple tabs/windows."""
    m_num = _EXPLICIT_TABS_NUM_RE.search(prompt)
    if m_num:
        return max(default_max, min(10, int(m_num.group(1))))
    m_word = _EXPLICIT_TABS_WORD_RE.search(prompt)
    if m_word:
        word = m_word.group(1).lower()
        return max(default_max, _NUMBER_WORDS.get(word, default_max))
    if _SEPARATE_TABS_RE.search(prompt):
        return max(default_max, 2)
    return default_max


def _is_tab_or_window_chord(cmd: ParsedCommand) -> bool:
    if cmd.kind != "press":
        return False
    mods, keys = normalize_key_chord(cmd.args.get("keys", ()))
    if mods == frozenset({"ctrl"}) and keys in (frozenset({"t"}), frozenset({"n"})):
        return True
    return mods == frozenset({"ctrl", "shift"}) and keys == frozenset({"t"})


def _is_return_key_cmd(cmd: ParsedCommand) -> bool:
    if cmd.kind != "press":
        return False
    mods, keys = normalize_key_chord(cmd.args.get("keys", ()))
    return (not mods and keys == frozenset({"return"})) or (
        mods == frozenset({"ctrl"}) and keys in (frozenset({"m"}), frozenset({"j"}))
    )


def _is_clear_and_retype_prep(cmd: ParsedCommand) -> bool:
    if cmd.kind != "press":
        return False
    mods, keys = normalize_key_chord(cmd.args.get("keys", ()))
    return (mods == frozenset({"ctrl"}) and keys == frozenset({"a"})) or (
        not mods and keys == frozenset({"backspace"})
    )


def _strip_nested_steering(text: str) -> str:
    return text.split("\n[Interrupted request:", 1)[0].strip()


@dataclass
class HostSnapshot:
    logical_w: float = 1280.0
    logical_h: float = 832.0
    active_window: dict[str, Any] | None = None
    window_count: int | None = None
    cursor: dict[str, Any] | None = None
    held_keys: list[str] = field(default_factory=list)


@dataclass
class JobResult:
    job_id: str
    phase: str
    summary: str = ""
    error_code: str | None = None
    error: str | None = None
    turns: int = 0
    verified: bool | None = None


class LoopTransport(Protocol):
    """Abstract IPC sink decoupling `AgentLoop` from Unix sockets for clean tests."""

    async def get_latest_frame(
        self, *, min_captured_ms: int = 0, timeout_s: float = 5.0
    ) -> ScreenShot | None: ...
    async def request_frame(self, job_id: str, why: str) -> None: ...
    async def emit_job_state(
        self, result: JobResult, *, replaced_by: str | None = None
    ) -> None: ...
    async def emit_phase_hint(self, job_id: str, label: str) -> None: ...
    async def emit_action_batch(
        self, job_id: str, batch_id: str, frame_size: tuple[int, int], steps: list[dict[str, Any]]
    ) -> list[dict[str, Any]]: ...
    async def emit_ink_update(
        self,
        op: str,
        *,
        items: list[dict[str, Any]] | None = None,
        answer_text: str | None = None,
        cursor: dict[str, Any] | None = None,
    ) -> None: ...
    async def emit_assistant_note(
        self, job_id: str | None, kind: str, text: str, *, expects_reply: bool = False
    ) -> None: ...
    async def request_approval(
        self, job_id: str, step_summary: str, risk_category: str
    ) -> bool: ...
    async def emit_fault(
        self, code: ErrorCode, message: str, *, recoverable: bool, job_id: str | None = None
    ) -> None: ...
    def host_snapshot(self) -> HostSnapshot: ...


def _window_sig(snap: HostSnapshot) -> tuple[str, str, int | None]:
    win = snap.active_window or {}
    return (str(win.get("class") or ""), str(win.get("title") or ""), snap.window_count)


def _has_alternating_cycle(sigs: Sequence[str]) -> bool:
    if len(sigs) < 4:
        return False
    a, b, c, d = sigs[-4], sigs[-3], sigs[-2], sigs[-1]
    return bool(a and b and a != b and a == c and b == d)


class AgentLoop:
    """Runs a single bounded, self-verifying job for `drive`, `guide`, or `answer`."""

    def __init__(
        self,
        *,
        config: Config,
        provider: ProviderAdapter,
        transport: LoopTransport,
        safety: SafetyPolicy,
        actor_lock_factory: Callable[[], ActorLock] = ActorLock,
        change_scorer: Callable[[bytes, bytes], float] = frame_change_score,
        session_history: list[tuple[float, str, str]] | None = None,
        on_job_complete: Callable[[str, str], Awaitable[None]] | None = None,
        post_action_settle_s: float | None = None,
    ) -> None:
        self.config = config
        self.provider = provider
        self.transport = transport
        self.safety = safety
        self._actor_lock_factory = actor_lock_factory
        self._change_scorer = change_scorer
        self._session_history = session_history if session_history is not None else []
        self._on_job_complete = on_job_complete
        self._post_action_settle_s = post_action_settle_s

    async def run_job(
        self,
        *,
        job_id: str,
        prompt: str,
        mode: str,
        chained_from: Mapping[str, Any] | None = None,
        steered_from: str | None = None,
    ) -> JobResult:
        lock: ActorLock | None = None
        if mode == "drive":
            lock = self._actor_lock_factory()
            try:
                lock.acquire()
            except ActorLockError as exc:
                res = JobResult(
                    job_id=job_id,
                    phase="failed",
                    error_code=ErrorCode.ACTOR_LOCKED.value,
                    error=str(exc),
                )
                await self.transport.emit_job_state(res)
                return res

        try:
            return await self._run_locked(
                job_id=job_id,
                prompt=prompt,
                mode=mode,
                chained_from=chained_from,
                steered_from=_strip_nested_steering(steered_from) if steered_from else None,
            )
        finally:
            if lock is not None:
                lock.release()

    async def _run_locked(
        self,
        *,
        job_id: str,
        prompt: str,
        mode: str,
        chained_from: Mapping[str, Any] | None,
        steered_from: str | None,
    ) -> JobResult:
        loop_cfg = self.config.loop
        max_turns = loop_cfg.max_turns_drive if mode == "drive" else loop_cfg.max_turns_readonly
        max_seconds = (
            loop_cfg.max_seconds_drive
            if mode == "drive"
            else (
                loop_cfg.max_seconds_readonly
                if mode == "guide"
                else min(60, loop_cfg.max_seconds_readonly)
            )
        )
        tab_budget = (
            detect_requested_tab_budget(prompt, loop_cfg.max_new_tabs) if mode == "drive" else 0
        )
        coord_space = resolve_coord_space(self.config.coord_space, self.provider.coordinate_space)
        sys_prompt = build_system_prompt(
            mode,
            coord_space=coord_space,
            language=self.config.language,
            max_new_tabs=tab_budget,
            verify_typing=loop_cfg.verify_typing,
        )

        started_res = JobResult(job_id=job_id, phase="started")
        await self.transport.emit_job_state(started_res)
        await self.transport.request_frame(job_id, "initial")

        deadline = time.monotonic() + max_seconds
        prev_frame: ScreenShot | None = None
        prev_win_sig = _window_sig(self.transport.host_snapshot())
        last_window_count = self.transport.host_snapshot().window_count
        tabs_used = 0
        recent_outcomes: deque[str] = deque(maxlen=10)
        feedback: list[str] = []
        pending_typed_check: dict[str, Any] | None = None
        type_retries = 0
        last_sig = ""
        identical_streak = 0
        cycle_sigs: deque[str] = deque(maxlen=6)
        no_change_streak = 0
        scroll_stall_streak = 0
        last_action_no_change = False
        ink_seq = 0
        batch_seq = 0
        turns_used = 0
        retry_plain = False
        zoom_requested = False

        now = time.monotonic()
        live_history = [
            (req, summary)
            for ts, req, summary in self._session_history
            if now - ts <= SESSION_HISTORY_TTL_S
        ][-MAX_SESSION_HISTORY_ITEMS:]

        while True:
            if time.monotonic() >= deadline:
                res = JobResult(
                    job_id=job_id,
                    phase="timed_out",
                    error_code=ErrorCode.PROVIDER_TIMEOUT.value,
                    error=f"job exceeded {max_seconds}s time budget",
                    turns=turns_used,
                )
                await self.transport.emit_job_state(res)
                return res
            if turns_used >= max_turns:
                res = JobResult(
                    job_id=job_id,
                    phase="limit_reached",
                    error=f"reached max turns ({max_turns})",
                    turns=turns_used,
                )
                await self.transport.emit_job_state(res)
                return res

            curr_frame = await self.transport.get_latest_frame(timeout_s=5.0)
            if curr_frame is None:
                res = JobResult(
                    job_id=job_id,
                    phase="failed",
                    error_code=ErrorCode.NO_SCREEN_FRAME.value,
                    error="no screenshot received within 5s",
                    turns=turns_used,
                )
                await self.transport.emit_job_state(res)
                return res

            turns_used += 1
            snap = self.transport.host_snapshot()
            images: list[ScreenShot] = (
                [prev_frame, curr_frame]
                if (self.config.frames_per_turn == 2 and prev_frame is not None)
                else [curr_frame]
            )
            turn_prompt = build_turn_prompt(
                task=prompt,
                mode=mode,
                turn=turns_used,
                max_turns=max_turns,
                tabs_used=tabs_used,
                tab_budget=tab_budget,
                frame_w=curr_frame.width,
                frame_h=curr_frame.height,
                logical_w=snap.logical_w,
                logical_h=snap.logical_h,
                coord_space=coord_space,
                frame_count=len(images),
                active_window=snap.active_window,
                cursor=snap.cursor,
                held_keys=snap.held_keys,
                recent_outcomes=list(recent_outcomes),
                feedback=feedback,
                pending_typed_check=pending_typed_check,
                chained_from=chained_from if turns_used == 1 else None,
                steered_from=steered_from if turns_used == 1 else None,
                session_history=live_history,
                retry_plain_lines=retry_plain,
            )
            feedback = []
            retry_plain = False
            zoom_requested = False

            await self.transport.emit_phase_hint(
                job_id, f"Planning ({turns_used}/{max_turns})"[:48]
            )

            # Stream and parse model output incrementally.
            dedup = StreamDeduplicator()
            raw_lines: list[str] = []
            try:
                async with asyncio.timeout(max(1.0, deadline - time.monotonic())):
                    req = PlanRequest(
                        system_prompt=sys_prompt,
                        history=(TurnEntry("user", turn_prompt),),
                        screenshots=images,
                        output_token_limit=loop_cfg.max_tokens,
                    )
                    async for chunk in self.provider.stream_plan(req):
                        if isinstance(chunk, IndexedDelta):
                            raw_lines.extend(
                                dedup.push_indexed(chunk.text, chunk.offset, chunk.attempt)
                            )
                        else:
                            raw_lines.extend(dedup.push_text(chunk))
                    raw_lines.extend(dedup.finish())
            except TimeoutError:
                res = JobResult(
                    job_id=job_id,
                    phase="timed_out",
                    error_code=ErrorCode.PROVIDER_TIMEOUT.value,
                    error="provider stream exceeded job wall-clock budget",
                    turns=turns_used,
                )
                await self.transport.emit_job_state(res)
                return res
            except StreamDivergenceError as exc:
                res = JobResult(
                    job_id=job_id,
                    phase="failed",
                    error_code=ErrorCode.PROVIDER_BAD_OUTPUT.value,
                    error=str(exc),
                    turns=turns_used,
                )
                await self.transport.emit_job_state(res)
                return res
            except ProviderFailure as exc:
                if (
                    exc.code is ErrorCode.PROVIDER_BAD_OUTPUT
                    and not retry_plain
                    and turns_used < max_turns
                ):
                    retry_plain = True
                    feedback.append("Previous reply was unreadable; emit plain command lines only.")
                    continue
                await self.transport.emit_fault(
                    exc.code, exc.message, recoverable=exc.recoverable, job_id=job_id
                )
                res = JobResult(
                    job_id=job_id,
                    phase="failed",
                    error_code=exc.code.value,
                    error=exc.message,
                    turns=turns_used,
                )
                await self.transport.emit_job_state(res)
                return res

            commands: list[ParsedCommand] = []
            parse_errors: list[str] = []
            for raw in raw_lines:
                try:
                    cmd = parse_line(
                        raw,
                        coord_space=coord_space,
                        frame_w=curr_frame.width,
                        frame_h=curr_frame.height,
                    )
                except GrammarError as exc:
                    parse_errors.append(str(exc))
                    continue
                if cmd is None:
                    continue
                commands.append(cmd)
                if cmd.kind == "done":
                    # Any lines emitted after `done` in the same turn are ignored.
                    break

            if not commands:
                if parse_errors:
                    feedback.append("Grammar error(s): " + "; ".join(parse_errors[:3]))
                    if not retry_plain and turns_used < max_turns:
                        retry_plain = True
                        continue
                res = JobResult(
                    job_id=job_id,
                    phase="failed",
                    error_code=ErrorCode.PROVIDER_BAD_OUTPUT.value,
                    error="model returned no valid commands",
                    turns=turns_used,
                )
                await self.transport.emit_job_state(res)
                return res

            # Execute parsed commands with mode, safety, typing, tab, and loop guards.
            os_cmds: list[ParsedCommand] = []
            ink_items: list[dict[str, Any]] = []
            answer_text: str | None = None
            say_text: str | None = None
            done_cmd: ParsedCommand | None = None
            skipped_mutating = False
            saw_clear_prep = False
            saw_retype = False
            saw_return = False

            for cmd in commands:
                if cmd.kind == "note":
                    continue
                if cmd.kind == "zoom":
                    zoom_requested = True
                    continue
                if cmd.kind == "clear":
                    if mode != "answer":
                        await self.transport.emit_ink_update("clear")
                    continue
                if cmd.kind == "remove":
                    if mode != "answer":
                        await self.transport.emit_ink_update(
                            "remove", items=[{"item_id": cmd.args["item_id"]}]
                        )
                    continue
                if cmd.is_drawing:
                    if mode == "answer":
                        feedback.append("answer mode omits geometric overlay drawings")
                        continue
                    if mode == "guide" and len(ink_items) >= MAX_GUIDE_DRAWINGS_PER_TURN:
                        continue
                    verdict = self.safety.check_overlay(cmd.args.get("label", ""))
                    if not verdict.allowed:
                        feedback.append(f"overlay blocked: {verdict.reason}")
                        skipped_mutating = True
                        continue
                    ink_seq += 1
                    item = to_ink_item(cmd, f"d_{ink_seq}", curr_frame.width, curr_frame.height)
                    if verdict.sanitized_text is not None and "label" in item:
                        item["label"] = verdict.sanitized_text
                    ink_items.append(item)
                    continue
                if cmd.kind == "answer":
                    verdict = self.safety.check_overlay(cmd.args["text"])
                    if not verdict.allowed:
                        feedback.append(f"answer blocked: {verdict.reason}")
                        continue
                    answer_text = verdict.sanitized_text or cmd.args["text"]
                    continue
                if cmd.kind == "say":
                    verdict = self.safety.check_overlay(cmd.args["text"])
                    if verdict.allowed:
                        say_text = verdict.sanitized_text or cmd.args["text"]
                    continue
                if cmd.kind == "done":
                    done_cmd = cmd
                    break
                if cmd.is_os_action or cmd.kind == "wait":
                    if mode != "drive":
                        feedback.append(f"mode_read_only: {cmd.kind} refused in {mode} mode")
                        skipped_mutating = True
                        continue
                    if len(os_cmds) < MAX_NON_DRAWING_DRIVE_STEPS:
                        os_cmds.append(cmd)

            # Publish overlay updates / answer / note.
            if ink_items:
                await self.transport.emit_ink_update("add", items=ink_items)
            if answer_text is not None:
                await self.transport.emit_ink_update("answer", answer_text=answer_text)
                await self.transport.emit_assistant_note(job_id, "answer", answer_text)
            if say_text is not None and not os_cmds and done_cmd is None and not zoom_requested:
                is_question = "?" in say_text or answer_text is None
                if is_question:
                    await self.transport.emit_assistant_note(
                        job_id, "question", say_text, expects_reply=True
                    )
                    res = JobResult(
                        job_id=job_id,
                        phase="asked",
                        summary=say_text,
                        turns=turns_used,
                    )
                    await self.transport.emit_job_state(res)
                    return res
            elif say_text is not None:
                await self.transport.emit_assistant_note(job_id, "progress", say_text)

            # Read-only modes complete in 1 turn unless `zoom` was requested.
            if mode in ("guide", "answer"):
                if zoom_requested and turns_used < max_turns:
                    prev_frame = curr_frame
                    continue
                summary = (answer_text or say_text or "Done")[:200]
                self._record_history(prompt, summary)
                res = JobResult(
                    job_id=job_id,
                    phase="completed",
                    summary=summary,
                    turns=turns_used,
                    verified=True,
                )
                await self.transport.emit_job_state(res)
                if self._on_job_complete is not None:
                    await self._on_job_complete(prompt, summary)
                return res

            # Drive mode: check loop guards BEFORE dispatching mutating actions.
            mutating = [c for c in os_cmds if c.is_os_action]
            if mutating:
                sig = canonical_action_signature(mutating)
                if sig and sig == last_sig and last_action_no_change:
                    identical_streak += 1
                    if identical_streak >= loop_cfg.max_identical_turns:
                        res = JobResult(
                            job_id=job_id,
                            phase="stuck",
                            error_code=ErrorCode.LOOP_DETECTED.value,
                            error="repeated identical action with no screen change",
                            turns=turns_used,
                        )
                        await self.transport.emit_job_state(res)
                        return res
                    feedback.append(
                        "WARNING: identical action already produced no change; "
                        "adjust coordinates or try a different approach."
                    )
                else:
                    last_sig = sig
                    identical_streak = 0 if not last_action_no_change else identical_streak

                # Verify typing split: split `type` + `press return` in drive mode.
                if loop_cfg.verify_typing:
                    split_cmds: list[ParsedCommand] = []
                    for idx, cmd in enumerate(os_cmds):
                        split_cmds.append(cmd)
                        if (
                            cmd.kind == "type"
                            and len(cmd.args["text"]) > 3
                            and any(_is_return_key_cmd(nxt) for nxt in os_cmds[idx + 1 :])
                        ):
                            pending_typed_check = {
                                "expected": cmd.args["text"],
                                "submitted": False,
                                "retries": type_retries,
                            }
                            feedback.append(
                                "Batch split after `type` to verify text before pressing Return."
                            )
                            break
                    os_cmds = split_cmds
                    mutating = [c for c in os_cmds if c.is_os_action]

                # Track typo repair attempts if a typing check was already active.
                for cmd in mutating:
                    if _is_clear_and_retype_prep(cmd):
                        saw_clear_prep = True
                    if cmd.kind == "type":
                        saw_retype = True
                    if _is_return_key_cmd(cmd):
                        saw_return = True

                if pending_typed_check is not None and saw_retype and saw_clear_prep:
                    type_retries += 1
                    if type_retries > loop_cfg.max_type_retries:
                        res = JobResult(
                            job_id=job_id,
                            phase="stuck",
                            error_code=ErrorCode.LOOP_DETECTED.value,
                            error=(
                                f"typing still mismatched after {loop_cfg.max_type_retries} retries"
                            ),
                            turns=turns_used,
                        )
                        await self.transport.emit_job_state(res)
                        return res
                    pending_typed_check["retries"] = type_retries
                elif pending_typed_check is not None and saw_return and not saw_retype:
                    pending_typed_check = None
                    type_retries = 0

                # Safety gate + tab budget enforcement.
                approved_steps: list[dict[str, Any]] = []
                batch_seq += 1
                batch_id = f"bat_{batch_seq}"
                local_tabs = 0
                for step_idx, cmd in enumerate(os_cmds, start=1):
                    if _is_tab_or_window_chord(cmd) or (
                        cmd.kind == "open"
                        and str(cmd.args.get("target", ""))
                        .lower()
                        .startswith(("http://", "https://"))
                    ):
                        if tabs_used + local_tabs >= tab_budget:
                            skipped_mutating = True
                            feedback.append(
                                f"tab_limit_reached: budget {tab_budget} reached; "
                                "reuse current tab (`press ctrl+l`) instead of opening another."
                            )
                            await self.transport.emit_fault(
                                ErrorCode.TAB_LIMIT_REACHED,
                                f"new tab/window limit ({tab_budget}) reached",
                                recoverable=True,
                                job_id=job_id,
                            )
                            break
                        local_tabs += 1

                    step_dict = to_action_step(cmd, f"st_{step_idx}")
                    if cmd.is_os_action:
                        verdict = self.safety.check_step(step_dict["kind"], step_dict["args"])
                        if verdict.decision is RiskDecision.DENY:
                            skipped_mutating = True
                            feedback.append(f"safety_blocked: {verdict.reason}")
                            await self.transport.emit_fault(
                                ErrorCode.SAFETY_BLOCKED,
                                verdict.reason,
                                recoverable=True,
                                job_id=job_id,
                            )
                            break
                        if verdict.decision is RiskDecision.CONFIRM:
                            allowed = await self.transport.request_approval(
                                job_id,
                                f"{cmd.kind} ({verdict.category})",
                                verdict.category,
                            )
                            if not allowed:
                                res = JobResult(
                                    job_id=job_id,
                                    phase="halted",
                                    error_code=ErrorCode.APPROVAL_DENIED.value,
                                    error="user denied or approval expired",
                                    turns=turns_used,
                                )
                                await self.transport.emit_job_state(res)
                                return res
                    approved_steps.append(step_dict)

                if approved_steps:
                    # Record pending_typed_check if we typed without returning.
                    typed_cmds = [c for c in os_cmds if c.kind == "type"]
                    if typed_cmds and not saw_return and loop_cfg.verify_typing:
                        pending_typed_check = {
                            "expected": typed_cmds[-1].args["text"],
                            "submitted": False,
                            "retries": type_retries,
                        }
                    outcomes = await self.transport.emit_action_batch(
                        job_id,
                        batch_id,
                        (curr_frame.width, curr_frame.height),
                        approved_steps,
                    )
                    tabs_used += local_tabs
                    max_posted_ms = 0
                    for out in outcomes:
                        ok = bool(out.get("ok"))
                        status_txt = "ok" if ok else f"error:{out.get('error_code')}"
                        recent_outcomes.append(f"{out.get('step_id')}: {status_txt}")
                        posted = out.get("posted_ms")
                        if isinstance(posted, int) and posted > max_posted_ms:
                            max_posted_ms = posted
                        if not ok:
                            skipped_mutating = True
                            feedback.append(f"step failed: {out.get('error_code')}")

                    # Adaptive settle before requesting verification frame so we never
                    # compare against a stale pre-render screenshot.
                    if self._post_action_settle_s is not None:
                        settle_s = max(0.0, self._post_action_settle_s)
                    else:
                        needs_long_settle = any(
                            step["kind"] in ("launch_target", "open", "click")
                            or (
                                step["kind"] == "key_chord"
                                and any(
                                    str(k).lower() == "return"
                                    for k in (step.get("args") or {}).get("keys", ())
                                )
                            )
                            for step in approved_steps
                        )
                        settle_s = 0.28 if needs_long_settle else 0.10
                    if settle_s > 0.0:
                        await asyncio.sleep(settle_s)

                    verify_after_ms = max(max_posted_ms, int(time.time() * 1000))
                    # Request fresh post-action frame and measure screen change.
                    await self.transport.request_frame(job_id, "verify")
                    post_frame = await self.transport.get_latest_frame(
                        min_captured_ms=verify_after_ms,
                        timeout_s=self.config.app_response_timeout_s,
                    )
                    post_snap = self.transport.host_snapshot()
                    post_win_sig = _window_sig(post_snap)

                    if (
                        last_window_count is not None
                        and post_snap.window_count is not None
                        and post_snap.window_count > last_window_count
                        and local_tabs == 0
                    ):
                        tabs_used += post_snap.window_count - last_window_count
                    last_window_count = post_snap.window_count

                    pixel_delta = (
                        self._change_scorer(curr_frame.jpeg, post_frame.jpeg)
                        if post_frame is not None
                        else 0.0
                    )
                    changed = (pixel_delta >= CHANGE_MAD_THRESHOLD) or (
                        post_win_sig != prev_win_sig
                    )
                    prev_win_sig = post_win_sig
                    prev_frame = curr_frame

                    if changed:
                        last_action_no_change = False
                        identical_streak = 0
                        no_change_streak = 0
                        scroll_stall_streak = 0
                        cycle_sigs.clear()
                    else:
                        last_action_no_change = True
                        no_change_streak += 1
                        if sig:
                            cycle_sigs.append(sig)
                        if all(c.kind == "scroll" for c in mutating):
                            scroll_stall_streak += 1
                            if scroll_stall_streak >= 4:
                                res = JobResult(
                                    job_id=job_id,
                                    phase="stuck",
                                    error_code=ErrorCode.LOOP_DETECTED.value,
                                    error="scroll stalled without visible change",
                                    turns=turns_used,
                                )
                                await self.transport.emit_job_state(res)
                                return res
                            if scroll_stall_streak >= 3:
                                feedback.append(
                                    "scroll stalled 3 times; try search (`ctrl+f`) or inspect page."
                                )
                        if _has_alternating_cycle(list(cycle_sigs)):
                            res = JobResult(
                                job_id=job_id,
                                phase="stuck",
                                error_code=ErrorCode.LOOP_DETECTED.value,
                                error="alternating action cycle detected with no progress",
                                turns=turns_used,
                            )
                            await self.transport.emit_job_state(res)
                            return res
                        if no_change_streak >= 3:
                            res = JobResult(
                                job_id=job_id,
                                phase="stuck",
                                error_code=ErrorCode.LOOP_DETECTED.value,
                                error="3 consecutive mutating turns produced no visible change",
                                turns=turns_used,
                            )
                            await self.transport.emit_job_state(res)
                            return res
                        feedback.append(
                            "no_visible_change: last action did not alter pixels or active window."
                        )

            # Check `done` gate.
            if done_cmd is not None:
                summary = done_cmd.args["summary"]
                if pending_typed_check is not None:
                    feedback.append(
                        "Cannot mark done while typed text verification is still pending."
                    )
                    continue
                if skipped_mutating:
                    feedback.append(
                        "Cannot mark done on a turn where a mutating step was blocked or failed."
                    )
                    continue
                if last_action_no_change:
                    feedback.append(
                        "Cannot mark done immediately after an action with no visible change."
                    )
                    continue
                self._record_history(prompt, summary)
                await self.transport.emit_assistant_note(job_id, "done", summary)
                res = JobResult(
                    job_id=job_id,
                    phase="completed",
                    summary=summary,
                    turns=turns_used,
                    verified=True,
                )
                await self.transport.emit_job_state(res)
                if self._on_job_complete is not None:
                    await self._on_job_complete(prompt, summary)
                return res

            prev_frame = curr_frame

    def _record_history(self, prompt: str, summary: str) -> None:
        self._session_history.append((time.monotonic(), prompt, summary))
        if len(self._session_history) > MAX_SESSION_HISTORY_ITEMS:
            del self._session_history[: len(self._session_history) - MAX_SESSION_HISTORY_ITEMS]


def new_job_id() -> str:
    return f"job_{uuid.uuid4().hex[:10]}"


__all__ = [
    "CHANGE_MAD_THRESHOLD",
    "AgentLoop",
    "HostSnapshot",
    "JobResult",
    "LoopTransport",
    "detect_requested_tab_budget",
    "frame_change_score",
    "new_job_id",
]
