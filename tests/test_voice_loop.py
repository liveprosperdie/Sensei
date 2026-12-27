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


def test_local_whisper_uses_in_memory_multilingual_audio_no_file(monkeypatch):
    import akira

    monkeypatch.delenv("AKIRA_STT_CLOUD", raising=False)
    monkeypatch.setenv("AKIRA_LOCAL_WHISPER_MODEL", "base")

    fake_model = MagicMock()
    fake_model.transcribe.return_value = {"text": "YouTube pe lofi chalao"}

    audio = np.ones(16000, dtype=np.int16) * 1000
    with patch.object(akira, "_get_local_whisper_model", return_value=fake_model) as mock_get, \
         patch.object(tempfile, "NamedTemporaryFile", side_effect=AssertionError("must not write wav file")):
        result = akira.transcribe_command(audio)

    assert result == "YouTube pe lofi chalao"
    mock_get.assert_called_once()
    args, kwargs = fake_model.transcribe.call_args
    assert isinstance(args[0], np.ndarray)
    assert args[0].dtype == np.float32
    assert kwargs.get("fp16") is False
    assert "language" not in kwargs  # multilingual auto-detect for English + Hinglish


def test_tts_prefers_kokoro_cpu_falls_back_to_pyttsx3_and_keeps_edge_off(monkeypatch, capsys):
    import claude_handler

    monkeypatch.delenv("AKIRA_TTS_CLOUD", raising=False)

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
    fake_pipe = MagicMock(return_value=[("gs", "ps", np.zeros(800, dtype=np.float32))])
    with patch.object(claude_handler, "_get_kokoro_pipeline", return_value=fake_pipe), \
         patch.object(claude_handler, "_play_tts_buffer"), \
         patch("edge_tts.Communicate", side_effect=AssertionError("edge_tts must never run on private=True")):
        claude_handler.speak("Secret local note", private=True)
        assert claude_handler._last_tts_metrics["engine"] == "kokoro"


def test_voice_check_tts_mode_offline(monkeypatch):
    import claude_handler
    import voice_check

    monkeypatch.delenv("AKIRA_TTS_CLOUD", raising=False)
    fake_pipe = MagicMock(return_value=[("gs", "ps", np.zeros(800, dtype=np.float32))])
    with patch.object(claude_handler, "_get_kokoro_pipeline", return_value=fake_pipe), \
         patch.object(claude_handler, "_play_tts_buffer"):
        rc = voice_check.main(["--tts", "--text", "Voice test"])
    assert rc == 0
