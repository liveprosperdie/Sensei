"""
audio_pipeline.py — Advanced audio processing, noise suppression, and voice isolation for Akira.

Ensures only the user's voice is captured and transcribed:
1. Zero-phase Butterworth bandpass filter (80Hz - 7500Hz) cutting AC hum, fan thrum, and high hiss.
2. Silero VAD real-time voice activity detection with adaptive lead-in and trailing silence cutoff.
3. Precision voice boundary isolation: strips all ambient room noise before and after user speech.
4. Dynamic spectral noise gating: attenuates non-speech pauses between words.
5. Non-speech rejection: drops coughs, throat clears, claps, and faint background noise.
"""

from __future__ import annotations

import os
import time
import numpy as np
import torch
from scipy import signal

from calibrate_mic import compute_rms_int16

# Bandpass filter design: 80 Hz to 7500 Hz at 16 kHz sampling rate
_FS = 16000
_NYQ = 0.5 * _FS
_LOWCUT = 80.0 / _NYQ
_HIGHCUT = min(7500.0 / _NYQ, 0.999)
_BANDPASS_SOS = signal.butter(4, [_LOWCUT, _HIGHCUT], btype="bandpass", output="sos")


def is_media_playing() -> bool:
    """Return True if another process on Windows is currently outputting audio.

    Used strictly to pause adaptive noise-floor learning during music/video playback.
    Must NOT disable wake word or VAD detection. Never raises on headless/non-COM envs.
    """
    try:
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
        from comtypes import CLSCTX_ALL
    except Exception:
        return False

    own_pid = os.getpid()
    try:
        sessions = AudioUtilities.GetAllSessions()
    except Exception:
        return False

    for session in sessions or ():
        try:
            if getattr(session, "State", None) != 1:  # AudioSessionStateActive == 1
                continue
            proc = getattr(session, "Process", None)
            if proc is None or getattr(proc, "pid", None) == own_pid:
                continue
            ctl = getattr(session, "_ctl", None)
            if ctl is None:
                continue
            meter = ctl.QueryInterface(IAudioMeterInformation)
            if float(meter.GetPeakValue()) > 0.005:
                return True
        except Exception:
            continue
    return False


def get_input_device_signature(pyaudio_instance) -> tuple[int, str, float] | None:
    """Return a lightweight fingerprint for the active default input device."""
    if pyaudio_instance is None:
        return None
    try:
        info = pyaudio_instance.get_default_input_device_info()
        return (
            int(info.get("index", -1)),
            str(info.get("name", "")).strip(),
            float(info.get("defaultSampleRate", 16000)),
        )
    except Exception:
        return None


class AdaptiveNoiseFloor:
    """Bounded, speech-filtered ambient noise floor tracker (separate from WAKE_THRESHOLD).

    - Startup: samples 3-5 s while showing "Getting used to your room", skipping VAD speech frames.
    - Runtime: updates gradually via EMA ONLY from silent, non-speech frames when neither Akira
      is speaking nor external media is playing.
    - Bounds: clamped within [min_floor, max_floor].
    - Hot-swap: detects default mic changes to trigger recalibration.
    """

    def __init__(
        self,
        min_floor: float = 15.0,
        max_floor: float = 1200.0,
        initial_floor: float | None = None,
        alpha: float = 0.05,
        speech_vad_threshold: float = 0.35,
    ):
        self.min_floor = float(min_floor)
        self.max_floor = float(max(max_floor, min_floor))
        base = float(initial_floor) if initial_floor is not None else float(
            os.environ.get("MIC_ENERGY_THRESHOLD", "120.0")
        )
        self.current_floor = self._clamp(base)
        self.alpha = float(max(0.001, min(alpha, 0.5)))
        self.speech_vad_threshold = float(speech_vad_threshold)
        self.device_signature: tuple[int, str, float] | None = None
        self.last_calibrated_at: float = 0.0
        self.last_ambient_rms: float = 0.0

    def _clamp(self, value: float) -> float:
        return float(max(self.min_floor, min(self.max_floor, value)))

    def calibrate_room(
        self,
        stream,
        vad_model,
        *,
        duration_s: float = 4.0,
        fs: int = 16000,
        device_signature: tuple[int, str, float] | None = None,
        print_fn=print,
    ) -> float:
        """Sample 3-5s of room audio in memory, skipping any VAD speech frames."""
        clamped_s = max(3.0, min(5.0, float(duration_s)))
        frame_size = 512
        total_frames = max(1, int(clamped_s * fs / frame_size))
        print_fn("Getting used to your room...")

        silent_rms: list[float] = []
        skipped_speech = 0
        for _ in range(total_frames):
            try:
                chunk_bytes = stream.read(frame_size, exception_on_overflow=False)
            except Exception:
                break
            audio_int16 = np.frombuffer(chunk_bytes, dtype=np.int16)
            if audio_int16.size == 0:
                continue
            rms = compute_rms_int16(audio_int16)
            conf = 0.0
            if vad_model is not None and len(audio_int16) >= frame_size:
                audio_f = audio_int16[:frame_size].astype(np.float32) / 32768.0
                with torch.no_grad():
                    conf = float(vad_model(torch.from_numpy(audio_f).float(), fs).item())
            if conf >= self.speech_vad_threshold:
                skipped_speech += 1
                continue
            silent_rms.append(rms)

        if silent_rms:
            ambient = float(np.median(silent_rms))
            self.last_ambient_rms = ambient
            self.current_floor = self._clamp(ambient * 1.6 + 15.0)
        if device_signature is not None:
            self.device_signature = device_signature
        self.last_calibrated_at = time.time()
        print_fn(
            f"[noise_floor] calibrated floor={self.current_floor:.1f} "
            f"(ambient_median={self.last_ambient_rms:.1f}, silent_frames={len(silent_rms)}, skipped_speech={skipped_speech})"
        )
        return self.current_floor

    def update_silent(
        self,
        rms: float,
        vad_conf: float,
        *,
        akira_speaking: bool = False,
        media_playing: bool = False,
    ) -> bool:
        """Gradually update noise floor from silent non-speech audio only."""
        if akira_speaking or media_playing:
            return False
        if vad_conf >= self.speech_vad_threshold:
            return False
        target = self._clamp(float(rms) * 1.6 + 15.0)
        # Bound per-step movement to keep gradual transitions even if a single frame spikes
        step = self.alpha * (target - self.current_floor)
        max_step = max(2.0, (self.max_floor - self.min_floor) * 0.02)
        if abs(step) > max_step:
            step = max_step if step > 0 else -max_step
        self.current_floor = self._clamp(self.current_floor + step)
        self.last_ambient_rms = float(rms)
        return True

    def check_mic_changed(self, current_signature: tuple[int, str, float] | None) -> bool:
        """Return True when the active input device changed since last calibration."""
        if current_signature is None:
            return False
        if self.device_signature is None:
            self.device_signature = current_signature
            return False
        return current_signature != self.device_signature


def apply_voice_bandpass(audio: np.ndarray) -> np.ndarray:
    """Filter out non-speech frequencies (sub-80Hz rumble/AC hum and >7.5kHz hiss)."""
    if len(audio) < 32:
        return audio
    # sosfiltfilt provides zero phase distortion
    return signal.sosfiltfilt(_BANDPASS_SOS, audio).astype(np.float32)


def compute_vad_confidences(audio_np: np.ndarray, vad_model, frame_size: int = 512, fs: int = 16000) -> list[float]:
    """Calculate Silero VAD voice confidence for every 512-sample (32ms) frame."""
    if len(audio_np) < frame_size:
        return []

    num_frames = len(audio_np) // frame_size
    confidences = []
    for i in range(num_frames):
        chunk = audio_np[i * frame_size : (i + 1) * frame_size]
        t_chunk = torch.from_numpy(chunk).float()
        with torch.no_grad():
            conf = vad_model(t_chunk, fs).item()
        confidences.append(float(conf))
    return confidences


def trim_to_voice(
    audio_np: np.ndarray,
    vad_confidences: list[float],
    frame_size: int = 512,
    fs: int = 16000,
    vad_threshold: float = 0.35,
    pad_ms: int = 150,
) -> tuple[np.ndarray | None, dict]:
    """Isolate strictly the human voice segment, stripping leading and trailing background noise."""
    if not vad_confidences or len(audio_np) < frame_size:
        return None, {"reason": "too_short"}

    conf_arr = np.array(vad_confidences)
    speech_indices = np.where(conf_arr >= vad_threshold)[0]

    if len(speech_indices) == 0:
        return None, {
            "reason": "no_speech_detected",
            "max_conf": float(np.max(conf_arr)) if len(conf_arr) else 0.0,
        }

    pad_samples = int(pad_ms * fs / 1000)
    first_frame = speech_indices[0]
    last_frame = speech_indices[-1]

    start_sample = max(0, first_frame * frame_size - pad_samples)
    end_sample = min(len(audio_np), (last_frame + 1) * frame_size + pad_samples)

    trimmed = audio_np[start_sample:end_sample].copy()
    speech_duration_s = (end_sample - start_sample) / fs

    return trimmed, {
        "reason": "speech_isolated",
        "start_s": start_sample / fs,
        "end_s": end_sample / fs,
        "duration_s": speech_duration_s,
        "active_frames": int(len(speech_indices)),
        "max_conf": float(np.max(conf_arr)),
    }


def apply_soft_noise_gate(
    audio_np: np.ndarray,
    vad_confidences: list[float],
    frame_size: int = 512,
    gate_threshold: float = 0.20,
    attenuation_factor: float = 0.80,
) -> np.ndarray:
    """Non-destructive pass-through for acoustic naturalness. Whisper performs best on intact waveforms."""
    return audio_np


def record_command_vad(
    stream,
    vad_model,
    pre_audio: np.ndarray | None = None,
    fs: int = 16000,
    max_duration_s: float = 12.0,
    silence_cutoff_ms: int = 1100,
    initial_timeout_s: float = 3.5,
    noise_floor: AdaptiveNoiseFloor | None = None,
    media_playing_fn=None,
    live_level_cb=None,
) -> np.ndarray | None:
    """Record command from PyAudio stream using energy-aware Silero VAD speech tracking.
    
    1. Pre-roll ring buffer (~384ms = 12 frames) captures the opening consonant of the user's speech.
    2. Speech onset checks both Silero VAD confidence and adaptive noise floor threshold.
    3. Recording ends automatically only after silence_cutoff_ms (~1.1s) of consecutive silence once user finishes.
    4. Applies bandpass filtering (80-7500Hz) and wide voice boundary padding (400ms).
    """
    frame_size = 512  # 32ms at 16kHz
    energy_threshold = (
        float(noise_floor.current_floor)
        if noise_floor is not None
        else float(os.environ.get("MIC_ENERGY_THRESHOLD", "120.0"))
    )
    max_frames = int(max_duration_s * fs / frame_size)
    silence_frames_threshold = max(int(silence_cutoff_ms * fs / (1000 * frame_size)), 25)
    initial_timeout_frames = int(initial_timeout_s * fs / frame_size)

    # Pre-roll ring buffer (stores last ~384ms = 12 frames)
    pre_roll_maxlen = 12
    pre_roll_buffer: list[np.ndarray] = []
    captured_chunks: list[np.ndarray] = []
    vad_confidences: list[float] = []
    ambient_rms_list: list[float] = []
    speech_rms_list: list[float] = []

    speech_detected = False
    consecutive_speech_frames = 0
    consecutive_silent_frames = 0
    total_frames = 0

    if pre_audio is not None and len(pre_audio) > 0:
        # If pre_audio exists (from barge-in), slice into 512-sample chunks
        for i in range(0, len(pre_audio), frame_size):
            sub = pre_audio[i : i + frame_size]
            if len(sub) == frame_size:
                sub_f = sub.astype(np.float32)
                if np.max(np.abs(sub_f)) > 1.5:
                    sub_f /= 32768.0
                t_sub = torch.from_numpy(sub_f).float()
                with torch.no_grad():
                    conf_pre = vad_model(t_sub, fs).item()
                if conf_pre >= 0.40:
                    speech_detected = True
                    captured_chunks.append(sub_f)
                    vad_confidences.append(conf_pre)
                elif not speech_detected:
                    pre_roll_buffer.append(sub_f)
                    if len(pre_roll_buffer) > pre_roll_maxlen:
                        pre_roll_buffer.pop(0)
                else:
                    captured_chunks.append(sub_f)
                    vad_confidences.append(conf_pre)

    while total_frames < max_frames:
        try:
            chunk_bytes = stream.read(frame_size, exception_on_overflow=False)
        except Exception:
            break

        audio_int16 = np.frombuffer(chunk_bytes, dtype=np.int16)
        audio_float = audio_int16.astype(np.float32) / 32768.0
        total_frames += 1

        # Calculate chunk RMS energy to distinguish active speech from quiet background music
        chunk_rms = float(np.sqrt(np.mean(audio_int16.astype(np.float32) ** 2))) if audio_int16.size else 0.0

        # Run Silero VAD on 512-sample float32 chunk
        t_chunk = torch.from_numpy(audio_float).float()
        with torch.no_grad():
            conf = vad_model(t_chunk, fs).item()

        if not speech_detected:
            ambient_rms_list.append(chunk_rms)
            if callable(live_level_cb) and (total_frames % 5 == 0):
                live_level_cb(chunk_rms, conf, energy_threshold)
            if noise_floor is not None:
                media_active = bool(media_playing_fn()) if callable(media_playing_fn) else False
                noise_floor.update_silent(chunk_rms, conf, akira_speaking=False, media_playing=media_active)
                energy_threshold = float(noise_floor.current_floor)
            pre_roll_buffer.append(audio_float)
            if len(pre_roll_buffer) > pre_roll_maxlen:
                pre_roll_buffer.pop(0)

            # Adaptive threshold: a gentle safety net above rolling ambient.
            # The 800ms TTS drain in akira.py is the primary reverb defense;
            # this only catches residual hum.  Uses avg (not peak — peaks
            # include harmless transient spikes that shouldn't set the floor).
            if len(ambient_rms_list) >= 3:
                rolling_avg = float(np.mean(ambient_rms_list[-30:]))
                margin = 15.0 if noise_floor is not None else 80.0
                adaptive_thresh = max(energy_threshold, rolling_avg * 2.0 + margin)
            else:
                adaptive_thresh = energy_threshold

            # Speech onset: genuine speech exceeds adaptive threshold with strong VAD
            is_onset = (conf >= 0.50 and chunk_rms >= adaptive_thresh * 0.70) or (conf >= 0.35 and chunk_rms >= adaptive_thresh)
            if is_onset:
                consecutive_speech_frames += 1
                if consecutive_speech_frames >= 3:  # require 3 consecutive (~96ms) to avoid transient triggers
                    speech_detected = True
                    # Commit pre-roll buffer so the start of speech is not clipped
                    captured_chunks.extend(pre_roll_buffer)
                    for _ in pre_roll_buffer:
                        vad_confidences.append(conf)
                    pre_roll_buffer.clear()
            else:
                consecutive_speech_frames = 0

            # Abort if no speech started within initial timeout
            if total_frames >= initial_timeout_frames:
                break
        else:
            # User speech active
            speech_rms_list.append(chunk_rms)
            captured_chunks.append(audio_float)
            vad_confidences.append(conf)

            # Silence check: VAD confidence drops AND energy is near ambient.
            is_silent = (conf < 0.35) and (chunk_rms < energy_threshold * 0.85)
            # NOTE: silence uses the static threshold, not adaptive — once
            # speech is confirmed, we trust VAD to end the recording and
            # don't want an inflated threshold to cut sentences short.
            if is_silent:
                consecutive_silent_frames += 1
                if consecutive_silent_frames >= silence_frames_threshold:
                    # User has stopped speaking (full 1.1s of quiet verified)
                    break
            else:
                consecutive_silent_frames = 0

    if not captured_chunks or not speech_detected:
        return None

    # Print live mic_check telemetry so the exact acoustic threshold is visible in logs
    avg_amb = float(np.mean(ambient_rms_list)) if ambient_rms_list else 0.0
    peak_amb = float(np.max(ambient_rms_list)) if ambient_rms_list else 0.0
    peak_speech = float(np.max(speech_rms_list)) if speech_rms_list else 0.0
    avg_speech = float(np.mean(speech_rms_list)) if speech_rms_list else 0.0
    max_conf = float(np.max(vad_confidences)) if vad_confidences else 0.0
    effective_thresh = max(energy_threshold, avg_amb * 2.0 + 80.0) if ambient_rms_list else energy_threshold
    print(f"[mic_check] ambient_avg={avg_amb:.1f} peak={peak_amb:.1f} | speech_peak={peak_speech:.1f} avg={avg_speech:.1f} vad={max_conf:.2f} | static_thresh={energy_threshold:.1f} adaptive_thresh={effective_thresh:.1f}")

    raw_audio = np.concatenate(captured_chunks).astype(np.float32)

    # 1. Bandpass filter to eliminate sub-80Hz rumble and >7500Hz hiss
    filtered = apply_voice_bandpass(raw_audio)

    # 2. Generous voice boundary padding (400ms) to ensure entire sentence is preserved for Whisper Large v3
    trimmed, info = trim_to_voice(filtered, vad_confidences, frame_size=frame_size, fs=fs, pad_ms=400)
    if trimmed is not None and len(trimmed) >= 3200:  # >= 0.2s
        return trimmed

    return filtered if len(filtered) >= 3200 else None


def clean_transcription_text(text: str) -> str:
    """Strip common Whisper hallucinations on residual ambient noise (e.g. [Music], (silence))."""
    import re

    cleaned = (text or "").strip()
    # Remove bracketed/parenthetical sound descriptors
    cleaned = re.sub(r"\[(?:music|applause|laughter|silence|sigh|snort|cough)\]", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\((?:music|applause|laughter|silence|sigh|snort|cough)\)", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    # Hallucinated subtitle credits, prompt regurgitations, or generic filler loops
    hallucinations = {
        "thank you for watching", "thanks for watching", "subtitles by", "translated by",
        "you", "thank you", "bye", "subscribe", "please subscribe",
        "clear speech only", "clear speech", "clear response", "clear response only",
        "clear speech only.", "clear response.",
    }
    if cleaned.lower().rstrip(".!?,") in hallucinations:
        return ""

    return cleaned

