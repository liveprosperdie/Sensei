"""voice_check.py — Terminal diagnostic for Akira's local adaptive voice loop.

Runs NO system actions and executes NO LLM / executor routes.
Zero audio is ever saved to disk during local operation.

Usage:
    python voice_check.py --mic
    python voice_check.py --wake
    python voice_check.py --stt [--whisper-model base|small]
    python voice_check.py --benchmark-stt
    python voice_check.py --tts [--text "..."] [--private]
    python voice_check.py --loop [--rounds 2]
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import numpy as np

os.environ.setdefault("AKIRA_NO_LLAMA_AUTOSTART", "1")

import akira
import audio_pipeline
import claude_handler


def _require_mic_or_exit(need_wake: bool = False, calibrate_s: float = 4.0) -> dict:
    try:
        info = akira.startup_voice(
            calibrate_duration_s=calibrate_s,
            download_oww_models=False,
            start_vad_thread=False,
        )
    except Exception as exc:
        print(f"[ERROR] Microphone or voice model initialization failed: {type(exc).__name__}: {exc}")
        print("[HINT] Connect/enable a microphone in Windows Sound settings, then retry.")
        sys.exit(1)
    if need_wake and not info.get("wake_model_loaded"):
        print("[WARN] akira.onnx not loaded — wake score will use VAD speech fallback.")
    return info


def run_mic_mode(seconds: float = 5.0, calibrate_s: float = 4.0) -> int:
    info = _require_mic_or_exit(need_wake=False, calibrate_s=calibrate_s)
    nf = akira.noise_floor_tracker
    print(
        f"[MIC] device={info.get('device_signature')} | "
        f"noise_floor={nf.current_floor:.1f} (min={nf.min_floor:.1f}, max={nf.max_floor:.1f}) | "
        f"startup_ms={info['timings_ms']}"
    )
    deadline = time.time() + max(1.0, seconds)
    while time.time() < deadline:
        cur_sig = audio_pipeline.get_input_device_signature(akira.mic)
        if nf.check_mic_changed(cur_sig):
            print("[MIC] Default microphone changed — recalibrating room noise floor...")
            akira.shutdown_voice()
            akira.startup_voice(calibrate_duration_s=calibrate_s, start_vad_thread=False, noise_floor=nf)
        chunk = akira.stream.read(512, exception_on_overflow=False)
        audio_np = np.frombuffer(chunk, dtype=np.int16)
        rms = audio_pipeline.compute_rms_int16(audio_np)
        vad_conf = float(
            akira.vad_model(
                akira.torch.from_numpy(audio_np.astype(np.float32) / 32768.0).float(), 16000
            ).item()
        )
        media = audio_pipeline.is_media_playing()
        updated = nf.update_silent(rms, vad_conf, akira_speaking=False, media_playing=media)
        print(
            f"[MIC] rms={rms:6.1f} vad={vad_conf:.2f} media={media} "
            f"floor_updated={updated} noise_floor={nf.current_floor:.1f}"
        )
        time.sleep(0.15)
    akira.shutdown_voice()
    return 0


def run_wake_mode(seconds: float = 15.0, calibrate_s: float = 4.0) -> int:
    info = _require_mic_or_exit(need_wake=True, calibrate_s=calibrate_s)
    nf = akira.noise_floor_tracker
    print(
        f"[WAKE] key={info.get('wake_key')} threshold={akira.WAKE_THRESHOLD} "
        f"noise_floor={nf.current_floor:.1f} (media playback does NOT disable wake word)"
    )
    max_score = 0.0
    deadline = time.time() + max(1.0, seconds)
    try:
        while time.time() < deadline:
            chunk = akira.stream.read(1280, exception_on_overflow=False)
            audio_np = np.frombuffer(chunk, dtype=np.int16)
            scores = akira.oww_model.predict(audio_np) if akira.oww_model else {}
            score = max(scores.values()) if scores else 0.0
            max_score = max(max_score, score)
            last_512 = audio_np[-512:].astype(np.float32) / 32768.0
            vad_conf = float(akira.vad_model(akira.torch.from_numpy(last_512).float(), 16000).item())
            rms = audio_pipeline.compute_rms_int16(audio_np)
            media = audio_pipeline.is_media_playing()
            nf.update_silent(rms, vad_conf, akira_speaking=False, media_playing=media)
            print(
                f"[WAKE] wake_score={score:.3f} (max={max_score:.3f}) "
                f"vad={vad_conf:.2f} media_playing={media} noise_floor={nf.current_floor:.1f}"
            )
            if score > akira.WAKE_THRESHOLD and vad_conf >= 0.20:
                print(f"[WAKE] TRIGGERED 'Akira'! wake_score={score:.3f} noise_floor={nf.current_floor:.1f}")
                return 0
    finally:
        akira.shutdown_voice()
    print(f"[WAKE] Finished window without trigger. max_wake_score={max_score:.3f}")
    return 0


def _check_stt_prereqs(cloud_enabled: bool) -> None:
    if cloud_enabled:
        key = (os.getenv("SPEECH_API_KEY") or os.getenv("GROQ_API_KEY") or "").strip()
        if not key:
            print("[ERROR] AKIRA_STT_CLOUD=1 is set, but SPEECH_API_KEY / GROQ_API_KEY is missing.")
            sys.exit(1)


def run_stt_mode(whisper_model: str = "base", calibrate_s: float = 4.0) -> int:
    cloud_enabled = os.environ.get("AKIRA_STT_CLOUD", "0").strip().lower() in ("1", "true", "yes", "on")
    _check_stt_prereqs(cloud_enabled)
    _require_mic_or_exit(need_wake=False, calibrate_s=calibrate_s)
    try:
        print(f"[STT] Speak now (noise_floor={akira.noise_floor_tracker.current_floor:.1f})...")
        t_vad = time.perf_counter()
        audio = akira.record_command(initial_timeout_s=6.0)
        vad_ms = round((time.perf_counter() - t_vad) * 1000, 1)
        if audio is None:
            print(f"[STT] No speech captured (vad_ms={vad_ms}, noise_floor={akira.noise_floor_tracker.current_floor:.1f})")
            return 1

        t_stt = time.perf_counter()
        if cloud_enabled:
            provider = "CLOUD"
            transcript = akira.transcribe_command(audio)
        else:
            provider = "LOCAL"
            transcript = akira._transcribe_local(audio, model_name=whisper_model)
        stt_ms = round((time.perf_counter() - t_stt) * 1000, 1)
        print(
            f"[STT] provider={provider} model={whisper_model} | "
            f"noise_floor={akira.noise_floor_tracker.current_floor:.1f} | "
            f"vad_ms={vad_ms} stt_ms={stt_ms} | transcript={transcript!r}"
        )
        return 0
    finally:
        akira.shutdown_voice()


def run_benchmark_stt_mode(rounds: int = 4, calibrate_s: float = 4.0) -> int:
    """Record English & Hinglish samples into RAM and compare multilingual base vs small on CPU."""
    _require_mic_or_exit(need_wake=False, calibrate_s=calibrate_s)
    prompts = [
        "English 1 (e.g., 'Open Notepad and read my notes')",
        "English 2 (e.g., 'Turn the volume up by twenty percent')",
        "Hinglish 1 (e.g., 'Akira, YouTube pe lofi music chalao')",
        "Hinglish 2 (e.g., 'Mera Downloads folder organize kar do')",
    ]
    recordings: list[tuple[str, np.ndarray]] = []
    try:
        for idx in range(max(1, rounds)):
            label = prompts[idx] if idx < len(prompts) else f"Sample {idx + 1}"
            print(f"\n[BENCH] Prompt {idx + 1}/{rounds}: Say {label}")
            print("        Speak NOW! (listening...)", flush=True)
            akira.flush_stream()
            audio = audio_pipeline.record_command_vad(
                akira.stream,
                akira.vad_model,
                initial_timeout_s=8.0,
                max_duration_s=12.0,
                noise_floor=akira.noise_floor_tracker,
                media_playing_fn=audio_pipeline.is_media_playing,
                live_level_cb=lambda rms, conf, th: print(
                    f"\r        [mic] rms={rms:6.1f} vad={conf:.2f} floor={th:5.1f}   ",
                    end="",
                    flush=True,
                ),
            )
            print()
            if audio is None:
                print(f"[BENCH] Skipped sample {idx + 1} (no speech detected).")
                continue
            recordings.append((label, audio))

        if not recordings:
            print("[BENCH] No speech samples captured.")
            return 1

        print("\n=== CPU MULTILINGUAL WHISPER BENCHMARK (base vs small) ===")
        for model_name in ("base", "small"):
            t_load = time.perf_counter()
            akira._get_local_whisper_model(model_name)
            load_ms = round((time.perf_counter() - t_load) * 1000, 1)
            print(f"\n--- Model: {model_name} (CPU load={load_ms}ms) ---")
            for label, audio in recordings:
                t0 = time.perf_counter()
                text = akira._transcribe_local(audio, model_name=model_name)
                elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                print(f"  {label}: time={elapsed_ms}ms | transcript={text!r}")
        return 0
    finally:
        akira.shutdown_voice()


def run_tts_mode(text: str = "Akira local voice check active.", private: bool = False) -> int:
    try:
        claude_handler.speak(text, private=private)
        meta = dict(claude_handler._last_tts_metrics)
        print(
            f"[TTS] engine={meta.get('engine', 'unknown')} voice={meta.get('voice', '?')} "
            f"provider={meta.get('locality', 'LOCAL')} | "
            f"ttfa_ms={meta.get('ttfa_ms', 0.0)} total_ms={meta.get('total_ms', 0.0)}"
        )
        return 0
    except Exception as exc:
        print(f"[ERROR] TTS failed: {type(exc).__name__}: {exc}")
        return 1


def run_loop_mode(rounds: int = 1, whisper_model: str = "base", calibrate_s: float = 4.0) -> int:
    cloud_stt = os.environ.get("AKIRA_STT_CLOUD", "0").strip().lower() in ("1", "true", "yes", "on")
    _check_stt_prereqs(cloud_stt)
    _require_mic_or_exit(need_wake=True, calibrate_s=calibrate_s)
    nf = akira.noise_floor_tracker
    os.environ["AKIRA_LOCAL_WHISPER_MODEL"] = whisper_model

    completed = 0
    try:
        print(
            f"[LOOP] Say 'Akira' to test (rounds={rounds}, whisper={whisper_model}, "
            f"noise_floor={nf.current_floor:.1f}). NO system actions will execute."
        )
        while completed < rounds:
            cur_sig = audio_pipeline.get_input_device_signature(akira.mic)
            if nf.check_mic_changed(cur_sig):
                print("[LOOP] Microphone changed — recalibrating...")
                akira.shutdown_voice()
                akira.startup_voice(calibrate_duration_s=calibrate_s, start_vad_thread=False, noise_floor=nf)

            if akira.akira_speaking:
                akira.flush_stream()
                time.sleep(0.02)
                continue

            chunk = akira.stream.read(1280, exception_on_overflow=False)
            audio_np = np.frombuffer(chunk, dtype=np.int16)
            scores = akira.oww_model.predict(audio_np) if akira.oww_model else {}
            score = max(scores.values()) if scores else 0.0
            last_512 = audio_np[-512:].astype(np.float32) / 32768.0
            vad_conf = float(akira.vad_model(akira.torch.from_numpy(last_512).float(), 16000).item())
            media = audio_pipeline.is_media_playing()

            if score > akira.WAKE_THRESHOLD and vad_conf >= 0.20:
                print(
                    f"[STAGE wake] wake_score={score:.3f} noise_floor={nf.current_floor:.1f} "
                    f"media_playing={media} status=LOCAL"
                )
                t_vad = time.perf_counter()
                audio = akira.record_command(initial_timeout_s=5.0)
                vad_ms = round((time.perf_counter() - t_vad) * 1000, 1)
                if audio is None:
                    print(f"[STAGE vad] No command speech (vad_ms={vad_ms}) — back to listening.")
                    continue

                t_stt = time.perf_counter()
                transcript = akira.transcribe_command(audio)
                stt_ms = round((time.perf_counter() - t_stt) * 1000, 1)
                stt_loc = "CLOUD" if cloud_stt else "LOCAL"
                print(f"[STAGE stt] provider={stt_loc} stt_ms={stt_ms} vad_ms={vad_ms} transcript={transcript!r}")

                reply = f"You said: {transcript}" if transcript else "I did not catch that."
                akira.akira_speaking = True
                try:
                    claude_handler.speak(reply, private=True)
                finally:
                    akira.akira_speaking = False
                    akira.flush_stream()
                    if akira.oww_model:
                        akira.oww_model.reset()
                    try:
                        akira.vad_model.reset_states()
                    except Exception:
                        pass
                meta = dict(claude_handler._last_tts_metrics)
                print(
                    f"[STAGE tts] engine={meta.get('engine')} provider={meta.get('locality', 'LOCAL')} "
                    f"ttfa_ms={meta.get('ttfa_ms')} total_ms={meta.get('total_ms')}"
                )
                completed += 1
            else:
                rms = audio_pipeline.compute_rms_int16(audio_np)
                nf.update_silent(rms, vad_conf, akira_speaking=akira.akira_speaking, media_playing=media)
        return 0
    finally:
        akira.shutdown_voice()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Akira local adaptive voice diagnostic (runs no system actions)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--mic", action="store_true", help="Calibrate room & inspect mic/noise-floor behavior")
    g.add_argument("--wake", action="store_true", help="Monitor live OpenWakeWord scores & noise floor")
    g.add_argument("--stt", action="store_true", help="Record one command and test Whisper transcription")
    g.add_argument("--benchmark-stt", action="store_true", help="Record English/Hinglish and benchmark base vs small")
    g.add_argument("--tts", action="store_true", help="Speak text using local TTS (Kokoro -> pyttsx3)")
    g.add_argument("--loop", action="store_true", help="Run wake -> record -> print -> speak-back loop")
    p.add_argument("--seconds", type=float, default=10.0, help="Duration for --mic / --wake")
    p.add_argument("--calibrate-s", type=float, default=4.0, help="Startup calibration duration (3-5s)")
    p.add_argument("--whisper-model", default="base", choices=["base", "small"], help="Whisper CPU model")
    p.add_argument("--rounds", type=int, default=1, help="Rounds for --loop or sample count for --benchmark-stt")
    p.add_argument("--text", default="Akira local voice check active.", help="Text for --tts")
    p.add_argument("--private", action="store_true", help="Force private local-only TTS check")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.mic:
        return run_mic_mode(seconds=args.seconds, calibrate_s=args.calibrate_s)
    if args.wake:
        return run_wake_mode(seconds=args.seconds, calibrate_s=args.calibrate_s)
    if args.stt:
        return run_stt_mode(whisper_model=args.whisper_model, calibrate_s=args.calibrate_s)
    if args.benchmark_stt:
        rounds = args.rounds if args.rounds > 1 else 4
        return run_benchmark_stt_mode(rounds=rounds, calibrate_s=args.calibrate_s)
    if args.tts:
        return run_tts_mode(text=args.text, private=args.private)
    if args.loop:
        return run_loop_mode(rounds=args.rounds, whisper_model=args.whisper_model, calibrate_s=args.calibrate_s)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
