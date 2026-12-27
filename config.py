"""config.py — Centralized non-secret defaults for Akira (voice-loop branch).

Every setting keeps the same default value as before and can still be overridden
by setting the matching environment variable. Secrets belong in .env only.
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
AKIRA_STT_CLOUD: str = get_str("AKIRA_STT_CLOUD", "1")
AKIRA_TTS_CLOUD: str = get_str("AKIRA_TTS_CLOUD", "0")
AKIRA_KOKORO_VOICE: str = get_str("AKIRA_KOKORO_VOICE", "af_heart")
AKIRA_WAKE_THRESHOLD: float = get_float("AKIRA_WAKE_THRESHOLD", 0.08)
AKIRA_DISABLE_VAD_INTERRUPT: bool = get_bool("AKIRA_DISABLE_VAD_INTERRUPT", True)
MIC_ENERGY_THRESHOLD: float = get_float("MIC_ENERGY_THRESHOLD", 120.0)

# ── LLM Routing & Mode ────────────────────────────────────────────────────────
AKIRA_DISABLE_CLAUDE: bool = get_bool("AKIRA_DISABLE_CLAUDE", True)
AKIRA_DEV_DIRECT_KEYS: bool = get_bool("AKIRA_DEV_DIRECT_KEYS", True)
AKIRA_TIER: str = get_str("AKIRA_TIER", "pro")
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
