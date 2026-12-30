"""Unit tests for the adaptive local voice loop, startup isolation, STT, and TTS."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


class _FakeStream:
    def __init__(self, frames: list[bytes]):
        self._frames = list(frames)
        self._idx = 0

    def read(self, n: int, exception_on_overflow: bool = False) -> bytes:
        if not self._frames:
            return (np.zeros(n, dtype=np.int16)).tobytes()
        frame = self._frames[self._idx % len(self._frames)]
        self._idx += 1
        return frame

    def stop_stream(self):
        pass

    def close(self):
        pass


def test_akira_import_does_not_open_mic_or_load_models():
    """Fresh import of akira must not open PyAudio, load VAD, load OWW, or spawn VAD thread."""
    import akira

    # Verify startup_voice exists and no hardware objects were loaded unless startup_voice ran
    assert callable(akira.startup_voice)
    assert callable(akira.shutdown_voice)
    if not akira._voice_started:
        assert akira.mic is None
        assert akira.stream is None
        assert akira.vad_model is None
        assert akira.oww_model is None
        assert akira.vad_thread is None


def test_calibrate_room_shows_message_and_skips_speech():
    import audio_pipeline

    quiet = (np.ones(512, dtype=np.int16) * 40).tobytes()
    loud_speech = (np.ones(512, dtype=np.int16) * 8000).tobytes()
    # Alternate loud speech and quiet ambient; VAD marks loud frames as speech (0.9)
    frames = [loud_speech if i % 2 == 0 else quiet for i in range(100)]
    stream = _FakeStream(frames)

    def fake_vad(tensor, fs):
        amp = float(tensor.abs().mean().item())
        return SimpleNamespace(item=lambda: 0.9 if amp > 0.1 else 0.05)

    messages: list[str] = []
    nf = audio_pipeline.AdaptiveNoiseFloor(min_floor=50.0, max_floor=1200.0, initial_floor=120.0)
    calibrated = nf.calibrate_room(stream, fake_vad, duration_s=3.0, print_fn=messages.append)

    assert any("Getting used to your room" in m for m in messages)
    # Loud 8000-RMS frames were skipped, so calibrated floor reflects quiet 40-RMS (~40*1.6+35 = 99)
    assert 50.0 <= calibrated < 200.0


def test_noise_floor_gradual_bounded_and_pauses_on_speaking_or_media():
    import audio_pipeline

    nf = audio_pipeline.AdaptiveNoiseFloor(min_floor=60.0, max_floor=500.0, initial_floor=150.0, alpha=0.05)

    # Ignored when Akira speaks
    assert nf.update_silent(400.0, 0.05, akira_speaking=True, media_playing=False) is False
    assert nf.current_floor == 150.0

    # Paused when media plays (does NOT reset or jump)
    assert nf.update_silent(400.0, 0.05, akira_speaking=False, media_playing=True) is False
    assert nf.current_floor == 150.0

    # Ignored on speech frames
    assert nf.update_silent(400.0, 0.80, akira_speaking=False, media_playing=False) is False
    assert nf.current_floor == 150.0

    # Silent non-speech frame updates gradually toward target
    assert nf.update_silent(300.0, 0.05, akira_speaking=False, media_playing=False) is True
    assert 150.0 < nf.current_floor < 170.0

    # Clamped within [min_floor, max_floor]
    for _ in range(300):
        nf.update_silent(5000.0, 0.01, akira_speaking=False, media_playing=False)
    assert 499.0 <= nf.current_floor <= 500.0

    for _ in range(400):
        nf.update_silent(0.0, 0.01, akira_speaking=False, media_playing=False)
    assert 60.0 <= nf.current_floor <= 61.0


def test_mic_change_triggers_recalibration():
    import audio_pipeline

    nf = audio_pipeline.AdaptiveNoiseFloor()
    assert nf.check_mic_changed((1, "Built-in Mic", 16000.0)) is False
    assert nf.check_mic_changed((1, "Built-in Mic", 16000.0)) is False
    assert nf.check_mic_changed((2, "Headset Mic", 16000.0)) is True


def test_transcribe_command_retries_groq_api_key_2_on_rate_limit(monkeypatch):
    import akira

    monkeypatch.setenv("SPEECH_API_KEY", "key-1")
    monkeypatch.setenv("GROQ_API_KEY", "key-1")
    monkeypatch.setenv("GROQ_API_KEY_2", "key-2")

    used_keys = []

    def fake_groq(api_key):
        used_keys.append(api_key)
        c = MagicMock()
        if api_key == "key-1":
            c.audio.transcriptions.create.side_effect = RuntimeError("429 Rate limit")
        else:
            c.audio.transcriptions.create.return_value = SimpleNamespace(text="YouTube pe lofi chalao")
        return c

    import builtins
    real_import = builtins.__import__

    def _forbid_whisper(name, *args, **kwargs):
        if name == "whisper" or name.startswith("whisper."):
            raise AssertionError("local Whisper must never be imported or loaded")
        return real_import(name, *args, **kwargs)

    audio = np.ones(16000, dtype=np.float32)
    with patch.object(akira, "Groq", side_effect=fake_groq), \
         patch("egress.check"), \
         patch.object(builtins, "__import__", side_effect=_forbid_whisper):
        result = akira.transcribe_command(audio)
    assert not hasattr(akira, "_transcribe_local")

    assert result == "YouTube pe lofi chalao"
    assert used_keys == ["key-1", "key-2"]


def test_tts_prefers_kokoro_cpu_falls_back_to_pyttsx3_and_keeps_edge_off(monkeypatch, capsys):
    import claude_handler

    monkeypatch.delenv("AKIRA_TTS_CLOUD", raising=False)
    monkeypatch.setenv("AKIRA_LOAD_MODE", "heavy")

    # 1. Kokoro succeeds on CPU when available
    fake_pipe = MagicMock(return_value=[("gs", "ps", np.zeros(1200, dtype=np.float32))])
    with patch.object(claude_handler, "_get_kokoro_pipeline", return_value=fake_pipe), \
         patch.object(claude_handler, "_play_tts_buffer") as mock_play:
        claude_handler.speak("Hello Akira", private=False)
        mock_play.assert_called_once()
        assert claude_handler._last_tts_metrics["engine"] == "kokoro"
        assert claude_handler._last_tts_metrics["locality"] == "LOCAL"
        fake_pipe.assert_called_once()
        assert fake_pipe.call_args.kwargs.get("voice") == claude_handler._KOKORO_DEFAULT_VOICE

    # 2. When Kokoro is unavailable, logs clearly and falls back to pyttsx3 (never edge_tts)
    fake_engine = MagicMock()
    with patch.object(claude_handler, "_get_kokoro_pipeline", return_value=None), \
         patch.object(claude_handler, "_kokoro_last_error", "ModuleNotFoundError: kokoro"), \
         patch("claude_handler.pyttsx3") as mock_pyttsx3, \
         patch("soundfile.read", return_value=(np.zeros(800, dtype=np.float32), 22050)), \
         patch.object(claude_handler, "_play_tts_buffer") as mock_play:
        mock_pyttsx3.init.return_value = fake_engine
        claude_handler.speak("Fallback check", private=False)
        out = capsys.readouterr().out
        assert "falling back to local pyttsx3" in out.lower()
        assert claude_handler._last_tts_metrics["engine"] == "pyttsx3"
        assert claude_handler._last_tts_metrics["locality"] == "LOCAL"
        mock_play.assert_called_once()


def test_tts_private_never_calls_edge_even_when_cloud_enabled(monkeypatch):
    import claude_handler

    monkeypatch.setenv("AKIRA_TTS_CLOUD", "1")
    monkeypatch.setenv("AKIRA_LOAD_MODE", "heavy")
    fake_pipe = MagicMock(return_value=[("gs", "ps", np.zeros(800, dtype=np.float32))])
    with patch.object(claude_handler, "_get_kokoro_pipeline", return_value=fake_pipe), \
         patch.object(claude_handler, "_play_tts_buffer"), \
         patch("edge_tts.Communicate", side_effect=AssertionError("edge_tts must never run on private=True")):
        claude_handler.speak("Secret local note", private=True)
        assert claude_handler._last_tts_metrics["engine"] == "kokoro"


def test_config_defaults_and_env_override(monkeypatch):
    import config

    monkeypatch.delenv("AKIRA_DEV_DIRECT_KEYS", raising=False)
    monkeypatch.delenv("GITHUB_APP_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_APP_SLUG", raising=False)
    assert config.get_bool("AKIRA_DEV_DIRECT_KEYS", True) is True
    assert config.GITHUB_APP_CLIENT_ID == ""
    assert config.GITHUB_APP_SLUG == ""

    monkeypatch.setenv("AKIRA_DEV_DIRECT_KEYS", "false")
    assert config.get_bool("AKIRA_DEV_DIRECT_KEYS", True) is False


def test_groq_api_key_2_fallback(monkeypatch):
    import claude_handler

    monkeypatch.setenv("GROQ_API_KEY", "bad-key-1")
    monkeypatch.setenv("GROQ_API_KEY_2", "good-key-2")
    monkeypatch.delenv("SPEECH_API_KEY", raising=False)

    used_keys = []

    def fake_groq_client(api_key):
        used_keys.append(api_key)
        return MagicMock()

    calls = [0]

    def fake_chat_create(client, **kwargs):
        calls[0] += 1
        if calls[0] == 1:
            raise RuntimeError("429 rate limit")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok from key 2"))])

    with patch("groq.Groq", side_effect=fake_groq_client), \
         patch("egress.groq_chat_create", side_effect=fake_chat_create):
        out = claude_handler._groq_fallback_call("sys", "user", egress_label="ROUTING")

    assert out == "ok from key 2"
    assert used_keys == ["bad-key-1", "good-key-2"]


def test_transcribe_command_no_local_fallback_on_groq_error(monkeypatch):
    import akira

    monkeypatch.setenv("SPEECH_API_KEY", "dummy-key")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY_2", raising=False)
    fake_client = MagicMock()
    fake_client.audio.transcriptions.create.side_effect = RuntimeError("Groq 500")
    audio = np.ones(16000, dtype=np.float32)

    import builtins
    real_import = builtins.__import__

    def _forbid_whisper(name, *args, **kwargs):
        if name == "whisper" or name.startswith("whisper."):
            raise AssertionError("local Whisper must never be imported or loaded")
        return real_import(name, *args, **kwargs)

    with patch.object(akira, "Groq", return_value=fake_client), \
         patch.object(akira, "groq_client", fake_client), \
         patch("egress.check"), \
         patch.object(akira, "speak_and_wait") as mock_speak, \
         patch.object(builtins, "__import__", side_effect=_forbid_whisper):
        res = akira.transcribe_command(audio)
    assert not hasattr(akira, "_transcribe_local")

    assert res == ""
    mock_speak.assert_called_once()
    assert "groq" in mock_speak.call_args.args[0].lower()


def test_unified_pipeline_routes_hinglish_and_sleep_without_claude(monkeypatch):
    """Both akira.py and text_mode.py route via routing_pipeline (rules -> Groq),
    with Claude disabled and actions mocked."""
    import akira
    import text_mode
    import routing_pipeline

    monkeypatch.setenv("AKIRA_DISABLE_CLAUDE", "true")
    monkeypatch.setenv("AKIRA_ROUTING_MODE", "tiered")

    cases = [
        ("brave kholo", "open_application", "brave"),
        ("volume kam karo", "adjust_volume", "-10"),
        ("sleep the pc", "sleep_pc", ""),
    ]

    for utt, expected_action, expected_param in cases:
        with patch("claude_handler.ask_akira", side_effect=AssertionError("Claude must not be called")), \
             patch("tiered_classifier._call_groq_router", side_effect=AssertionError("Rules should match in <1ms")):
            # 1. Voice entry point
            env_voice = akira.get_akira_response(utt, raw_text=utt)
            assert env_voice is not None
            assert env_voice.get("mode") == "command"
            assert env_voice.get("action") == expected_action
            assert env_voice.get("parameter") == expected_param

            # 2. Text entry point (uses exact same routing_pipeline)
            env_text = routing_pipeline.route_utterance(utt, raw_text=utt, session_id="text_mode")
            assert env_text.get("mode") == "command"
            assert env_text.get("action") == expected_action
            assert env_text.get("parameter") == expected_param

    # text_mode.handle_utterance runs with mocked executor + denies confirmation for sleep_pc
    with patch("executor.execute", return_value={"success": True, "message": "mocked"}) as mock_exec, \
         patch("builtins.input", return_value="n"):
        text_mode.handle_utterance("brave kholo")
        assert mock_exec.called
        assert mock_exec.call_args.args[0] == "open_application"

        mock_exec.reset_mock()
        text_mode.handle_utterance("volume kam karo")
        assert mock_exec.called
        assert mock_exec.call_args.args[0] == "adjust_volume"

        mock_exec.reset_mock()
        text_mode.handle_utterance("sleep the pc")
        mock_exec.assert_not_called()  # gated and declined with "n"


def test_youtube_play_close_all_confirmations_no_hallucination_and_recent_turns(monkeypatch):
    import akira
    import routing_pipeline
    import tiered_classifier as tc
    import text_mode

    monkeypatch.setenv("AKIRA_DISABLE_CLAUDE", "true")
    monkeypatch.setenv("AKIRA_ROUTING_MODE", "tiered")
    routing_pipeline.clear_recent_turns()

    # 1. YouTube English & Hinglish play/search route to youtube_control with space-separated param
    with patch("tiered_classifier._call_groq_router", side_effect=AssertionError("fast path should match")):
        for phrase, expected_param in [
            ("youtube pe bekhauf chalao", "play bekhauf"),
            ("play lofi beats on youtube", "play lofi beats"),
            ("search python tutorials on youtube", "search python tutorials"),
        ]:
            env = routing_pipeline.route_utterance(phrase, raw_text=phrase, session_id="s1")
            assert env["mode"] == "command"
            assert env["action"] == "youtube_control"
            assert env["parameter"] == expected_param

    # 2. "close all apps" refuses cleanly and never picks one app
    for phrase in ("close all apps", "close everything", "sab apps band karo"):
        env = routing_pipeline.route_utterance(phrase, raw_text=phrase, session_id="s1")
        assert env["mode"] == "conversation"
        assert "close all" in env["response"].lower()
        assert not env.get("actions")

    # 3. Confirmations name action and target (for gated power/overwrite/kill actions)
    assert akira._confirmation_prompt([{"action": "close_application", "parameter": "brave"}]) == "Close Brave?"
    assert akira._confirmation_prompt([{"action": "sleep_pc", "parameter": ""}]) == "Put your PC to sleep?"
    assert akira._confirmation_prompt([{"action": "delete_files", "parameter": "notes.txt"}]) == "Delete notes.txt?"
    guarded, _ = akira.guard_action_envelope({
        "mode": "command",
        "actions": [{"action": "write_file", "parameter": "notes.txt|hello"}],
        "confirmation_message": "Are you sure?",
    })
    assert guarded["confirmation_message"] == "Overwrite notes.txt?"

    # 4. Routing failure says so plainly — NEVER escalates to chat brain to hallucinate
    with patch("tiered_classifier._call_groq_router", return_value={"escalate": True, "reason": "groq_call_failed: 400"}), \
         patch("tiered_classifier.escalate_to_free_brain", side_effect=AssertionError("must not call chat brain on routing failure")):
        env = routing_pipeline.route_utterance("do some weird thing on my pc", session_id="s1")
        assert env["mode"] == "conversation"
        assert env.get("_routing_failed") is True
        assert "nothing was run" in env["response"].lower()

    # 5. Hallucination filter catches "Opening..." / "Playing..." in conversation mode
    for bad in ("Opening Brave for you.", "Sure, playing Bekhauf on YouTube!", "I've closed Chrome."):
        cleaned = tc._enforce_no_action_hallucinations(bad)
        assert "didn't run any action" in cleaned.lower()

    # 6. Recent turns stored locally (private turns redacted), and follow-ups ask to
    #    say it in full instead of sending history to the cloud.
    routing_pipeline.clear_recent_turns("shared_sess")
    routing_pipeline.record_turn("shared_sess", "explain docker", "Docker packages apps in containers.")
    routing_pipeline.record_turn("shared_sess", "remember my pin is 9999", "Saved.", private=True)
    block = routing_pipeline.format_recent_turns("shared_sess")
    assert "explain docker" in block
    assert "Docker packages apps in containers." in block
    assert "9999" not in block

    captured_calls = []
    def fake_groq(utter, delta_context=None, timeout=12.0, session_id=None):
        captured_calls.append((utter, delta_context))
        return {"mode": "conversation", "response": "Here is more detail on Docker."}

    with patch("tiered_classifier._call_groq_router", side_effect=fake_groq):
        env = routing_pipeline.route_utterance("more detailed", session_id="shared_sess")
    assert not captured_calls, "History-dependent follow-up must not send history to Groq"
    assert env["mode"] == "conversation"
    assert env.get("_followup_needs_full_request") is True
    assert "in full" in env["response"].lower()


def test_shared_dangerous_actions_union_between_voice_and_text():
    import akira
    import guard_rules
    import text_mode

    assert guard_rules.is_dangerous_step is akira._is_dangerous_step
    assert guard_rules.is_dangerous_step is text_mode._is_dangerous_step
    # No-confirm everyday actions (open, search, play, click, volume, screenshot, graceful close)
    for no_confirm in ("open_application", "web_search", "youtube_control", "click",
                       "adjust_volume", "set_volume", "screenshot", "close_application"):
        assert no_confirm not in guard_rules.DANGEROUS_ACTIONS
        assert guard_rules.is_dangerous_step({"action": no_confirm, "parameter": "x"}) is False

    # Confirm-once dangerous actions (power, overwrite, force kill, forget)
    for act in ("forget", "kill_process", "write_file", "edit_file", "shutdown_pc", "sleep_pc", "restart_pc", "restore_files"):
        assert act in guard_rules.DANGEROUS_ACTIONS
        assert guard_rules.is_dangerous_step({"action": act, "parameter": "x"}) is True


def test_wait_for_kokoro_warmup_waits_for_thread(monkeypatch):
    import threading
    import time
    import claude_handler

    monkeypatch.setenv("AKIRA_LOAD_MODE", "heavy")
    done = []

    def slow_warm():
        time.sleep(0.05)
        done.append(True)

    t = threading.Thread(target=slow_warm, daemon=True)
    t.start()
    with patch.object(claude_handler, "_kokoro_warmup_thread", t):
        claude_handler.wait_for_kokoro_warmup(timeout=2.0)
    assert done == [True]


def test_voice_check_has_no_local_whisper_benchmark_flags():
    import voice_check

    parser = voice_check.build_parser()
    opts = {opt for act in parser._actions for opt in act.option_strings}
    assert "--benchmark-stt" not in opts
    assert "--whisper-model" not in opts


def test_voice_check_tts_mode_offline(monkeypatch):
    import claude_handler
    import voice_check

    monkeypatch.delenv("AKIRA_TTS_CLOUD", raising=False)
    monkeypatch.setenv("AKIRA_LOAD_MODE", "heavy")
    fake_pipe = MagicMock(return_value=[("gs", "ps", np.zeros(800, dtype=np.float32))])
    with patch.object(claude_handler, "_get_kokoro_pipeline", return_value=fake_pipe), \
         patch.object(claude_handler, "_play_tts_buffer"):
        rc = voice_check.main(["--tts", "--text", "Voice test"])
    assert rc == 0
