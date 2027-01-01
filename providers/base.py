"""Common BYOK provider interface and error taxonomy.

Every provider:
- Sends ONLY the scrubbed spoken utterance (and minimal non-private context if allowed).
  NEVER sends files, screen text, clipboard, or memory without explicit permission.
- Routes every outbound HTTP call through egress.check(..., label=egress.ROUTING).
- Returns a raw envelope dict that MUST pass through tiered_classifier._validate_groq_envelope(),
  guard_rules, and user confirmations. A model can never approve or execute an action itself.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    model: str
    key_env: str
    experimental: bool
    max_tokens: int
    timeout: float
    limits_note: str


class ProviderError(RuntimeError):
    """Structured error for BYOK providers so Akira can report clearly and fall back to Groq."""

    def __init__(self, kind: str, provider: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind  # bad_key | no_credit | rate_limit | timeout | unavailable
        self.provider = provider
        self.retry_after = retry_after

    def user_notice(self) -> str:
        p = self.provider.capitalize()
        if self.kind == "bad_key":
            return f"{p} rejected your API key — falling back to Groq."
        if self.kind == "no_credit":
            return f"{p} has no credit or billing quota left — falling back to Groq."
        if self.kind == "rate_limit":
            wait = f" (retry in {max(1, int(round(self.retry_after)))}s)" if self.retry_after else ""
            return f"{p} hit a rate limit{wait} — falling back to Groq."
        if self.kind == "timeout":
            return f"{p} timed out — falling back to Groq."
        return f"{p} is unavailable — falling back to Groq."


_UNTRUSTED_RE = re.compile(r"<untrusted_external_context>.*?</untrusted_external_context>", re.IGNORECASE | re.DOTALL)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>|]+")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|]+")


def scrub_utterance_for_cloud(utterance: str) -> str:
    """Keep only the spoken request; strip untrusted blocks, file paths, and injected PC state."""
    if not utterance:
        return ""
    s = _UNTRUSTED_RE.sub("", utterance)
    s = _UNC_PATH_RE.sub("[path]", s)
    s = _WIN_PATH_RE.sub("[path]", s)
    kept = []
    for ln in s.splitlines():
        st = ln.strip()
        if not st:
            continue
        if st.startswith(("[PC STATE]", "[CONTEXT DELTA]", "[RECENT TURNS]", "[ACTION RESULT]", "Actions:")):
            continue
        kept.append(st)
    return " ".join(kept).strip()


def classify_http_error(provider: str, status_code: int, body_text: str, headers: dict | None = None) -> ProviderError:
    low = (body_text or "").lower()
    hdrs = headers or {}
    if status_code in (401, 403) or "invalid_api_key" in low or "authentication" in low or "api key not valid" in low:
        return ProviderError("bad_key", provider, f"{provider} HTTP {status_code}: invalid API key")
    if status_code == 402 or "insufficient_quota" in low or "credit balance" in low or "billing" in low:
        return ProviderError("no_credit", provider, f"{provider} HTTP {status_code}: insufficient credit/quota")
    if status_code == 429 or "rate_limit" in low or "resource_exhausted" in low:
        ra = None
        raw_ra = hdrs.get("retry-after") or hdrs.get("Retry-After")
        if raw_ra is not None:
            try:
                ra = max(0.0, float(raw_ra))
            except Exception:
                ra = None
        return ProviderError("rate_limit", provider, f"{provider} HTTP 429: rate limit", retry_after=ra)
    return ProviderError("unavailable", provider, f"{provider} HTTP {status_code}: {(body_text or '')[:160]}")


class BaseProvider(ABC):
    config: ProviderConfig

    @abstractmethod
    def is_configured(self) -> bool:
        ...

    @abstractmethod
    def build_system_prompt(self, utterance: str) -> str:
        ...

    def build_user_content(self, utterance: str) -> str:
        return scrub_utterance_for_cloud(utterance)

    @abstractmethod
    def route(self, utterance: str) -> dict[str, Any]:
        """Return a raw envelope dict (validated downstream by tiered_classifier._validate_groq_envelope)."""
        ...
