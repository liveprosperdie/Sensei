"""config.py — Centralized non-secret defaults for Akira (voice-loop branch).

Every setting keeps its default value here and can still be overridden by
setting the matching environment variable. Secrets belong in .env only.
"""

from __future__ import annotations

import os


def get_str(name: str, default: str = "") -> str:
    val = os.environ.get(name)
    return val.strip() if val is not None else default


def get_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def get_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    if val is None or val.strip() == "":
        return default
    try:
        return float(val)
    except ValueError:
        return default


# ── Voice / Audio ─────────────────────────────────────────────────────────────
AKIRA_TTS_CLOUD: str = get_str("AKIRA_TTS_CLOUD", "0")
AKIRA_KOKORO_VOICE: str = get_str("AKIRA_KOKORO_VOICE", "af_heart")
AKIRA_WAKE_THRESHOLD: float = get_float("AKIRA_WAKE_THRESHOLD", 0.08)
AKIRA_DISABLE_VAD_INTERRUPT: bool = get_bool("AKIRA_DISABLE_VAD_INTERRUPT", True)
MIC_ENERGY_THRESHOLD: float = get_float("MIC_ENERGY_THRESHOLD", 120.0)

# ── Load Mode (LIGHT / HEAVY) & Safety Policy ─────────────────────────────────
AKIRA_LOAD_MODE: str = get_str("AKIRA_LOAD_MODE", "auto")
AKIRA_LOAD_CPU_LIGHT_MIN: float = get_float("AKIRA_LOAD_CPU_LIGHT_MIN", 75.0)
AKIRA_LOAD_CPU_HEAVY_MAX: float = get_float("AKIRA_LOAD_CPU_HEAVY_MAX", 55.0)
AKIRA_LOAD_RAM_FREE_LIGHT_GB: float = get_float("AKIRA_LOAD_RAM_FREE_LIGHT_GB", 3.0)
AKIRA_LOAD_RAM_FREE_HEAVY_GB: float = get_float("AKIRA_LOAD_RAM_FREE_HEAVY_GB", 4.0)
AKIRA_LOAD_HOLD_SECONDS: float = get_float("AKIRA_LOAD_HOLD_SECONDS", 15.0)

# Strict safety defaults (active in BOTH LIGHT and HEAVY modes):
# Guard finishes BEFORE any action executes by default (AKIRA_GUARD_PARALLEL=False).
AKIRA_GUARD_PARALLEL: bool = get_bool("AKIRA_GUARD_PARALLEL", False)
AKIRA_RELIABILITY_GATE: bool = get_bool("AKIRA_RELIABILITY_GATE", True)

# ── LLM Routing & Mode ────────────────────────────────────────────────────────
AKIRA_DISABLE_CLAUDE: bool = get_bool("AKIRA_DISABLE_CLAUDE", True)
AKIRA_DEV_DIRECT_KEYS: bool = get_bool("AKIRA_DEV_DIRECT_KEYS", True)
GROQ_MODEL: str = get_str("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_ROUTER_MODEL: str = get_str("GROQ_ROUTER_MODEL", "openai/gpt-oss-120b")
GROQ_ROUTER_FALLBACK_MODEL: str = get_str("GROQ_ROUTER_FALLBACK_MODEL", "qwen/qwen3.8-27b")

# ── Integrations (non-secret) ─────────────────────────────────────────────────
SPOTIFY_REDIRECT_URI: str = get_str("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8888/callback")
GITHUB_USERNAME: str = get_str("GITHUB_USERNAME", "")
GITHUB_APP_CLIENT_ID: str = get_str("GITHUB_APP_CLIENT_ID", "")
GITHUB_APP_SLUG: str = get_str("GITHUB_APP_SLUG", "")

# ── Feature Flags / Memory ────────────────────────────────────────────────────
AKIRA_ENABLE_OBSIDIAN: bool = get_bool("AKIRA_ENABLE_OBSIDIAN", False)
AKIRA_PROCEDURAL_MEMORY_MODE: str = get_str("AKIRA_PROCEDURAL_MEMORY_MODE", "shadow")
TRANSCRIPT_ONLY: bool = get_bool("TRANSCRIPT_ONLY", False)
