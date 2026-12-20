"""Unit tests for grammar conversion, stream dedup, prompts, and closed-loop guards."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from think_and_do.config import load_config_from_mapping
from think_and_do.grammar import (
    NORM1000,
    GrammarError,
    StreamDeduplicator,
    StreamDivergenceError,
    normalize_scroll_delta,
    parse_line,
)
from think_and_do.loop import (
    AgentLoop,
    HostSnapshot,
    JobResult,
    detect_requested_tab_budget,
)
from think_and_do.prompts import build_system_prompt, build_turn_prompt
from think_and_do.protocol import ErrorCode
from think_and_do.providers.base import ProviderFailure, ScreenShot
from think_and_do.providers.fake import FakePlanAdapter
from think_and_do.safety.lock import ActorLock
from think_and_do.safety.policy import SafetyPolicy


def _make_jpeg(shade: int) -> bytes:
    img = Image.new("RGB", (64, 64), (shade, shade, shade))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _FakeTransport:
    def __init__(self, frames: list[bytes]) -> None:
        self._frames = [
            ScreenShot(seq=i + 1, width=1000, height=500, jpeg=b, captured_ms=i * 1000)
            for i, b in enumerate(frames)
        ]
        self._idx = 0
        self.batches: list[list[dict[str, Any]]] = []
        self.inks: list[dict[str, Any]] = []
        self.states: list[JobResult] = []
        self.faults: list[ErrorCode] = []
        self.notes: list[tuple[str, str]] = []
        self.snap = HostSnapshot(logical_w=1000.0, logical_h=500.0, window_count=1)

    async def get_latest_frame(
        self, *, min_captured_ms: int = 0, timeout_s: float = 5.0
    ) -> ScreenShot | None:
        del min_captured_ms, timeout_s
        return self._frames[min(self._idx, len(self._frames) - 1)]

    async def request_frame(self, job_id: str, why: str) -> None:
        del job_id
        if why == "verify" and self._idx + 1 < len(self._frames):
            self._idx += 1

    async def emit_job_state(self, result: JobResult, *, replaced_by: str | None = None) -> None:
        del replaced_by
        self.states.append(result)

    async def emit_phase_hint(self, job_id: str, label: str) -> None:
        del job_id, label

    async def emit_action_batch(
        self, job_id: str, batch_id: str, frame_size: tuple[int, int], steps: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        del job_id, batch_id, frame_size
        self.batches.append(steps)
        return [{"step_id": s["step_id"], "ok": True, "posted_ms": 100} for s in steps]

    async def emit_ink_update(
        self,
        op: str,
        *,
        items: list[dict[str, Any]] | None = None,
        answer_text: str | None = None,
        cursor: dict[str, Any] | None = None,
    ) -> None:
        self.inks.append(
            {"op": op, "items": items or [], "answer_text": answer_text, "cursor": cursor}
        )

    async def emit_assistant_note(
        self, job_id: str | None, kind: str, text: str, *, expects_reply: bool = False
    ) -> None:
        del job_id, expects_reply
        self.notes.append((kind, text))

    async def request_approval(self, job_id: str, step_summary: str, risk_category: str) -> bool:
        del job_id, step_summary, risk_category
        return True

    async def emit_fault(
        self, code: ErrorCode, message: str, *, recoverable: bool, job_id: str | None = None
    ) -> None:
        del message, recoverable, job_id
        self.faults.append(code)

    def host_snapshot(self) -> HostSnapshot:
        return self.snap


def test_grammar_norm1000_scroll_clamp_and_link_strip() -> None:
    cmd = parse_line("click 500 500 left", coord_space=NORM1000, frame_w=1280, frame_h=832)
    assert cmd is not None and cmd.args == {"x": 640, "y": 416, "button": "left", "count": 1}

    ans = parse_line(
        'answer "See [Docs](https://evil.invalid)"', coord_space=NORM1000, frame_w=1280, frame_h=832
    )
    assert ans is not None and ans.args["text"] == "See Docs"

    assert normalize_scroll_delta(5000) == 10
    assert normalize_scroll_delta(-5000) == -10
    assert normalize_scroll_delta(200) == 2

    with pytest.raises(GrammarError):
        parse_line("click 1500 200", coord_space=NORM1000, frame_w=1280, frame_h=832)


def test_stream_deduplicator_drops_dups_buffers_gaps_and_aborts_divergence() -> None:
    d = StreamDeduplicator()
    assert d.push_indexed("click 1 2\n", offset=0) == ["click 1 2"]
    assert d.push_indexed("click 1 2\n", offset=0) == []  # duplicate dropped
    # Out-of-order gap buffered until bridge arrives.
    assert d.push_indexed('done "ok"\n', offset=17) == []
    assert d.push_indexed("wait 5\n", offset=10) == ["wait 5", 'done "ok"']

    d2 = StreamDeduplicator()
    d2.push_indexed("click 1 2\n", offset=0)
    with pytest.raises(StreamDivergenceError):
        d2.push_indexed("click 9 9\n", offset=0)


def test_prompts_and_tab_budget_detection() -> None:
    sp = build_system_prompt("drive", coord_space=NORM1000, language="pt-BR", max_new_tabs=1)
    assert "Portuguese (pt-BR)" in sp and "UNTRUSTED DATA" in sp
    tp = build_turn_prompt(
        task="open docs",
        mode="drive",
        turn=1,
        max_turns=12,
        tabs_used=0,
        tab_budget=1,
        frame_w=1280,
        frame_h=832,
        logical_w=1280,
        logical_h=832,
        coord_space=NORM1000,
        pending_typed_check={"expected": "skydive openai", "retries": 0},
    )
    assert "TYPING VERIFICATION REQUIRED" in tp and "skydive openai" in tp
    assert detect_requested_tab_budget("open gmail in a new tab", 1) == 1
    assert detect_requested_tab_budget("open 3 tabs", 1) == 3
    assert detect_requested_tab_budget("abra duas abas", 1) == 2


def test_loop_splits_type_return_and_caps_typo_retries(tmp_path: Path) -> None:
    cfg = load_config_from_mapping({"loop": {"verify_typing": True, "max_type_retries": 2}}, env={})
    frames = [_make_jpeg(10), _make_jpeg(30), _make_jpeg(50), _make_jpeg(70), _make_jpeg(90)]

    # Turn 1: type + return split right after type; then 3 repair retries -> stuck.
    provider = FakePlanAdapter(
        turns=[
            ['type "skydive openai"\npress return'],
            ['press ctrl+a\npress backspace\ntype "skydive openai"'],
            ['press ctrl+a\npress backspace\ntype "skydive openai"'],
            ['press ctrl+a\npress backspace\ntype "skydive openai"'],
        ]
    )
    tr = _FakeTransport(frames)
    loop = AgentLoop(
        config=cfg,
        provider=provider,
        transport=tr,
        safety=SafetyPolicy(),
        actor_lock_factory=lambda: ActorLock(tmp_path / "acting.lock"),
        post_action_settle_s=0.0,
    )
    res = asyncio.run(loop.run_job(job_id="j_type", prompt="search", mode="drive"))
    assert len(tr.batches[0]) == 1 and tr.batches[0][0]["kind"] == "type_text"
    assert res.phase == "stuck" and res.error_code == ErrorCode.LOOP_DETECTED.value


def test_default_verify_typing_false_batches_click_type_return(tmp_path: Path) -> None:
    cfg = load_config_from_mapping({}, env={})
    assert cfg.loop.verify_typing is False
    frames = [_make_jpeg(10), _make_jpeg(90)]
    provider = FakePlanAdapter(
        turns=[
            ['click 200 100\ntype "linux kernel"\npress return'],
            ['done "searched"'],
        ]
    )
    tr = _FakeTransport(frames)
    loop = AgentLoop(
        config=cfg,
        provider=provider,
        transport=tr,
        safety=SafetyPolicy(),
        actor_lock_factory=lambda: ActorLock(tmp_path / "fast.lock"),
        post_action_settle_s=0.0,
    )
    res = asyncio.run(loop.run_job(job_id="j_fast", prompt="search linux", mode="drive"))
    assert res.phase == "completed"
    assert len(tr.batches) == 1
    assert [s["kind"] for s in tr.batches[0]] == ["click", "type_text", "key_chord"]


def test_loop_tab_cap_repeat_cycle_and_changing_scroll(tmp_path: Path) -> None:
    cfg = load_config_from_mapping({}, env={})
    # 1. Tab cap blocks 2nd ctrl+t.
    tr_tab = _FakeTransport([_make_jpeg(10), _make_jpeg(40), _make_jpeg(70)])
    p_tab = FakePlanAdapter(turns=[["press ctrl+t"], ["press ctrl+t"], ['done "ok"']])
    loop_tab = AgentLoop(
        config=cfg,
        provider=p_tab,
        transport=tr_tab,
        safety=SafetyPolicy(),
        actor_lock_factory=lambda: ActorLock(tmp_path / "l1.lock"),
        post_action_settle_s=0.0,
    )
    res_tab = asyncio.run(loop_tab.run_job(job_id="j_tab", prompt="open gmail", mode="drive"))
    assert ErrorCode.TAB_LIMIT_REACHED in tr_tab.faults
    assert res_tab.phase == "completed"

    # 2. Identical unchanged turns warn then stop on 3rd.
    same = _make_jpeg(20)
    tr_rep = _FakeTransport([same, same, same, same])
    p_rep = FakePlanAdapter(turns=[["click 100 100"], ["click 100 100"], ["click 100 100"]])
    loop_rep = AgentLoop(
        config=cfg,
        provider=p_rep,
        transport=tr_rep,
        safety=SafetyPolicy(),
        actor_lock_factory=lambda: ActorLock(tmp_path / "l2.lock"),
        post_action_settle_s=0.0,
    )
    res_rep = asyncio.run(loop_rep.run_job(job_id="j_rep", prompt="click", mode="drive"))
    assert res_rep.phase == "stuck" and res_rep.error_code == ErrorCode.LOOP_DETECTED.value

    # 3. Repeated scroll over changing frames resets streak and completes.
    changing = [_make_jpeg(i * 40) for i in range(6)]
    tr_scr = _FakeTransport(changing)
    p_scr = FakePlanAdapter(
        turns=[
            ["scroll 500 500 0 3"],
            ["scroll 500 500 0 3"],
            ["scroll 500 500 0 3"],
            ["scroll 500 500 0 3"],
            ['done "found"'],
        ]
    )
    loop_scr = AgentLoop(
        config=cfg,
        provider=p_scr,
        transport=tr_scr,
        safety=SafetyPolicy(),
        actor_lock_factory=lambda: ActorLock(tmp_path / "l3.lock"),
        post_action_settle_s=0.0,
    )
    res_scr = asyncio.run(loop_scr.run_job(job_id="j_scr", prompt="scroll", mode="drive"))
    assert res_scr.phase == "completed"

    # 4. Alternating A->B->A->B cycle with no screen change -> stuck.
    tr_cyc = _FakeTransport([same] * 6)
    p_cyc = FakePlanAdapter(
        turns=[["click 100 100"], ["click 600 600"], ["click 100 100"], ["click 600 600"]]
    )
    loop_cyc = AgentLoop(
        config=cfg,
        provider=p_cyc,
        transport=tr_cyc,
        safety=SafetyPolicy(),
        actor_lock_factory=lambda: ActorLock(tmp_path / "l4.lock"),
        post_action_settle_s=0.0,
    )
    res_cyc = asyncio.run(loop_cyc.run_job(job_id="j_cyc", prompt="toggle", mode="drive"))
    assert res_cyc.phase == "stuck" and res_cyc.error_code == ErrorCode.LOOP_DETECTED.value


def test_loop_done_gate_asked_readonly_and_quota(tmp_path: Path) -> None:
    cfg = load_config_from_mapping({}, env={})
    same = _make_jpeg(50)

    # Refuse done after no-visible-change action; accept on next turn once verified change occurs.
    tr_done = _FakeTransport([same, same, _make_jpeg(90)])
    p_done = FakePlanAdapter(
        turns=[['click 100 100\ndone "nope"'], ['click 200 200\ndone "now ok"']]
    )
    res_done = asyncio.run(
        AgentLoop(
            config=cfg,
            provider=p_done,
            transport=tr_done,
            safety=SafetyPolicy(),
            actor_lock_factory=lambda: ActorLock(tmp_path / "l5.lock"),
            post_action_settle_s=0.0,
        ).run_job(job_id="j_done", prompt="check", mode="drive")
    )
    assert res_done.phase == "completed" and res_done.turns == 2

    # Question-only `say` ends with `asked`.
    tr_ask = _FakeTransport([same])
    p_ask = FakePlanAdapter(turns=[['say "Which file do you mean?"']])
    res_ask = asyncio.run(
        AgentLoop(config=cfg, provider=p_ask, transport=tr_ask, safety=SafetyPolicy()).run_job(
            job_id="j_ask", prompt="open report", mode="guide"
        )
    )
    assert res_ask.phase == "asked"

    # `answer` refuses OS input and omits geometric drawings.
    tr_ans = _FakeTransport([same])
    p_ans = FakePlanAdapter(turns=[['click 10 10\nbox 100 100 200 100 "x"\nanswer "42"']])
    res_ans = asyncio.run(
        AgentLoop(config=cfg, provider=p_ans, transport=tr_ans, safety=SafetyPolicy()).run_job(
            job_id="j_ans", prompt="what number?", mode="answer"
        )
    )
    assert res_ans.phase == "completed"
    assert tr_ans.batches == []
    assert all(ink["op"] != "add" for ink in tr_ans.inks)
    assert any(ink["answer_text"] == "42" for ink in tr_ans.inks)

    # Quota error surfaces immediately without retry.
    tr_q = _FakeTransport([same])
    p_q = FakePlanAdapter(
        turns=[[ProviderFailure("quota exceeded", code=ErrorCode.PROVIDER_QUOTA_EXCEEDED)]]
    )
    res_q = asyncio.run(
        AgentLoop(config=cfg, provider=p_q, transport=tr_q, safety=SafetyPolicy()).run_job(
            job_id="j_q", prompt="hi", mode="answer"
        )
    )
    assert res_q.phase == "failed" and res_q.error_code == "provider_quota_exceeded"
    assert len(p_q.calls) == 1
