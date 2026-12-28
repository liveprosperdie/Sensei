"""Unit tests for load_mode.py (LIGHT / HEAVY hysteresis, self-CPU exclusion, overrides, safety)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import config
import load_mode


def test_hysteresis_and_15s_hold_delay_prevent_flipping(monkeypatch):
    monkeypatch.delenv("AKIRA_LOAD_MODE", raising=False)
    now = [100.0]
    cur_sample = [load_mode.LoadSample(total_cpu_pct=30.0, akira_cpu_pct=10.0, external_cpu_pct=20.0, free_ram_gb=6.0)]
    transitions: list[tuple[str, str]] = []

    ctrl = load_mode.LoadModeController(
        sampler_fn=lambda: cur_sample[0],
        clock_fn=lambda: now[0],
        cpu_light_min=75.0,
        cpu_heavy_max=55.0,
        ram_light_gb=3.0,
        ram_heavy_gb=4.0,
        hold_seconds=15.0,
    )
    ctrl.register_listener(lambda old_m, new_m: transitions.append((old_m, new_m)))

    # Initial boot with plenty of resources -> HEAVY
    assert ctrl.current_mode() == load_mode.HEAVY

    # Spike external CPU to 80% — must NOT flip before 15s hold
    cur_sample[0] = load_mode.LoadSample(85.0, 5.0, 80.0, 6.0)
    now[0] = 105.0
    assert ctrl.current_mode() == load_mode.HEAVY
    now[0] = 119.9  # 14.9s elapsed since 105.0
    assert ctrl.current_mode() == load_mode.HEAVY

    # Brief dip into deadband (65%) resets the hold timer
    cur_sample[0] = load_mode.LoadSample(70.0, 5.0, 65.0, 6.0)
    now[0] = 120.5
    assert ctrl.current_mode() == load_mode.HEAVY

    # Sustained external overload (>=75% CPU or <3GB RAM) for full 15s -> flips to LIGHT
    cur_sample[0] = load_mode.LoadSample(82.0, 2.0, 80.0, 2.5)
    now[0] = 130.0
    assert ctrl.current_mode() == load_mode.HEAVY
    now[0] = 145.0  # 15.0s sustained
    assert ctrl.current_mode() == load_mode.LIGHT
    assert transitions == [(load_mode.HEAVY, load_mode.LIGHT)]

    # Deadband values (60% CPU or 3.5 GB RAM) do NOT flip back to HEAVY
    cur_sample[0] = load_mode.LoadSample(62.0, 2.0, 60.0, 3.5)
    now[0] = 170.0
    assert ctrl.current_mode() == load_mode.LIGHT

    # Sustained recovery (<=55% CPU AND >=4.0 GB RAM) for 15s -> flips back to HEAVY
    cur_sample[0] = load_mode.LoadSample(45.0, 5.0, 40.0, 5.5)
    now[0] = 200.0
    assert ctrl.current_mode() == load_mode.LIGHT
    now[0] = 215.0
    assert ctrl.current_mode() == load_mode.HEAVY
    assert transitions == [
        (load_mode.HEAVY, load_mode.LIGHT),
        (load_mode.LIGHT, load_mode.HEAVY),
    ]


def test_akira_own_cpu_excluded_so_kokoro_or_indexing_cannot_push_into_light(monkeypatch):
    monkeypatch.delenv("AKIRA_LOAD_MODE", raising=False)
    sampler = load_mode._ExternalLoadSampler()
    sampler._primed = True

    fake_child = MagicMock()
    fake_child.pid = 9999
    fake_child.create_time.return_value = 1.0
    fake_child.cpu_percent.return_value = 40.0  # pre-cached child CPU

    fake_own = MagicMock()
    fake_own.cpu_percent.return_value = 200.0  # 200% across 8 cores = 25% of machine
    fake_own.children.return_value = [fake_child]
    sampler._own_proc = fake_own
    sampler._child_procs[(9999, 1.0)] = fake_child

    fake_vm = MagicMock(available=int(6.0 * (1024 ** 3)))
    # Total machine CPU is 85%, but Akira+child use (200+40)/8 = 30% -> external CPU is 55% (<75%)!
    with patch("psutil.cpu_count", return_value=8), \
         patch("psutil.cpu_percent", return_value=85.0), \
         patch("psutil.virtual_memory", return_value=fake_vm):
        sample = sampler.sample()

    assert sample.total_cpu_pct == 85.0
    assert sample.akira_cpu_pct == 30.0
    assert sample.external_cpu_pct == 55.0

    now = [0.0]
    ctrl = load_mode.LoadModeController(sampler_fn=lambda: sample, clock_fn=lambda: now[0], hold_seconds=15.0)
    assert ctrl.current_mode() == load_mode.HEAVY
    now[0] = 30.0
    assert ctrl.current_mode() == load_mode.HEAVY


def test_manual_override_env_and_api(monkeypatch):
    now = [0.0]
    sample = load_mode.LoadSample(20.0, 5.0, 15.0, 10.0)
    ctrl = load_mode.LoadModeController(sampler_fn=lambda: sample, clock_fn=lambda: now[0])

    monkeypatch.setenv("AKIRA_LOAD_MODE", "light")
    assert ctrl.current_mode() == load_mode.LIGHT

    monkeypatch.setenv("AKIRA_LOAD_MODE", "heavy")
    assert ctrl.current_mode() == load_mode.HEAVY

    monkeypatch.setenv("AKIRA_LOAD_MODE", "auto")
    assert ctrl.set_override("light") == load_mode.LIGHT
    assert ctrl.set_override("auto") == load_mode.HEAVY

    with pytest.raises(ValueError):
        ctrl.set_override("free")


def test_guard_parallel_defaults_false_and_reliability_true(monkeypatch):
    monkeypatch.delenv("AKIRA_GUARD_PARALLEL", raising=False)
    monkeypatch.delenv("AKIRA_RELIABILITY_GATE", raising=False)
    assert config.AKIRA_GUARD_PARALLEL is False
    assert load_mode.guard_parallel_enabled() is False
    assert load_mode.reliability_gate_enabled() is True


def test_light_uses_windows_voice_and_skips_warmup_while_heavy_warms_background(monkeypatch):
    import threading
    import numpy as np
    import claude_handler

    monkeypatch.delenv("AKIRA_TTS_CLOUD", raising=False)
    fake_engine = MagicMock()

    # 1. In LIGHT mode: wait_for_kokoro_warmup returns immediately without joining,
    #    and speak() uses Windows SAPI5 (pyttsx3) without calling Kokoro.
    monkeypatch.setenv("AKIRA_LOAD_MODE", "light")
    load_mode.current_mode()
    slow_event = threading.Event()
    t = threading.Thread(target=lambda: slow_event.wait(5.0), daemon=True)
    t.start()
    try:
        with patch.object(claude_handler, "_kokoro_warmup_thread", t):
            assert claude_handler.wait_for_kokoro_warmup(timeout=5.0) is False

        with patch.object(claude_handler, "_get_kokoro_pipeline", side_effect=AssertionError("Kokoro must not run in LIGHT")), \
             patch("claude_handler.pyttsx3") as mock_pyttsx3, \
             patch("soundfile.read", return_value=(np.zeros(400, dtype=np.float32), 22050)), \
             patch.object(claude_handler, "_play_tts_buffer") as mock_play:
            mock_pyttsx3.init.return_value = fake_engine
            claude_handler.speak("Light mode Windows voice")
            assert claude_handler._last_tts_metrics["engine"] == "pyttsx3"
            mock_play.assert_called_once()

        # 2. Transition LIGHT -> HEAVY while Kokoro is still warming in background:
        #    warmup_kokoro_async triggers on transition, and speak() uses Windows pyttsx3 until ready.
        with patch.object(claude_handler, "_kokoro_ready", False), \
             patch.object(claude_handler, "_kokoro_failed", False), \
             patch.object(claude_handler, "warmup_kokoro_async", return_value=t) as mock_warm, \
             patch.object(claude_handler, "_kokoro_warmup_thread", t), \
             patch("claude_handler.pyttsx3") as mock_pyttsx3, \
             patch("soundfile.read", return_value=(np.zeros(400, dtype=np.float32), 22050)), \
             patch.object(claude_handler, "_play_tts_buffer") as mock_play:
            mock_pyttsx3.init.return_value = fake_engine
            monkeypatch.setenv("AKIRA_LOAD_MODE", "heavy")
            assert load_mode.current_mode() == load_mode.HEAVY
            mock_warm.assert_called_once()
            claude_handler.speak("Still warming")
            assert claude_handler._last_tts_metrics["engine"] == "pyttsx3"
    finally:
        slow_event.set()


def test_never_loads_8b_server_in_either_mode(monkeypatch):
    import hardware_gate

    for m in ("light", "heavy"):
        monkeypatch.setenv("AKIRA_LOAD_MODE", m)
        ok, msg = hardware_gate.attempt_start_server(ngl=16)
        assert ok is False
        assert "disabled" in msg.lower()
        with patch.object(hardware_gate, "is_server_healthy", return_value=False):
            status = hardware_gate.local_serving_status()
            assert status["can_serve_local"] is False


def test_serial_guard_runs_before_execute_in_both_modes(monkeypatch):
    import action_router
    import guard

    monkeypatch.delenv("AKIRA_GUARD_PARALLEL", raising=False)
    for m in ("light", "heavy"):
        monkeypatch.setenv("AKIRA_LOAD_MODE", m)
        events = []

        def fake_review(action, parameter=None, **kw):
            events.append("guard")
            return guard.Verdict(
                decision=guard.ALLOW,
                reasons=("ok",),
                source="test",
            )

        def fake_execute():
            events.append("execute")
            return "done"

        with patch.object(action_router.guard, "review", side_effect=fake_review), \
             patch.object(action_router, "tier", return_value=action_router.Tier.A):
            outcome = action_router.run_guarded(
                {"action": "screenshot", "parameter": None}, fake_execute
            )
        assert outcome.verdict.allowed is True
        assert outcome.raced is False, f"guard must run serially before execute in {m}"
        assert events == ["guard", "execute"], f"unexpected order in {m}: {events}"

