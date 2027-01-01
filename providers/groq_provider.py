"""Groq provider (tested default). Keeps Groq's compact prompt."""

from __future__ import annotations

import os
from typing import Any

from providers.base import BaseProvider, ProviderConfig


class GroqProvider(BaseProvider):
    config = ProviderConfig(
        name="groq",
        model=os.environ.get("GROQ_ROUTER_MODEL", os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")),
        key_env="GROQ_API_KEY",
        experimental=False,
        max_tokens=1024,
        timeout=12.0,
        limits_note="Free tier has per-minute (RPM/TPM) and daily (RPD/TPD) limits.",
    )

    def is_configured(self) -> bool:
        return bool((os.environ.get("GROQ_API_KEY") or os.environ.get("GROQ_API_KEY_2") or "").strip())

    def build_system_prompt(self, utterance: str) -> str:
        import tiered_classifier as tc
        return tc._build_compact_groq_router_prompt(utterance)

    def route(self, utterance: str) -> dict[str, Any]:
        import tiered_classifier as tc
        clean = self.build_user_content(utterance)
        return tc._call_groq_router(clean, delta_context=None) or {"escalate": True, "reason": "groq_empty"}
