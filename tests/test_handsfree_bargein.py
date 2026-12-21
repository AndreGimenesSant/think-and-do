"""Tests for hands-free VAD, wake words, stop/approve/mode, queue, and control.sock."""

from __future__ import annotations

import array
import importlib.machinery
import importlib.util
import json
import math
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from think_and_do.config import load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
VOICE_SCRIPT = REPO_ROOT / "scripts" / "omarchy" / "think-and-do-voice"


def _load_voice_module():
    loader = importlib.machinery.SourceFileLoader("think_and_do_voice_mod", str(VOICE_SCRIPT))
    spec = importlib.util.spec_from_loader("think_and_do_voice_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    loader.exec_module(mod)
    return mod


vf = _load_voice_module()


def _tone_pcm(duration_ms: int, amplitude: int = 8000, rate: int = 16000) -> bytes:
    n = int(rate * duration_ms / 1000)
    samples = array.array(
        "h",
        [int(amplitude * math.sin(2.0 * math.pi * 440.0 * i / rate)) for i in range(n)],
    )
    return samples.tobytes()


def _silence_pcm(duration_ms: int, rate: int = 16000) -> bytes:
    return b"\x00\x00" * int(rate * duration_ms / 1000)


class _MockControlServer:
    """Minimal AF_UNIX NDJSON server speaking `tad.ipc/1` control ops."""

    def __init__(self, handler=None) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="tad_ctrl_")
        self.dir = Path(self._tmpdir.name)
        self.sock_path = self.dir / "control.sock"
        self.requests: list[dict] = []
        self._handler = handler
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.sock_path))
        self._sock.listen(8)
        self._sock.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                line = buf.split(b"\n", 1)[0]
                if not line:
                    continue
                req = json.loads(line.decode("utf-8"))
                self.requests.append(req)
                if self._handler is not None:
                    reply = self._handler(req)
                else:
                    reply = {"v": 1, "ok": True, "error_code": None, "error": None}
                conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2.0)
        self._tmpdir.cleanup()


def _patch_runtime(monkeypatch, tmp_path: Path, sock_path: Path) -> dict[str, Path]:
    paths = {
        "daemon": tmp_path / "desktop.json",
        "voice": tmp_path / "voice.json",
        "hf": tmp_path / "handsfree.json",
        "queue": tmp_path / "queue.json",
        "queue_lock": tmp_path / "queue.lock",
        "logs": tmp_path / "logs",
    }
    monkeypatch.setattr(vf, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(vf, "SOCK_PATH", sock_path)
    monkeypatch.setattr(vf, "DAEMON_STATE_PATH", paths["daemon"])
    monkeypatch.setattr(vf, "VOICE_STATE_PATH", paths["voice"])
    monkeypatch.setattr(vf, "HF_STATE_PATH", paths["hf"])
    monkeypatch.setattr(vf, "QUEUE_PATH", paths["queue"])
    monkeypatch.setattr(vf, "QUEUE_LOCK_PATH", paths["queue_lock"])
    monkeypatch.setattr(vf, "LOGS_DIR", paths["logs"])
    monkeypatch.setattr(vf, "detect_lang", lambda path=vf.CONFIG_PATH: "pt")
    monkeypatch.setattr(vf, "ensure_queue_watcher", lambda: None)
    monkeypatch.setattr(vf, "stop_queue_watcher", lambda: None)
    return paths


class TestWakeWordMatching:
    @pytest.mark.parametrize(
        "utterance,expected",
        [
            ("Hey Do, abre o YouTube", (True, "abre o YouTube")),
            ("Ei, dou. Abre o terminal", (True, "Abre o terminal")),
            ("Hey, Doe, open files", (True, "open files")),
            ("Eidu, pausa o vídeo", (True, "pausa o vídeo")),
            ("Rei dô, busca o documento", (True, "busca o documento")),
            ("e ai du, fecha essa aba", (True, "fecha essa aba")),
            ("hey-do scroll down", (True, "scroll down")),
            ("Ei Du, pausa o vídeo", (True, "pausa o vídeo")),
            ("Think and Do, open Gmail", (True, "open Gmail")),
            ("Hey Think, scroll down", (True, "scroll down")),
            ("Hey Do", (True, "")),
            ("Ei Do!", (True, "")),
            ("Tink and Do, abre as configurações", (True, "abre as configurações")),
        ],
    )
    def test_matches_fuzzy_hey_do_and_strips_wake_word(self, utterance, expected):
        assert vf.match_wake_word(utterance) == expected

    @pytest.mark.parametrize(
        "utterance",
        [
            "Do que você está falando?",
            "Do you want coffee?",
            "Do nothing",
            "I'm thinking about lunch",
            "Oi amor, já vai dormir?",
            "Vou assistir um vídeo no YouTube",
            "[BLANK_AUDIO]",
            "(music)",
        ],
    )
    def test_rejects_bare_do_and_casual_speech(self, utterance):
        assert vf.match_wake_word(utterance) == (False, "")

    def test_custom_wake_words(self):
        assert vf.match_wake_word("Hey Jarvis, open terminal", ["jarvis"]) == (
            True,
            "open terminal",
        )
        assert vf.match_wake_word("Hey Do, open terminal", ["jarvis"]) == (False, "")


class TestStopApproveAndMode:
    @pytest.mark.parametrize(
        "phrase",
        [
            "Stop",
            "Please stop",
            "Stop stop stop",
            "Never mind",
            "Para!",
            "Pode parar",
            "Para, para!",
            "Cancela",
            "Cancelar",
            "Chega",
            "Para por favor",
            "Alto",
            "Arrête",
            "Stopp",
            "Стоп",
            "止めて",
            "停止",
            "멈춰",
            "रुको",
            "إلغاء",
        ],
    )
    def test_multilingual_stop_phrases(self, phrase):
        assert vf.is_stop_command(phrase) is True

    @pytest.mark.parametrize(
        "phrase",
        [
            "Para o vídeo do YouTube",
            "Stop the timer",
            "Cancela o pedido no carrinho",
            "Do you want to stop later?",
        ],
    )
    def test_real_tasks_are_not_bare_stops(self, phrase):
        assert vf.is_stop_command(phrase) is False

    def test_approve_replies(self):
        assert vf.match_confirm_reply("Sim!") is True
        assert vf.match_confirm_reply("Permitir") is True
        assert vf.match_confirm_reply("Allow") is True
        assert vf.match_confirm_reply("Não") is False
        assert vf.match_confirm_reply("Negar") is False
        assert vf.match_confirm_reply("Deny") is False
        assert vf.match_confirm_reply("Abre o Gmail") is None

    def test_three_mode_switches(self):
        assert vf.match_mode_switch("Modo guia") == "guide"
        assert vf.match_mode_switch("Muda pro modo guia") == "guide"
        assert vf.match_mode_switch("Guide mode") == "guide"
        assert vf.match_mode_switch("Modo drive") == "drive"
        assert vf.match_mode_switch("Switch to drive mode") == "drive"
        assert vf.match_mode_switch("Answer mode") == "answer"
        assert vf.match_mode_switch("Switch to answer") == "answer"
        assert vf.match_mode_switch("Modo resposta") == "answer"
        assert vf.match_mode_switch("Abre o navegador") is None


class TestEnergyVAD:
    def test_silence_emits_nothing(self):
        vad = vf.EnergyVAD()
        events = []
        for _ in range(30):
            events.extend(vad.feed(_silence_pcm(30)))
        assert events == []

    def test_speech_then_hangover_emits_start_and_end(self):
        vad = vf.EnergyVAD()
        events = []
        for _ in range(15):
            events.extend(vad.feed(_tone_pcm(30)))
        for _ in range(35):
            events.extend(vad.feed(_silence_pcm(30)))
        assert [k for k, _ in events] == ["start", "end"]
        assert len(events[1][1]) / 2 / 16000 >= 0.4

    def test_single_shot_ignores_short_pause_and_closes_on_final_pause(self):
        vad = vf.EnergyVAD(
            margin_db=11.0,
            min_db=-43.0,
            start_ms=90,
            hangover_ms=vf.DEFAULT_VOICE_PAUSE_MS,
        )
        events = []
        for _ in range(12):
            events.extend(vad.feed(_tone_pcm(30)))
        for _ in range(20):
            events.extend(vad.feed(_silence_pcm(30)))
        assert [k for k, _ in events] == ["start"]
        for _ in range(12):
            events.extend(vad.feed(_tone_pcm(30)))
        for _ in range(55):
            events.extend(vad.feed(_silence_pcm(30)))
        assert [k for k, _ in events] == ["start", "end"]

    def test_extract_voice_once_pcm_rejects_silence_and_keeps_speech(self):
        vad = vf.EnergyVAD()
        assert vf._extract_voice_once_pcm(vad, _silence_pcm(600)) is None
        speech = _tone_pcm(500)
        assert vf._extract_voice_once_pcm(vad, speech) == speech


class TestCombinedStateAndConfig:
    def test_combined_state_separates_recording_and_exposes_tad_ipc_fields(
        self, tmp_path, monkeypatch
    ):
        srv = _MockControlServer()
        try:
            paths = _patch_runtime(monkeypatch, tmp_path, srv.sock_path)
            pending = {
                "approval_id": "apr_42",
                "job_id": "job_1",
                "step_summary": "Close browser tab",
                "risk_category": "close_quit",
                "expires_s": 30,
            }
            paths["daemon"].write_text(
                json.dumps(
                    {
                        "state": "idle",
                        "mode": "answer",
                        "error_code": "provider_quota_exceeded",
                        "steps_total": 7,
                        "pending_approval": pending,
                    }
                )
            )
            paths["voice"].write_text(
                json.dumps({"phase": "transcribing", "recording": False, "speaking": False})
            )
            monkeypatch.setattr(vf, "current_recorder_pid", lambda: 12345)
            monkeypatch.setattr(vf, "current_handsfree_pid", lambda: None)

            st = vf.combined_state()
            assert st["state"] == "transcribing"
            assert st["mode"] == "answer"
            assert st["recording"] is False
            assert st["speaking"] is False
            assert st["error_code"] == "provider_quota_exceeded"
            assert st["steps_total"] == 7
            assert st["pending_approval"] == pending

            paths["voice"].write_text(
                json.dumps({"phase": "listening", "recording": True, "speaking": True})
            )
            st2 = vf.combined_state()
            assert st2["state"] == "listening"
            assert st2["recording"] is True
            assert st2["speaking"] is True
        finally:
            srv.close()

    def test_zero_picker_env_and_starting_label_fallback(self, tmp_path, monkeypatch):
        assert vf._zero_picker_capture_likely({"HYPRLAND_INSTANCE_SIGNATURE": ""}) is False
        stub_bin = tmp_path / "bin"
        stub_bin.mkdir()
        grim = stub_bin / "grim"
        grim.write_text("#!/bin/sh\nexit 0\n")
        grim.chmod(0o755)
        assert (
            vf._zero_picker_capture_likely(
                {"HYPRLAND_INSTANCE_SIGNATURE": "sig_1", "PATH": str(stub_bin)}
            )
            is True
        )

        srv = _MockControlServer()
        try:
            paths = _patch_runtime(monkeypatch, tmp_path, srv.sock_path)
            paths["daemon"].write_text(
                json.dumps({"state": "starting", "mode": "drive", "label": ""})
            )
            paths["voice"].write_text(json.dumps({"phase": "starting", "text": "Starting..."}))
            monkeypatch.setattr(vf, "current_recorder_pid", lambda: None)
            monkeypatch.setattr(vf, "current_handsfree_pid", lambda: None)
            st = vf.combined_state()
            assert st["state"] == "starting"
            assert st["label"] == "Starting..."

            paths["daemon"].write_text(
                json.dumps(
                    {"state": "starting", "mode": "drive", "label": "Select your display..."}
                )
            )
            st2 = vf.combined_state()
            assert st2["label"] == "Select your display..."
        finally:
            srv.close()

    def test_trimmed_voice_toml_schema_and_20s_hard_cap(self, tmp_path):
        cfg_file = tmp_path / "config.toml"
        cfg_file.write_text(
            'provider = ""\n'
            'language = "pt-BR"\n'
            "\n"
            "[voice]\n"
            'stt_backend = "none"\n'
            "max_seconds = 99\n"
            "pause_ms = 1500\n"
            "handsfree_wake_word = true\n"
            'wake_words = ["hey do", "think"]\n'
            "handsfree_followup_s = 20\n"
        )
        vs = vf.load_voice_settings(cfg_file)
        assert vs["stt_backend"] == "none"
        assert vs["max_seconds"] == 20
        assert vs["pause_ms"] == 1500
        assert vs["handsfree_pause_ms"] == 1300

        hf = vf.load_handsfree_settings(cfg_file)
        assert hf["wake_word_enabled"] is True
        assert hf["wake_words"] == ["hey do", "think"]
        assert hf["followup_s"] == 20.0
        assert hf["max_seconds"] == 20
        assert vf.detect_lang(cfg_file) == "pt"

        cfg_valid = tmp_path / "config_valid.toml"
        cfg_valid.write_text(
            'provider = ""\n'
            'language = "pt-BR"\n'
            "\n"
            "[voice]\n"
            'stt_backend = "none"\n'
            "max_seconds = 20\n"
            "pause_ms = 1500\n"
            "handsfree_wake_word = true\n"
            'wake_words = ["hey do", "think"]\n'
            "handsfree_followup_s = 20\n"
        )
        loaded = load_config(str(cfg_valid))
        assert loaded.voice.stt_backend == "none"
        assert loaded.voice.max_seconds == 20
        assert loaded.voice.pause_ms == 1500
        assert loaded.voice.wake_words == ("hey do", "think")


class TestSteerQueueAndControlSock:
    def test_build_steered_prompt_and_no_nesting(self):
        first = vf.build_steered_prompt(
            "não, clica no segundo vídeo", "abre o YouTube", lang="pt"
        )
        assert "não, clica no segundo vídeo" in first
        assert "abre o YouTube" in first
        second = vf.build_steered_prompt("agora dá play", first, lang="pt")
        assert second.count("correção em tempo real") == 1

    def test_send_or_steer_uses_atomic_replace_active_and_preserves_steering_until(
        self, tmp_path, monkeypatch
    ):
        observed_steering_during_rpc: list[float] = []
        paths_holder: dict[str, Path] = {}

        def handler(req: dict) -> dict:
            if req.get("op") == "submit":
                vstate = json.loads(paths_holder["voice"].read_text())
                observed_steering_during_rpc.append(float(vstate.get("steering_until", 0.0)))
            return {"v": 1, "ok": True, "error_code": None, "error": None}

        srv = _MockControlServer(handler=handler)
        try:
            paths = _patch_runtime(monkeypatch, tmp_path, srv.sock_path)
            paths_holder.update(paths)
            paths["daemon"].write_text(
                json.dumps({"state": "acting", "last_request": "abre o YouTube"})
            )

            before = time.time()
            ok, notice = vf.send_or_steer("não, clica no segundo vídeo")
            assert ok is True
            assert notice != ""
            mutating = [r for r in srv.requests if r["op"] != "status"]
            assert [r["op"] for r in mutating] == ["submit"]
            req = mutating[0]
            assert req["v"] == 1
            assert req["replace_active"] is True
            assert "não, clica no segundo vídeo" in req["text"]
            assert "abre o YouTube" in req["text"]
            assert observed_steering_during_rpc and observed_steering_during_rpc[0] > before
        finally:
            srv.close()

    def test_midtask_continuation_sends_chained_from_over_control_sock(
        self, tmp_path, monkeypatch
    ):
        srv = _MockControlServer()
        try:
            paths = _patch_runtime(monkeypatch, tmp_path, srv.sock_path)
            paths["daemon"].write_text(
                json.dumps(
                    {
                        "state": "idle",
                        "label": "Listening",
                        "last_request": "abra o youtube e busque linux",
                        "done_summary": "Busca por linux aberta",
                    }
                )
            )
            ok, notice = vf.send_or_steer("e depois abra meu gmail", chained_from_recent=True)
            assert ok is True
            assert notice != ""
            mutating = [r for r in srv.requests if r["op"] != "status"]
            assert len(mutating) == 1
            req = mutating[0]
            assert req["op"] == "submit"
            assert req["replace_active"] is False
            assert req["chained_from"] == {
                "prev_request": "abra o youtube e busque linux",
                "prev_summary": "Busca por linux aberta",
            }
            assert "Continuação encadeada" in req["text"]
        finally:
            srv.close()

    def test_zero_token_approve_stop_and_answer_mode_switch(self, tmp_path, monkeypatch):
        srv = _MockControlServer()
        try:
            paths = _patch_runtime(monkeypatch, tmp_path, srv.sock_path)
            paths["daemon"].write_text(
                json.dumps(
                    {
                        "state": "confirming",
                        "pending_approval": {
                            "approval_id": "apr-123",
                            "step_summary": "close tab",
                        },
                    }
                )
            )
            ok, _ = vf.send_or_steer("permitir")
            assert ok is True
            assert srv.requests[-1] == {
                "v": 1,
                "op": "approve",
                "approval_id": "apr-123",
                "allow": True,
            }

            paths["daemon"].write_text(json.dumps({"state": "acting", "last_request": "scroll"}))
            ok, _ = vf.send_or_steer("para tudo")
            assert ok is True
            assert srv.requests[-1] == {"v": 1, "op": "halt", "reason": "voice"}

            ok, _ = vf.send_or_steer("modo resposta")
            assert ok is True
            assert srv.requests[-1] == {"v": 1, "op": "switch_mode", "mode": "answer"}
        finally:
            srv.close()

    @pytest.mark.parametrize(
        "phrase,expected",
        [
            ("e depois de achar o vídeo abra uma nova aba no meu gmail", "queue"),
            ("Depois disso fecha o terminal", "queue"),
            ("Em seguida clica no primeiro link", "queue"),
            ("E também abre o calendário", "queue"),
            ("and then open my email", "queue"),
            ("Also check notifications", "queue"),
            ("não, clica no segundo vídeo", "steer"),
            ("Actually open Slack instead", "steer"),
            ("para tudo", "stop"),
            ("limpa a fila", "clear_queue"),
            ("clear queue", "clear_queue"),
        ],
    )
    def test_classify_midtask_intent(self, phrase, expected):
        assert vf.classify_midtask_intent(phrase) == expected

    def test_should_abort_queue_canonical_fields(self):
        assert vf.should_abort_queue({"state": "idle", "last_say": "Pronto."}) == "continue"
        assert vf.should_abort_queue({"state": "idle", "done_summary": "Feito"}) == "continue"
        assert vf.should_abort_queue({"state": "idle", "label": "Paused"}) == "clear"
        assert (
            vf.should_abort_queue({"state": "idle", "last_say": "Qual vídeo você prefere?"})
            == "pause"
        )
        assert vf.should_abort_queue({"state": "idle", "label": "Stopped"}) == "clear"
        assert (
            vf.should_abort_queue({"state": "idle", "label": "Você assumiu o controle"})
            == "clear"
        )
        assert vf.should_abort_queue({"state": "idle", "label": "You took control"}) == "clear"
        assert (
            vf.should_abort_queue({"state": "idle", "error_code": "provider_quota_exceeded"})
            == "clear"
        )
        assert vf.should_abort_queue({"state": "idle", "phase": "timed_out"}) == "clear"
        assert vf.should_abort_queue({"state": "idle", "phase": "limit_reached"}) == "clear"
        assert vf.should_abort_queue({"state": "idle", "last_error": "timeout"}) == "clear"

    def test_queue_routing_preserves_task_and_steer_keeps_queue(self, tmp_path, monkeypatch):
        srv = _MockControlServer()
        try:
            paths = _patch_runtime(monkeypatch, tmp_path, srv.sock_path)
            paths["daemon"].write_text(
                json.dumps({"state": "acting", "last_request": "abra o youtube"})
            )

            ok, msg = vf.send_or_steer("e depois abra uma nova aba no meu gmail")
            assert ok is True and "1" in msg
            assert [r for r in srv.requests if r["op"] != "status"] == []
            assert len(vf.read_queue()) == 1

            ok, msg = vf.send_or_steer("e também abra meu calendário")
            assert ok is True and "2" in msg
            assert [i["text"] for i in vf.read_queue()] == [
                "e depois abra uma nova aba no meu gmail",
                "e também abra meu calendário",
            ]

            srv.requests.clear()
            ok, _ = vf.send_or_steer("não, clica no segundo vídeo")
            assert ok is True
            mutating = [r for r in srv.requests if r["op"] != "status"]
            assert len(mutating) == 1
            assert mutating[0]["op"] == "submit"
            assert mutating[0]["replace_active"] is True
            assert len(vf.read_queue()) == 2

            srv.requests.clear()
            ok, _ = vf.send_or_steer("limpa a fila")
            assert ok is True
            assert [r for r in srv.requests if r["op"] != "status"] == []
            assert vf.read_queue() == []

            srv.requests.clear()
            vf.enqueue_task("e depois abra o gmail")
            ok, _ = vf.send_or_steer("para tudo")
            assert ok is True
            mutating = [r for r in srv.requests if r["op"] != "status"]
            assert mutating == [{"v": 1, "op": "halt", "reason": "voice"}]
            assert vf.read_queue() == []
        finally:
            srv.close()


class TestAmbientSpeechProtection:
    def test_45s_followup_allows_commands_and_blocks_ambient_without_renew(self):
        sent: list[tuple[str, bool]] = []

        def fake_send(text: str, *, chained_from_recent: bool = False, source: str = "voice"):
            del source
            sent.append((text, chained_from_recent))
            return True, "ok"

        settings = {
            "wake_word_enabled": True,
            "wake_words": ["hey do", "think and do", "think"],
            "followup_s": 45.0,
        }
        router = vf.HandsFreeRouterState(prev_daemon_state="acting")
        completed_snap = {
            "state": "idle",
            "last_phase": "completed",
            "expects_reply": False,
            "last_say": "Pronto.",
            "pending_approval": None,
        }
        router.observe_daemon(completed_snap, 100.0, 45.0)
        assert router.followup_until == 145.0
        assert router.question_until == 0.0
        assert router.bare_wake_until == 0.0
        assert router.idle_status(105.0) == "followup"

        # Ambient chatter inside 45s window -> ignored (0 tokens) and does NOT renew followup_until.
        for ambient in (
            "amor, olha essa manobra no campeonato de skate",
            "eu estou assistindo o campeonato de skate com minha esposa",
            "você quer tomar café?",
            "nossa que manobra absurda",
        ):
            status, _ = vf.route_handsfree_transcript(
                router,
                ambient,
                completed_snap,
                was_midtask=False,
                now=110.0,
                settings=settings,
                send_fn=fake_send,
            )
            assert status == "followup"
        assert sent == []
        assert router.followup_until == 145.0

        # Real commands inside 45s window pass WITHOUT "Hey Do" and renew followup_until.
        for cmd in (
            "rola a página pra baixo",
            "clica no segundo vídeo",
            "abre uma nova aba no meu gmail",
            "onde fica o botão de gravar nessa tela?",
        ):
            assert vf.is_addressed_to_agent(cmd, wake_words=settings["wake_words"]) is True

        status, _ = vf.route_handsfree_transcript(
            router,
            "clica no segundo vídeo",
            completed_snap,
            was_midtask=False,
            now=120.0,
            settings=settings,
            send_fn=fake_send,
        )
        assert status == "followup"
        assert sent == [("clica no segundo vídeo", False)]
        assert router.followup_until == 165.0

    def test_expects_reply_allows_short_answers_but_rejects_other_person_vocative(self):
        wake_words = ["hey do", "think and do", "think"]
        assert (
            vf.is_addressed_to_agent("o segundo", wake_words=wake_words, expects_reply=True)
            is True
        )
        assert (
            vf.is_addressed_to_agent("o da esquerda", wake_words=wake_words, expects_reply=True)
            is True
        )
        assert (
            vf.is_addressed_to_agent(
                "amor, olha isso aqui", wake_words=wake_words, expects_reply=True
            )
            is False
        )
        assert (
            vf.is_addressed_to_agent("o segundo", wake_words=wake_words, expects_reply=False)
            is False
        )
        assert (
            vf.is_addressed_to_agent("nossa", wake_words=wake_words, expects_reply=False) is False
        )

        sent: list[str] = []
        settings = {"wake_word_enabled": True, "wake_words": wake_words, "followup_s": 45.0}
        router = vf.HandsFreeRouterState(prev_daemon_state="thinking")
        asked_snap = {
            "state": "idle",
            "last_phase": "asked",
            "expects_reply": True,
            "last_say": "Qual vídeo você quer abrir?",
            "pending_approval": None,
        }
        router.observe_daemon(asked_snap, 50.0, 45.0)
        assert router.question_until == 65.0
        assert router.followup_until == 95.0

        status, _ = vf.route_handsfree_transcript(
            router,
            "o segundo",
            asked_snap,
            was_midtask=False,
            now=55.0,
            settings=settings,
            send_fn=lambda txt, **_kw: (sent.append(txt), (True, "ok"))[1],
        )
        assert status == "followup"
        assert sent == ["o segundo"]
        assert router.question_until == 0.0
        assert router.bare_wake_until == 0.0
        assert router.followup_until == 100.0

    def test_busy_mode_drops_ambient_and_passes_commands_and_approvals(self):
        wake_words = ["hey do", "think and do", "think"]
        for ambient in (
            "amor, olha essa manobra no campeonato de skate",
            "eu estou assistindo o campeonato de skate com minha esposa",
            "você quer tomar café?",
            "nossa que manobra absurda",
        ):
            assert (
                vf.is_addressed_to_agent(ambient, wake_words=wake_words, expects_reply=False)
                is False
            )

        assert (
            vf.is_addressed_to_agent(
                "permitir", wake_words=wake_words, has_pending_approval=True
            )
            is True
        )
        assert vf.is_addressed_to_agent("para", wake_words=wake_words) is True

        sent: list[str] = []
        router = vf.HandsFreeRouterState(prev_daemon_state="acting")
        status, _ = vf.route_handsfree_transcript(
            router,
            "nossa que manobra absurda",
            {"state": "acting", "last_phase": "started", "expects_reply": False},
            was_midtask=True,
            now=10.0,
            settings={"wake_word_enabled": True, "wake_words": wake_words, "followup_s": 45.0},
            send_fn=lambda txt, **_kw: (sent.append(txt), (True, "ok"))[1],
        )
        assert status == "active_bargein"
        assert sent == []

    def test_energy_vad_does_not_cut_natural_10db_drop_mid_sentence(self):
        import struct

        loud = struct.pack("<" + "h" * 480, *([3276] * 480))  # ~ -20 dBFS
        softer = struct.pack("<" + "h" * 480, *([1036] * 480))  # ~ -30 dBFS (-10 dB drop)
        silence = b"\x00" * 960

        vad = vf.EnergyVAD(rate=vf.HF_RATE, hangover_ms=1550)
        assert vad.noise_escape_ms == 4500
        assert vad.noise_escape_db == 14.0
        assert vad.noise_steady_db == 4.0

        events: list[str] = []
        for _ in range(44):  # 1.32s loud
            events.extend(k for k, _ in vad.feed(loud))
        for _ in range(40):  # 1.20s 10 dB softer -> ~2.52s total
            events.extend(k for k, _ in vad.feed(softer))
        assert events == ["start"]
        assert vad.active is True

        for _ in range(60):  # 1.80s silence -> closes via hangover
            events.extend(k for k, _ in vad.feed(silence))
        assert events == ["start", "end"]

    def test_dangling_clause_redo_wake_and_ui_target_phrases(self):
        wake_words = ["hey do", "think and do", "think"]
        assert (
            vf.is_dangling_incomplete_clause("E procure um vídeo sobre.", wake_words=wake_words)
            is True
        )
        assert (
            vf.is_dangling_incomplete_clause(
                "E procure um vídeo sobre Omarchy.", wake_words=wake_words
            )
            is False
        )
        assert vf.is_dangling_incomplete_clause("Hey Do.", wake_words=wake_words) is False
        assert vf.is_dangling_incomplete_clause("para", wake_words=wake_words) is False

        assert vf.match_wake_word("Redo.", wake_words) == (True, "")
        assert vf.match_wake_word("Redo, abra o YouTube", wake_words) == (True, "abra o YouTube")
        assert vf.match_wake_word("Do que você está falando?", wake_words) == (False, "")

        assert vf.is_addressed_to_agent("Manovaba no YouTube.", wake_words=wake_words) is True
        assert vf.is_addressed_to_agent("uma nova aba no YouTube", wake_words=wake_words) is True
        assert (
            vf.is_addressed_to_agent(
                "amor, olha esse vídeo no youtube do campeonato de skate",
                wake_words=wake_words,
            )
            is False
        )
        assert (
            vf.is_addressed_to_agent(
                "amor, olha essa manobra no campeonato de skate",
                wake_words=wake_words,
            )
            is False
        )


class TestSpeakerBleedShieldAndMpris:
    def test_real_youtube_bleed_monologues_rejected(self):
        wake_words = ["hey do", "think and do", "think"]
        for sample in (
            "risks does it bring? So with all of that being said, let's dig right in.",
            "This video is sponsored by Gold",
        ):
            assert (
                vf.is_addressed_to_agent(sample, wake_words=wake_words, lang="pt") is False
            )
            assert (
                vf.is_addressed_to_agent(sample, wake_words=wake_words, lang="en") is False
            )

    def test_bleed_pause_rescue_uses_local_mpris_zero_tokens(self):
        wake_words = ["hey do", "think and do", "think"]
        settings = {"wake_word_enabled": True, "wake_words": wake_words, "followup_s": 45.0}
        idle_snap = {"state": "idle", "last_phase": "completed", "expects_reply": False}

        for sample in (
            "I have to admit I'm almost pause your video. But I really like Omarchy, "
            "but I can't bring myself to use it as my daily driver.",
            "Pause the video. But there are multiple glaring issues that make it unusable "
            "for me, and possibly you too.",
        ):
            assert vf.match_local_media_command(sample, media_playing=True) == "Pause"
            sent: list[str] = []
            media_calls: list[str] = []
            router = vf.HandsFreeRouterState()
            def _fake_send(txt: str, _s: list[str] = sent, **_kw: object) -> tuple[bool, str]:
                _s.append(txt)
                return True, "ok"

            def _fake_media(method: str, _c: list[str] = media_calls) -> bool:
                _c.append(method)
                return True

            status, _ = vf.route_handsfree_transcript(
                router,
                sample,
                idle_snap,
                was_midtask=False,
                now=100.0,
                settings=settings,
                send_fn=_fake_send,
                media_playing=True,
                media_fn=_fake_media,
            )
            assert media_calls == ["Pause"]
            assert sent == []
            assert status == "followup"
            assert router.followup_until == 145.0

    def test_reidu_redu_aido_wake_aliases(self):
        wake_words = ["hey do", "think and do", "think"]
        assert vf.match_wake_word("Reidu, abra meu Gmail.", wake_words) == (
            True,
            "abra meu Gmail.",
        )
        assert vf.match_wake_word(
            "Redu, abra também em outra aba o YouTube e procure um vídeo sobre Omarchy.",
            wake_words,
        ) == (
            True,
            "abra também em outra aba o YouTube e procure um vídeo sobre Omarchy.",
        )
        assert vf.match_wake_word("Aido, clique no primeiro vídeo", wake_words) == (
            True,
            "clique no primeiro vídeo",
        )

    def test_media_playing_requires_wake_word_or_local_cmd_and_supports_embedded_wake(self):
        wake_words = ["hey do", "think and do", "think"]
        settings = {"wake_word_enabled": True, "wake_words": wake_words, "followup_s": 45.0}
        idle_snap = {"state": "idle", "last_phase": "completed", "expects_reply": False}

        # While media plays, follow-up without wake word is blocked (0 tokens).
        sent: list[str] = []
        router = vf.HandsFreeRouterState(followup_until=200.0)
        vf.route_handsfree_transcript(
            router,
            "rola a página pra baixo",
            idle_snap,
            was_midtask=False,
            now=110.0,
            settings=settings,
            send_fn=lambda txt, **_kw: (sent.append(txt), (True, "ok"))[1],
            media_playing=True,
            media_fn=lambda _m: False,
        )
        assert sent == []

        # Leading wake word passes while media plays.
        vf.route_handsfree_transcript(
            router,
            "Hey Do, rola a página pra baixo",
            idle_snap,
            was_midtask=False,
            now=112.0,
            settings=settings,
            send_fn=lambda txt, **_kw: (sent.append(txt), (True, "ok"))[1],
            media_playing=True,
            media_fn=lambda _m: False,
        )
        assert sent == ["rola a página pra baixo"]

        # Embedded wake word after leading bleed slices cleanly.
        vf.route_handsfree_transcript(
            router,
            "sponsored by gold Hey Do, rola a página pra baixo",
            idle_snap,
            was_midtask=False,
            now=114.0,
            settings=settings,
            send_fn=lambda txt, **_kw: (sent.append(txt), (True, "ok"))[1],
            media_playing=True,
            media_fn=lambda _m: False,
        )
        assert sent == ["rola a página pra baixo", "rola a página pra baixo"]

        # When media is NOT playing inside the 45s follow-up window, no wake word is needed.
        vf.route_handsfree_transcript(
            router,
            "rola a página pra baixo",
            idle_snap,
            was_midtask=False,
            now=120.0,
            settings=settings,
            send_fn=lambda txt, **_kw: (sent.append(txt), (True, "ok"))[1],
            media_playing=False,
            media_fn=lambda _m: False,
        )
        assert len(sent) == 3

    def test_anti_monologue_clause_verb_and_lang_filter(self):
        wake_words = ["hey do", "think and do", "think"]
        # >24 words without wake word rejected.
        long_text = " ".join(["conversa"] * 20 + ["abra", "o", "gmail", "agora", "por", "favor"])
        assert vf.is_addressed_to_agent(long_text, wake_words=wake_words, lang="pt") is False
        # Broad English verb buried in Portuguese mode ignored.
        assert (
            vf.is_addressed_to_agent(
                "we should read this story tonight", wake_words=wake_words, lang="pt"
            )
            is False
        )
        # Verb buried past token 5 of a narration clause rejected.
        assert (
            vf.is_addressed_to_agent(
                "ontem eu falei pro pessoal daqui abra a porta", wake_words=wake_words, lang="pt"
            )
            is False
        )
        # Explicit opener + verb passes.
        assert (
            vf.is_addressed_to_agent("e depois abra meu gmail", wake_words=wake_words, lang="pt")
            is True
        )
