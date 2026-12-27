"""load_mode.py — Dynamic LIGHT / HEAVY load controller replacing Free/Pro tiers.

Key invariants:
1. No feature is locked by subscription plan.
2. Every safety, confirmation, guard, egress, and reliability check stays ON in
   BOTH LIGHT and HEAVY modes at the strictest setting (serial guard before
   action execution by default; reliability probation tracking always active).
3. LIGHT vs HEAVY is chosen automatically from EXTERNAL CPU % (excluding Akira's
   own process tree so Kokoro synthesis or file indexing cannot cause self-induced
   mode oscillation) and free RAM (GB), using deadband hysteresis (75%/55% CPU,
   3.0/4.0 GB free RAM) and a 15-second hold delay.
4. Manual override via AKIRA_LOAD_MODE ("light" | "heavy" | "auto") or
   set_override().
5. LIGHT: Windows SAPI5 voice (pyttsx3), background file indexing paused.
   HEAVY: Kokoro CPU voice (Windows voice while warming), background indexing active.
   The 8B local llama-server is NEVER loaded in either mode.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Callable

import psutil

import config

LIGHT = "light"
HEAVY = "heavy"
AUTO = "auto"
_VALID_MODES = (LIGHT, HEAVY)


@dataclass(frozen=True)
class LoadSample:
    total_cpu_pct: float
    akira_cpu_pct: float
    external_cpu_pct: float
    free_ram_gb: float


class _ExternalLoadSampler:
    """Samples system CPU % minus Akira's own process-tree CPU %, plus free RAM."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._primed = False
        self._own_proc: psutil.Process | None = None
        self._child_procs: dict[tuple[int, float], psutil.Process] = {}

    def _collect_akira_raw_cpu(self) -> float:
        total_raw = 0.0
        try:
            if self._own_proc is None:
                self._own_proc = psutil.Process(os.getpid())
            total_raw += float(self._own_proc.cpu_percent(interval=None))
            live_keys: set[tuple[int, float]] = set()
            for child in self._own_proc.children(recursive=True):
                try:
                    key = (child.pid, child.create_time())
                    live_keys.add(key)
                    cached = self._child_procs.get(key)
                    if cached is None:
                        child.cpu_percent(interval=None)
                        self._child_procs[key] = child
                    else:
                        total_raw += float(cached.cpu_percent(interval=None))
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            for dead_key in list(self._child_procs.keys()):
                if dead_key not in live_keys:
                    self._child_procs.pop(dead_key, None)
        except Exception:
            return 0.0
        return max(0.0, total_raw)

    def sample(self) -> LoadSample:
        with self._lock:
            ncores = max(1, psutil.cpu_count(logical=True) or 1)
            if not self._primed:
                try:
                    psutil.cpu_percent(interval=None)
                    self._collect_akira_raw_cpu()
                    time.sleep(0.05)
                except Exception:
                    pass
                self._primed = True

            try:
                total_cpu = float(psutil.cpu_percent(interval=None))
            except Exception:
                total_cpu = 0.0
            akira_raw = self._collect_akira_raw_cpu()
            akira_norm = min(100.0, akira_raw / ncores)
            external_cpu = max(0.0, min(100.0, total_cpu - akira_norm))

            try:
                free_ram_gb = float(psutil.virtual_memory().available) / (1024 ** 3)
            except Exception:
                free_ram_gb = 8.0

            return LoadSample(
                total_cpu_pct=round(total_cpu, 1),
                akira_cpu_pct=round(akira_norm, 1),
                external_cpu_pct=round(external_cpu, 1),
                free_ram_gb=round(free_ram_gb, 2),
            )


_default_sampler = _ExternalLoadSampler()


def sample_external_load() -> LoadSample:
    """Measure current system load excluding Akira's own CPU consumption."""
    return _default_sampler.sample()


class LoadModeController:
    """Hysteresis + hold-delay controller for LIGHT / HEAVY load mode."""

    def __init__(
        self,
        *,
        sampler_fn: Callable[[], LoadSample] | None = None,
        clock_fn: Callable[[], float] | None = None,
        cpu_light_min: float | None = None,
        cpu_heavy_max: float | None = None,
        ram_light_gb: float | None = None,
        ram_heavy_gb: float | None = None,
        hold_seconds: float | None = None,
    ) -> None:
        self._sampler_fn = sampler_fn or sample_external_load
        self._clock_fn = clock_fn or time.monotonic
        self._cpu_light_min = cpu_light_min
        self._cpu_heavy_max = cpu_heavy_max
        self._ram_light_gb = ram_light_gb
        self._ram_heavy_gb = ram_heavy_gb
        self._hold_seconds = hold_seconds

        self._lock = threading.RLock()
        self._manual_override: str | None = None
        self._auto_mode: str | None = None
        self._candidate_mode: str | None = None
        self._candidate_since: float | None = None
        self._last_effective_mode: str | None = None
        self._last_sample: LoadSample | None = None
        self._listeners: list[Callable[[str, str], None]] = []

    def _thresholds(self) -> tuple[float, float, float, float, float]:
        cpu_l = self._cpu_light_min if self._cpu_light_min is not None else config.get_float("AKIRA_LOAD_CPU_LIGHT_MIN", 75.0)
        cpu_h = self._cpu_heavy_max if self._cpu_heavy_max is not None else config.get_float("AKIRA_LOAD_CPU_HEAVY_MAX", 55.0)
        ram_l = self._ram_light_gb if self._ram_light_gb is not None else config.get_float("AKIRA_LOAD_RAM_FREE_LIGHT_GB", 3.0)
        ram_h = self._ram_heavy_gb if self._ram_heavy_gb is not None else config.get_float("AKIRA_LOAD_RAM_FREE_HEAVY_GB", 4.0)
        hold_s = self._hold_seconds if self._hold_seconds is not None else config.get_float("AKIRA_LOAD_HOLD_SECONDS", 15.0)
        return cpu_l, cpu_h, ram_l, ram_h, max(0.0, hold_s)

    def _resolve_override(self) -> str | None:
        if self._manual_override in _VALID_MODES:
            return self._manual_override
        env_val = config.get_str("AKIRA_LOAD_MODE", AUTO).lower()
        if env_val in _VALID_MODES:
            return env_val
        return None

    def set_override(self, mode: str | None) -> str:
        """Set programmatic override ('light', 'heavy', or None/'auto' to clear)."""
        norm = (mode or "").strip().lower()
        listeners_to_call: list[tuple[Callable[[str, str], None], str, str]] = []
        with self._lock:
            old_eff = self._last_effective_mode
            if norm in ("", AUTO):
                self._manual_override = None
            elif norm in _VALID_MODES:
                self._manual_override = norm
            else:
                raise ValueError(f"Invalid load mode override {mode!r}; expected 'light', 'heavy', or 'auto'")
            new_eff = self._evaluate_locked(sample_if_overridden=False)
            if old_eff is not None and old_eff != new_eff:
                listeners_to_call = [(fn, old_eff, new_eff) for fn in self._listeners]
        for fn, old_m, new_m in listeners_to_call:
            try:
                fn(old_m, new_m)
            except Exception as e:
                print(f"[load_mode] listener error ({old_m} -> {new_m}): {e}")
        return new_eff

    def register_listener(self, fn: Callable[[str, str], None]) -> None:
        """Register callback fn(old_mode, new_mode) invoked on mode transitions."""
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def _evaluate_locked(self, *, sample_if_overridden: bool = False) -> str:
        override = self._resolve_override()
        if override is not None and not sample_if_overridden:
            self._candidate_mode = None
            self._candidate_since = None
            self._last_effective_mode = override
            return override

        sample = self._sampler_fn()
        self._last_sample = sample
        cpu_l, cpu_h, ram_l, ram_h, hold_s = self._thresholds()
        now = self._clock_fn()

        if override is not None:
            self._candidate_mode = None
            self._candidate_since = None
            self._last_effective_mode = override
            return override

        needs_light = (sample.external_cpu_pct >= cpu_l) or (sample.free_ram_gb < ram_l)
        can_go_heavy = (sample.external_cpu_pct <= cpu_h) and (sample.free_ram_gb >= ram_h)

        if self._auto_mode is None:
            self._auto_mode = LIGHT if needs_light else HEAVY
            self._candidate_mode = None
            self._candidate_since = None
            self._last_effective_mode = self._auto_mode
            return self._auto_mode

        desired: str | None = None
        if self._auto_mode == HEAVY and needs_light:
            desired = LIGHT
        elif self._auto_mode == LIGHT and can_go_heavy:
            desired = HEAVY

        if desired is None:
            self._candidate_mode = None
            self._candidate_since = None
        else:
            if self._candidate_mode != desired:
                self._candidate_mode = desired
                self._candidate_since = now
            assert self._candidate_since is not None
            if (now - self._candidate_since) >= hold_s:
                self._auto_mode = desired
                self._candidate_mode = None
                self._candidate_since = None

        self._last_effective_mode = self._auto_mode
        return self._auto_mode

    def current_mode(self) -> str:
        """Evaluate and return current effective mode ('light' or 'heavy')."""
        listeners_to_call: list[tuple[Callable[[str, str], None], str, str]] = []
        with self._lock:
            old_eff = self._last_effective_mode
            new_eff = self._evaluate_locked()
            if old_eff is not None and old_eff != new_eff:
                listeners_to_call = [(fn, old_eff, new_eff) for fn in self._listeners]
        for fn, old_m, new_m in listeners_to_call:
            try:
                fn(old_m, new_m)
            except Exception as e:
                print(f"[load_mode] listener error ({old_m} -> {new_m}): {e}")
        return new_eff

    def last_sample(self) -> LoadSample | None:
        with self._lock:
            return self._last_sample

    def summary(self) -> dict:
        with self._lock:
            mode = self._evaluate_locked(sample_if_overridden=True)
            sample = self._last_sample
            override = self._resolve_override()
            cpu_l, cpu_h, ram_l, ram_h, hold_s = self._thresholds()
        return {
            "mode": mode,
            "override": override or AUTO,
            "voice_engine": "windows_sapi5" if mode == LIGHT else "kokoro_cpu",
            "indexing": "paused" if mode == LIGHT else "active",
            "local_8b": "disabled",
            "external_cpu_pct": sample.external_cpu_pct if sample else None,
            "akira_cpu_pct": sample.akira_cpu_pct if sample else None,
            "free_ram_gb": sample.free_ram_gb if sample else None,
            "thresholds": {
                "cpu_light_min_pct": cpu_l,
                "cpu_heavy_max_pct": cpu_h,
                "ram_free_light_gb": ram_l,
                "ram_free_heavy_gb": ram_h,
                "hold_seconds": hold_s,
            },
            "safety": {
                "guard_parallel": guard_parallel_enabled(),
                "serial_gated": True,
                "reliability_gate": reliability_gate_enabled(),
            },
        }


_controller = LoadModeController()


def get_controller() -> LoadModeController:
    return _controller


def current_mode() -> str:
    return _controller.current_mode()


def is_light() -> bool:
    return current_mode() == LIGHT


def is_heavy() -> bool:
    return current_mode() == HEAVY


def set_override(mode: str | None) -> str:
    return _controller.set_override(mode)


def register_listener(fn: Callable[[str, str], None]) -> None:
    _controller.register_listener(fn)


def guard_parallel_enabled() -> bool:
    """Default False: Guard finishes BEFORE any action executes in both modes."""
    return config.get_bool("AKIRA_GUARD_PARALLEL", False)


def reliability_gate_enabled() -> bool:
    """Default True: Reliability probation protocol stays active in both modes."""
    return config.get_bool("AKIRA_RELIABILITY_GATE", True)


def summary() -> dict:
    return _controller.summary()
