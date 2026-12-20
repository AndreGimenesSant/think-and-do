"""Unit tests for the `tad.ipc/1` protocol codec, validators, NDJSON framing, and peer creds."""

from __future__ import annotations

import asyncio
import base64
import io
import os
import socket
import struct

import pytest

from think_and_do.protocol import (
    BRAIN_MAX_LINE_BYTES,
    CONTROL_MAX_LINE_BYTES,
    HOST_TO_ENGINE_MESSAGES,
    MAX_JPEG_BYTES,
    ErrorCode,
    ProtocolError,
    build_control_reply,
    build_envelope,
    build_fault_envelope,
    decode_control_request,
    decode_envelope,
    encode_message,
    get_peer_uid,
    read_ndjson_line_async,
    read_ndjson_line_sync,
    validate_action_batch,
    validate_ink_update,
    validate_open_session,
    validate_screen_frame,
    validate_user_prompt,
    verify_peer_uid,
    write_ndjson_line_async,
)


def test_envelope_roundtrip_and_forward_compat() -> None:
    env = build_envelope(
        "open_session",
        {
            "client_name": "think-and-do-linux/1.0",
            "mode": "drive",
            "drive_permitted": True,
            "confirmations": False,
            "capabilities": ["ink", "virtual_input"],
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
            "future_optional_field": {"nested": 42},
        },
        msg_id="m_1",
        ts=1766232000000,
    )
    raw = encode_message(env)
    assert raw.endswith(b"\n")
    decoded = decode_envelope(raw, allowed_messages=HOST_TO_ENGINE_MESSAGES)
    assert decoded.v == 1
    assert decoded.msg == "open_session"
    assert decoded.id == "m_1"
    assert decoded.sid is None
    validate_open_session(decoded.body)


def test_version_mismatch_and_unknown_message() -> None:
    bad_ver = b'{"v":2,"msg":"ping","id":"m_1","ts":1,"body":{}}\n'
    with pytest.raises(ProtocolError) as exc:
        decode_envelope(bad_ver)
    assert exc.value.code is ErrorCode.PROTOCOL_MISMATCH
    assert exc.value.recoverable is False

    unknown = b'{"v":1,"msg":"mystery_op","id":"m_2","ts":2,"body":{}}\n'
    with pytest.raises(ProtocolError) as exc2:
        decode_envelope(unknown, allowed_messages=HOST_TO_ENGINE_MESSAGES)
    assert exc2.value.code is ErrorCode.UNKNOWN_MESSAGE
    assert exc2.value.recoverable is True


def test_non_finite_floats_and_embedded_newline_rejected() -> None:
    for raw in (
        b'{"v":1,"msg":"ping","id":"m_1","ts":1,"body":{"x":NaN}}\n',
        b'{"v":1,"msg":"ping","id":"m_1","ts":1,"body":{"x":Infinity}}\n',
        b'{"v":1,"msg":"ping","id":"m_1","ts":1,"body":{"x":"a\nb"}}\n',
        b"[]\n",
    ):
        with pytest.raises(ProtocolError) as exc:
            decode_envelope(raw)
        assert exc.value.code is ErrorCode.INVALID_PAYLOAD


def test_oversized_line_rejected() -> None:
    oversized = b'{"v":1,"msg":"ping","id":"m_1","ts":1,"body":{"s":"' + b"a" * 200 + b'"}}\n'
    with pytest.raises(ProtocolError) as exc:
        decode_envelope(oversized, max_bytes=128)
    assert exc.value.code is ErrorCode.FRAME_TOO_LARGE
    assert exc.value.recoverable is True


def test_control_request_and_reply_validation() -> None:
    req = decode_control_request(
        b'{"v":1,"op":"submit","text":"open mail","source":"voice","replace_active":true}\n'
    )
    assert req["op"] == "submit"

    reply = build_control_reply(ok=True, state={"mode": "drive"}, notes=["ok"])
    assert reply["v"] == 1
    assert encode_message(reply, max_bytes=CONTROL_MAX_LINE_BYTES).endswith(b"\n")

    with pytest.raises(ProtocolError) as bad_ver:
        decode_control_request(b'{"v":9,"op":"status"}\n')
    assert bad_ver.value.code is ErrorCode.PROTOCOL_MISMATCH

    with pytest.raises(ProtocolError) as bad_op:
        decode_control_request(b'{"v":1,"op":"hack"}\n')
    assert bad_op.value.code is ErrorCode.UNKNOWN_MESSAGE

    with pytest.raises(ProtocolError) as bad_mode:
        decode_control_request(b'{"v":1,"op":"switch_mode","mode":"turbo"}\n')
    assert bad_mode.value.code is ErrorCode.INVALID_PAYLOAD

    with pytest.raises(ProtocolError) as bad_apr:
        decode_control_request(b'{"v":1,"op":"approve","approval_id":"apr_1","allow":"yes"}\n')
    assert bad_apr.value.code is ErrorCode.INVALID_PAYLOAD


def test_payload_validators() -> None:
    jpeg = b"\xff\xd8\xff\xe0" + b"0" * 32
    frame_body = {
        "seq": 1,
        "display_id": 1,
        "width": 1280,
        "height": 832,
        "logical_w": 1280,
        "logical_h": 832,
        "captured_ms": 100,
        "reason": "initial",
        "mime": "image/jpeg",
        "data_b64": base64.b64encode(jpeg).decode("ascii"),
        "cursor": {"x": 100, "y": 200},
    }
    assert validate_screen_frame(frame_body) == jpeg

    huge_body = dict(frame_body)
    huge_body["data_b64"] = base64.b64encode(b"0" * (MAX_JPEG_BYTES + 1)).decode("ascii")
    with pytest.raises(ProtocolError) as exc:
        validate_screen_frame(huge_body)
    assert exc.value.code is ErrorCode.FRAME_TOO_LARGE

    validate_user_prompt({"text": "hello", "source": "popup", "replace_active": False})
    validate_action_batch(
        {
            "job_id": "job_1",
            "batch_id": "bat_1",
            "frame_size": [1280, 832],
            "steps": [
                {
                    "step_id": "s1",
                    "kind": "click",
                    "args": {"x": 10, "y": 20, "button": "left", "count": 1},
                },
                {"step_id": "s2", "kind": "sleep", "args": {"ms": 150}},
            ],
        }
    )
    validate_ink_update(
        {
            "op": "add",
            "items": [
                {
                    "item_id": "d1",
                    "kind": "box",
                    "x": 0.1,
                    "y": 0.2,
                    "w": 0.3,
                    "h": 0.1,
                    "color": "#38bdf8",
                }
            ],
        }
    )
    with pytest.raises(ProtocolError):
        validate_ink_update(
            {"op": "add", "items": [{"item_id": "d1", "kind": "box", "x": 1.2, "y": 0.1}]}
        )

    fault = build_fault_envelope(ErrorCode.PROVIDER_UNCONFIGURED, "no provider configured")
    assert fault.body["code"] == "provider_unconfigured"


def test_sync_ndjson_reader_drains_oversized_line_cleanly() -> None:
    stream = io.BytesIO(b"x" * 100 + b"\n" + b'{"v":1,"msg":"ping","id":"m_1","ts":1,"body":{}}\n')
    with pytest.raises(ProtocolError) as exc:
        read_ndjson_line_sync(stream, max_bytes=32)
    assert exc.value.code is ErrorCode.FRAME_TOO_LARGE

    next_line = read_ndjson_line_sync(stream, max_bytes=BRAIN_MAX_LINE_BYTES)
    assert next_line is not None
    assert decode_envelope(next_line).msg == "ping"
    assert read_ndjson_line_sync(stream) is None


def test_async_ndjson_roundtrip_and_oversized_drain() -> None:
    async def _run() -> None:
        reader = asyncio.StreamReader(limit=64)
        oversized = b'{"big":"' + b"a" * 300 + b'"}\n'
        good = encode_message(build_envelope("ping", {}, msg_id="m_ok", ts=5))
        reader.feed_data(oversized + good)
        reader.feed_eof()

        with pytest.raises(ProtocolError) as exc:
            await read_ndjson_line_async(reader, max_bytes=128)
        assert exc.value.code is ErrorCode.FRAME_TOO_LARGE

        line = await read_ndjson_line_async(reader, max_bytes=1024)
        assert line is not None
        assert decode_envelope(line).id == "m_ok"
        assert await read_ndjson_line_async(reader, max_bytes=1024) is None

    asyncio.run(_run())


def test_unix_socket_roundtrip_and_peer_uid_check(tmp_path) -> None:
    sock_path = tmp_path / "brain.sock"

    async def _run() -> None:
        seen_uid: list[int] = []

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            raw_sock = writer.get_extra_info("socket")
            seen_uid.append(verify_peer_uid(raw_sock))
            line = await read_ndjson_line_async(reader)
            assert line is not None
            env = decode_envelope(line, allowed_messages=HOST_TO_ENGINE_MESSAGES)
            await write_ndjson_line_async(
                writer, build_envelope("pong", {"echo": env.id}, msg_id="e_1", ts=2)
            )
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_unix_server(handle, path=str(sock_path))
        async with server:
            r, w = await asyncio.open_unix_connection(str(sock_path))
            await write_ndjson_line_async(w, build_envelope("ping", {}, msg_id="m_ping", ts=1))
            reply_raw = await read_ndjson_line_async(r)
            assert reply_raw is not None
            reply = decode_envelope(reply_raw)
            assert reply.msg == "pong"
            assert reply.body["echo"] == "m_ping"
            w.close()
            await w.wait_closed()

        assert seen_uid == [os.getuid()]

    asyncio.run(_run())


def test_verify_peer_uid_rejects_mismatch() -> None:
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert get_peer_uid(a) == os.getuid()
        with pytest.raises(ProtocolError) as exc:
            verify_peer_uid(a, expected_uid=os.getuid() + 1)
        assert exc.value.code is ErrorCode.UNAUTHORIZED_PEER
        assert exc.value.recoverable is False
    finally:
        a.close()
        b.close()


def test_get_peer_uid_handles_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        class BrokenSocket:
            def getsockopt(self, *args: object) -> bytes:
                raise struct.error("bad cred")

        with pytest.raises(ProtocolError) as exc:
            get_peer_uid(BrokenSocket())  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.UNAUTHORIZED_PEER
    finally:
        a.close()
        b.close()
