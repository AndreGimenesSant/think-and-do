"""Integration tests for `brain.sock` server (`0600`), steering, approvals, and CLI."""

from __future__ import annotations

import asyncio
import base64
import io
import os
import stat
from pathlib import Path
from typing import Any

from PIL import Image

from think_and_do.cli import main as cli_main
from think_and_do.config import load_config_from_mapping
from think_and_do.protocol import (
    build_envelope,
    decode_envelope,
    read_ndjson_line_async,
    write_ndjson_line_async,
)
from think_and_do.providers.fake import FakePlanAdapter
from think_and_do.safety.lock import ActorLock
from think_and_do.server import BrainServer


def _tiny_jpeg_b64() -> str:
    img = Image.new("RGB", (64, 64), (20, 40, 80))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_brain_sock_unconfigured_and_drive_roundtrip(tmp_path: Path) -> None:
    rt = tmp_path / "rt"
    (rt / "ephemeral-frames").mkdir(parents=True, mode=0o700)
    (rt / "ephemeral-frames" / "stale.jpg").write_bytes(b"old")
    rt.chmod(0o700)

    cfg_empty = load_config_from_mapping({"provider": ""}, env={})

    async def run_unconfigured() -> None:
        server = BrainServer(cfg_empty, runtime_dir=rt)
        await server.start()
        try:
            sock_path = rt / "brain.sock"
            assert stat.S_IMODE(os.lstat(sock_path).st_mode) == 0o600
            # Startup swept ephemeral-frames.
            assert list((rt / "ephemeral-frames").iterdir()) == []

            r, w = await asyncio.open_unix_connection(str(sock_path))
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "open_session",
                    {
                        "client_name": "test/1",
                        "mode": "guide",
                        "drive_permitted": False,
                        "capabilities": ["ink"],
                        "displays": [
                            {
                                "id": 1,
                                "origin_x": 0,
                                "origin_y": 0,
                                "logical_w": 1280,
                                "logical_h": 832,
                                "scale": 2.0,
                            }
                        ],
                    },
                    msg_id="m1",
                    ts=1,
                ),
            )
            ready = decode_envelope((await read_ndjson_line_async(r)) or b"")
            assert ready.msg == "session_ready"

            # Refuses switch_mode to drive without drive_permitted.
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "switch_mode",
                    {"mode": "drive"},
                    sid=ready.body["session_id"],
                    msg_id="m2",
                    ts=2,
                ),
            )
            fault_drv = decode_envelope((await read_ndjson_line_async(r)) or b"")
            assert fault_drv.msg == "fault" and fault_drv.body["code"] == "drive_not_permitted"

            # Submitting prompt with empty provider emits provider_unconfigured + failed.
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "user_prompt",
                    {"text": "explain screen", "source": "cli"},
                    sid=ready.body["session_id"],
                    msg_id="m3",
                    ts=3,
                ),
            )
            f_unc = decode_envelope((await read_ndjson_line_async(r)) or b"")
            st_fail = decode_envelope((await read_ndjson_line_async(r)) or b"")
            assert f_unc.msg == "fault" and f_unc.body["code"] == "provider_unconfigured"
            assert st_fail.msg == "job_state" and st_fail.body["phase"] == "failed"

            w.close()
            await w.wait_closed()
        finally:
            await server.close()

    asyncio.run(run_unconfigured())


def test_brain_sock_approval_replace_and_emergency_stop(tmp_path: Path) -> None:
    rt = tmp_path / "rt2"
    cfg = load_config_from_mapping(
        {"provider": "fake:demo", "safety": {"confirmations": False, "confirm_close_quit": True}},
        env={},
    )
    fake_prov = FakePlanAdapter(turns=[['press ctrl+w\ndone "closed"\n']])

    async def run() -> None:
        server = BrainServer(
            cfg,
            runtime_dir=rt,
            provider_factory=lambda _c: fake_prov,
            actor_lock_factory=lambda: ActorLock(tmp_path / "acting.lock"),
        )
        await server.start()
        try:
            r, w = await asyncio.open_unix_connection(str(rt / "brain.sock"))
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "open_session",
                    {
                        "client_name": "test/1",
                        "mode": "drive",
                        "drive_permitted": True,
                        "capabilities": ["virtual_input"],
                        "displays": [
                            {
                                "id": 1,
                                "origin_x": 0,
                                "origin_y": 0,
                                "logical_w": 1280,
                                "logical_h": 832,
                                "scale": 2.0,
                            }
                        ],
                    },
                    msg_id="m1",
                    ts=1,
                ),
            )
            ready = decode_envelope((await read_ndjson_line_async(r)) or b"")
            sid = ready.body["session_id"]

            await write_ndjson_line_async(
                w,
                build_envelope(
                    "screen_frame",
                    {
                        "seq": 1,
                        "display_id": 1,
                        "width": 64,
                        "height": 64,
                        "logical_w": 1280,
                        "logical_h": 832,
                        "captured_ms": 1000,
                        "reason": "initial",
                        "mime": "image/jpeg",
                        "data_b64": _tiny_jpeg_b64(),
                    },
                    sid=sid,
                    msg_id="m2",
                    ts=2,
                ),
            )
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "user_prompt",
                    {"text": "close tab", "source": "cli"},
                    sid=sid,
                    msg_id="m3",
                    ts=3,
                ),
            )

            saw_apr = False
            saw_halted = False
            for _ in range(12):
                ev = decode_envelope((await read_ndjson_line_async(r)) or b"")
                if ev.msg == "approval_prompt":
                    saw_apr = True
                    # Deny via approval_response.
                    await write_ndjson_line_async(
                        w,
                        build_envelope(
                            "approval_response",
                            {"approval_id": ev.body["approval_id"], "decision": "deny"},
                            sid=sid,
                            msg_id="m4",
                            ts=4,
                        ),
                    )
                elif ev.msg == "job_state" and ev.body["phase"] == "halted":
                    assert ev.body["error_code"] == "approval_denied"
                    saw_halted = True
                    break

            assert saw_apr and saw_halted

            # Ping/pong sanity.
            await write_ndjson_line_async(w, build_envelope("ping", {}, sid=sid, msg_id="m5", ts=5))
            pong = decode_envelope((await read_ndjson_line_async(r)) or b"")
            assert pong.msg == "pong"

            w.close()
            await w.wait_closed()
        finally:
            await server.close()

    asyncio.run(run())


def test_cli_version(capsys: Any) -> None:
    rc = cli_main(["version"])
    assert rc == 0
    assert "tad.ipc/1" in capsys.readouterr().out


def test_brain_sock_replace_active_and_emergency_stop(tmp_path: Path) -> None:
    rt = tmp_path / "rt3"
    cfg = load_config_from_mapping({"provider": "fake:demo"}, env={})

    class _SlowProvider(FakePlanAdapter):
        async def stream_plan(self, req):  # type: ignore[override]
            del req
            await asyncio.sleep(5.0)
            yield 'done "never"'

    async def run() -> None:
        server = BrainServer(
            cfg,
            runtime_dir=rt,
            provider_factory=lambda _c: _SlowProvider(),
            actor_lock_factory=lambda: ActorLock(tmp_path / "l_steer.lock"),
        )
        await server.start()
        try:
            r, w = await asyncio.open_unix_connection(str(rt / "brain.sock"))
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "open_session",
                    {
                        "client_name": "test/1",
                        "mode": "guide",
                        "drive_permitted": False,
                        "capabilities": ["ink"],
                        "displays": [
                            {
                                "id": 1,
                                "origin_x": 0,
                                "origin_y": 0,
                                "logical_w": 1280,
                                "logical_h": 832,
                                "scale": 2.0,
                            }
                        ],
                    },
                    msg_id="m1",
                    ts=1,
                ),
            )
            ready = decode_envelope((await read_ndjson_line_async(r)) or b"")
            sid = ready.body["session_id"]
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "screen_frame",
                    {
                        "seq": 1,
                        "display_id": 1,
                        "width": 64,
                        "height": 64,
                        "logical_w": 1280,
                        "logical_h": 832,
                        "captured_ms": 1000,
                        "reason": "initial",
                        "mime": "image/jpeg",
                        "data_b64": _tiny_jpeg_b64(),
                    },
                    sid=sid,
                    msg_id="m2",
                    ts=2,
                ),
            )
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "user_prompt", {"text": "first", "source": "cli"}, sid=sid, msg_id="m3", ts=3
                ),
            )
            await asyncio.sleep(0.05)
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "user_prompt",
                    {"text": "second", "source": "voice", "replace_active": True},
                    sid=sid,
                    msg_id="m4",
                    ts=4,
                ),
            )
            saw_replaced = False
            saw_halted = False
            for _ in range(10):
                ev = decode_envelope(
                    (await asyncio.wait_for(read_ndjson_line_async(r), timeout=5.0)) or b""
                )
                if ev.msg == "job_state" and ev.body["phase"] == "replaced":
                    assert ev.body["replaced_by"]
                    saw_replaced = True
                    await write_ndjson_line_async(
                        w,
                        build_envelope(
                            "emergency_stop", {"source": "shortcut"}, sid=sid, msg_id="m5", ts=5
                        ),
                    )
                elif ev.msg == "job_state" and ev.body["phase"] == "halted":
                    saw_halted = True
                    break
            assert saw_replaced and saw_halted
            w.close()
            await w.wait_closed()
        finally:
            await server.close()

    asyncio.run(run())


def test_large_screen_frame_and_accented_quoted_prompt_fragmented(tmp_path: Path) -> None:
    """Ensure >250 KiB base64 screen_frame + accented/quoted prompt never fail JSON framing."""
    from think_and_do.protocol import encode_message

    seen_prompts: list[str] = []
    seen_frames: list[int] = []

    class CaptureProvider:
        name = "fake:capture"
        supports_images = True
        coordinate_space = "norm1000"

        async def stream_plan(self, req: Any):
            seen_prompts.append(req.history[-1].text)
            seen_frames.append(len(req.screenshots[0].jpeg))
            yield 'done "ok"\n'

    async def run() -> None:
        cfg = load_config_from_mapping(
            {"provider": "fake:capture", "safety": {"drive_allowed": False}},
            env={},
        )
        server = BrainServer(
            cfg,
            runtime_dir=tmp_path / "rt",
            provider_factory=lambda _c: CaptureProvider(),
        )
        await server.start()
        try:
            r, w = await asyncio.open_unix_connection(str(server.paths.brain_sock), limit=2**21)
            await write_ndjson_line_async(
                w,
                build_envelope(
                    "open_session",
                    {
                        "client_name": "frag-test",
                        "mode": "answer",
                        "drive_permitted": False,
                        "confirmations": None,
                        "capabilities": ["answer_card"],
                        "displays": [
                            {
                                "id": 1,
                                "origin_x": 0.0,
                                "origin_y": 0.0,
                                "logical_w": 1280.0,
                                "logical_h": 832.0,
                                "scale": 1.0,
                            }
                        ],
                    },
                    msg_id="f1",
                    ts=1,
                ),
            )
            ready = decode_envelope(
                (await asyncio.wait_for(read_ndjson_line_async(r), timeout=5.0)) or b""
            )
            sid = ready.body["session_id"]

            raw_jpeg = b"\xff\xd8\xff\xe0" + (b"\x42" * 240_000) + b"\xff\xd9"
            b64 = base64.b64encode(raw_jpeg).decode("ascii")
            assert len(b64) > 300_000
            frame_wire = encode_message(
                build_envelope(
                    "screen_frame",
                    {
                        "seq": 1,
                        "display_id": 1,
                        "width": 1280,
                        "height": 832,
                        "logical_w": 1280.0,
                        "logical_h": 832.0,
                        "captured_ms": 1000,
                        "reason": "initial",
                        "mime": "image/jpeg",
                        "data_b64": b64,
                        "cursor": {"x": 10.0, "y": 20.0},
                    },
                    sid=sid,
                    msg_id="f2",
                    ts=2,
                )
            )
            prompt_text = 'ei, abra "configurações" — ação rápida, por favor!'
            prompt_wire = encode_message(
                build_envelope(
                    "user_prompt",
                    {
                        "text": prompt_text,
                        "source": "handsfree",
                        "replace_active": False,
                        "chained_from": None,
                    },
                    sid=sid,
                    msg_id="f3",
                    ts=3,
                )
            )
            combined = frame_wire + prompt_wire
            # Write in 16 KiB chunks to simulate fragmented kernel socket delivery.
            for off in range(0, len(combined), 16_384):
                w.write(combined[off : off + 16_384])
                await w.drain()
                await asyncio.sleep(0.002)

            got_done = False
            for _ in range(10):
                line = await asyncio.wait_for(read_ndjson_line_async(r), timeout=5.0)
                assert line is not None
                ev = decode_envelope(line)
                assert ev.msg != "fault", f"unexpected fault: {ev.body}"
                if ev.msg == "job_state" and ev.body["phase"] == "completed":
                    got_done = True
                    break
            assert got_done
            assert seen_frames == [len(raw_jpeg)]
            assert prompt_text in seen_prompts[0]
            w.close()
            await w.wait_closed()
        finally:
            await server.close()

    asyncio.run(run())
