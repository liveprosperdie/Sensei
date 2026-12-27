# Akira Voice Loop Verification Guide (`VOICE_TEST.md`)

Terminal diagnostic script [`voice_check.py`](file:///d:/Coding/Projects/Sensei/voice_check.py) exercises the local adaptive voice loop **without** executing any system actions or LLM routing calls.

## Environments Tested Automatically (Mocked / Offline)
- Core pytest suites + `tests/test_voice_loop.py` + `tests/test_egress_leaks.py`
- Hardware microphone, speaker echo behavior, fan/music room acoustics, and English/Hinglish CPU Whisper accuracy on your own voice remain **UNVERIFIED** until run with your physical hardware below.

---

## 1. Benchmark Multilingual `base` vs `small` on CPU (English & Hinglish)

Records 4 spoken commands in RAM (zero files saved) and transcribes the **exact same recordings** with both multilingual `base` (`138.5 MB`, cached) and `small` (`461.2 MB`, cached) on CPU:

```powershell
.\sensei_env\Scripts\python.exe voice_check.py --benchmark-stt --rounds 4
```

Then set your preferred model in `.env` (or environment) using `AKIRA_LOCAL_WHISPER_MODEL=base` or `small`.

---

## 2. Diagnostic Modes (Run in Order)

```powershell
# 1. Microphone + 4s VAD-filtered room calibration ("Getting used to your room")
.\sensei_env\Scripts\python.exe voice_check.py --mic --seconds 8

# 2. Wake word live scores & noise floor (test while music plays — wake word stays ON!)
.\sensei_env\Scripts\python.exe voice_check.py --wake --seconds 15

# 3. Single local STT test (English or Hinglish)
.\sensei_env\Scripts\python.exe voice_check.py --stt --whisper-model base

# 4. Local TTS check (Kokoro CPU -> pyttsx3 fallback; edge_tts stays OFF unless AKIRA_TTS_CLOUD=1)
.\sensei_env\Scripts\python.exe voice_check.py --tts --text "Hello! Testing local Akira voice."

# 5. Full local loop: wake word -> record -> print transcript -> speak back (no re-trigger)
.\sensei_env\Scripts\python.exe voice_check.py --loop --rounds 2 --whisper-model base
```

---

## 3. Hardware Test Matrix (Headphones & Laptop Speakers)

| Condition | Test Command | Expected Result | Status |
| :--- | :--- | :--- | :--- |
| Quiet room (Headphones) | `.\sensei_env\Scripts\python.exe voice_check.py --loop --rounds 2` | Shows `"Getting used to your room..."`, low `noise_floor`, triggers on `"Akira"`, accurate English/Hinglish transcript | **UNVERIFIED** |
| Quiet room (Laptop speakers) | `.\sensei_env\Scripts\python.exe voice_check.py --loop --rounds 2` | Spoken reply does NOT re-trigger `"Akira"` or pollute next recording | **UNVERIFIED** |
| Fan / ambient noise | `.\sensei_env\Scripts\python.exe voice_check.py --mic --seconds 10` | `noise_floor` rises gradually within `[50, 1200]`; VAD speech frames skipped during startup | **UNVERIFIED** |
| Music playing (Spotify/YouTube) | `.\sensei_env\Scripts\python.exe voice_check.py --wake --seconds 15` | `media_playing=True` pauses noise-floor learning, `"Akira"` wake score still triggers | **UNVERIFIED** |
| Mic hot-swap (unplug/plug headset) | `.\sensei_env\Scripts\python.exe voice_check.py --mic --seconds 15` | Prints `"Default microphone changed — recalibrating"` and reruns `"Getting used to your room..."` | **UNVERIFIED** |
| English vs Hinglish CPU benchmark | `.\sensei_env\Scripts\python.exe voice_check.py --benchmark-stt --rounds 4` | Prints side-by-side transcripts and CPU timings for `base` and `small` | **UNVERIFIED** |
