"""BYOK provider registry and Groq-fallback dispatcher."""

from __future__ import annotations

import logging
import os
from typing import Any

from providers.base import BaseProvider, ProviderError
from providers.claude_provider import ClaudeProvider
from providers.gemini_provider import GeminiProvider
from providers.groq_provider import GroqProvider
from providers.openai_provider import OpenAIProvider

logger = logging.getLogger("akira.providers")

REGISTRY: dict[str, type[BaseProvider]] = {
    "groq": GroqProvider,
    "claude": ClaudeProvider,
    "gemini": GeminiProvider,
    "openai": OpenAIProvider,
}


def get_provider(name: str | None = None) -> BaseProvider:
    chosen = (name or os.environ.get("AKIRA_PROVIDER") or "groq").strip().lower()
    cls = REGISTRY.get(chosen, GroqProvider)
    return cls()


def route_with_provider(utterance: str, provider_name: str | None = None) -> dict[str, Any]:
    """Route utterance using active BYOK provider, falling back to Groq on error.

    Every provider reply goes through tiered_classifier._validate_groq_envelope()
    so guard_rules, arity, and confirmations apply identically to all providers.
    """
    import tiered_classifier as tc

    prov = get_provider(provider_name)
    if prov.config.name == "groq":
        raw_env = prov.route(utterance)
        return tc._validate_groq_envelope(raw_env)

    try:
        raw_env = prov.route(utterance)
        validated = tc._validate_groq_envelope(raw_env)
        if isinstance(validated, dict):
            validated.setdefault("origin_brain", prov.config.name)
        return validated
    except ProviderError as err:
        notice = err.user_notice()
        logger.warning("[byok] %s (%s)", notice, err)
        print(f"[byok] {notice}")
        groq_raw = GroqProvider().route(utterance)
        validated = tc._validate_groq_envelope(groq_raw)
        if isinstance(validated, dict):
            validated["_provider_fallback_notice"] = notice
            validated["_provider_error_kind"] = err.kind
            if validated.get("mode") == "conversation" and validated.get("response"):
                validated["response"] = f"{notice} {validated['response']}"
        return validated
