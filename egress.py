"""Egress choke point and policy enforcement for outbound model/gateway calls.

Every outbound model call in the root repository passes through `check(...)`
before leaving the process:
  - LOCAL (127.0.0.1 / ::1 / localhost, except GATEWAY_URL): allowed + logged.
  - CLOUD + ROUTING: allowed + logged.
  - CLOUD + PRIVATE_CONTENT (or unlabeled): requires explicit per-request
    main-thread consent with exact character truncation; fails closed to
    ``EgressDenied`` (never persisted, never consented in background threads
    or unconfigured test environments).
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import threading
from typing import Any, Callable
from urllib.parse import urlparse

import servant_clients


ROUTING = "ROUTING"
PRIVATE_CONTENT = "PRIVATE_CONTENT"
UNLABELED = "UNLABELED"

DENIED_SPOKEN_MESSAGE = "I kept that on this device."
DEFAULT_MAX_CHARS = 4000

_ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LOG_PATH = os.path.join(_ROOT_DIR, "memory", "egress_log.jsonl")

_LOCK = threading.Lock()
_CONSENT_HANDLER: Callable[[str, dict[str, Any]], Any] | None = None
_SCOPED_HANDLER = threading.local()


class EgressDenied(RuntimeError):
    """Raised when outbound cloud egress of private/unlabeled data is denied."""

    def __init__(self, message: str = DENIED_SPOKEN_MESSAGE, *,
                 prompt: str = "", provider: str = ""):
        super().__init__(message)
        self.spoken_message = message
        self.prompt = prompt
        self.provider = provider


@dataclass
class EgressDecision:
    allowed: bool
    locality: str
    label: str
    destination: str
    byte_count: int
    feature: str
    consent: str
    provider: str = ""
    max_chars: int = 0
    truncated_text: str = ""
    consent_prompt: str = ""


def get_mode() -> str:
    mode = os.environ.get("AKIRA_EGRESS_MODE", "enforce").strip().lower()
    return "log" if mode == "log" else "enforce"


def get_log_path() -> str:
    override = os.environ.get("AKIRA_EGRESS_LOG_PATH", "").strip()
    return override or DEFAULT_LOG_PATH


def _gateway_url() -> str:
    try:
        import gateway_client
        return (getattr(gateway_client, "GATEWAY_URL", "") or "").strip()
    except Exception:
        return (os.environ.get("AKIRA_GATEWAY_URL", "") or "").strip()


def _same_origin(url_a: str, url_b: str) -> bool:
    if not url_a or not url_b:
        return False
    try:
        pa = urlparse(url_a)
        pb = urlparse(url_b)
    except ValueError:
        return False
    if not pa.hostname or not pb.hostname:
        return False
    return (
        pa.scheme.lower() == pb.scheme.lower()
        and pa.hostname.lower() == pb.hostname.lower()
        and pa.port == pb.port
    )


def classify_destination(url: str, *, is_gateway: bool = False) -> str:
    """Return 'LOCAL' or 'CLOUD'. GATEWAY_URL is always CLOUD."""
    if is_gateway:
        return "CLOUD"
    gw = _gateway_url()
    if gw and _same_origin(url, gw):
        return "CLOUD"
    if servant_clients.is_local_url(url):
        return "LOCAL"
    return "CLOUD"


def infer_provider_name(url: str, explicit_provider: str | None = None) -> str:
    if explicit_provider and explicit_provider.strip():
        norm = explicit_provider.strip().lower()
        if norm == "groq":
            return "Groq"
        if norm == "anthropic":
            return "Anthropic"
        if norm == "openrouter":
            return "OpenRouter"
        if norm == "cerebras":
            return "Cerebras"
        if "gemini" in norm or "google" in norm:
            return "Google Gemini"
        return explicit_provider.strip()
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        host = ""
    if "groq" in host:
        return "Groq"
    if "anthropic" in host:
        return "Anthropic"
    if "openrouter" in host:
        return "OpenRouter"
    if "googleapis" in host or "gemini" in host:
        return "Google Gemini"
    if "cerebras" in host:
        return "Cerebras"
    return host or "cloud provider"


def _destination_host(url: str) -> str:
    try:
        parsed = urlparse(url or "")
        return parsed.netloc or parsed.hostname or "unknown"
    except ValueError:
        return "unknown"


def _serialize_byte_count(payload: Any) -> int:
    if payload is None:
        return 0
    if isinstance(payload, bytes):
        return len(payload)
    if isinstance(payload, str):
        return len(payload.encode("utf-8", errors="replace"))
    try:
        raw = json.dumps(payload, default=str, ensure_ascii=False)
    except Exception:
        raw = str(payload)
    return len(raw.encode("utf-8", errors="replace"))


def _log_egress(*, label: str, url: str, byte_count: int, feature: str, consent: str) -> None:
    entry = {
        "time": datetime.now(timezone.utc).isoformat(),
        "label": label,
        "destination": _destination_host(url),
        "byte_count": int(byte_count),
        "feature": feature or "unspecified",
        "consent": consent,
    }
    log_path = get_log_path()
    try:
        parent = os.path.dirname(log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with _LOCK:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def set_consent_handler(handler: Callable[[str, dict[str, Any]], Any] | None) -> None:
    """Register a per-request interactive consent handler (no persistence)."""
    global _CONSENT_HANDLER
    with _LOCK:
        _CONSENT_HANDLER = handler


@contextlib.contextmanager
def consent_context(handler: Callable[[str, dict[str, Any]], Any] | None):
    """Temporarily bind an explicit consent handler on the current thread."""
    prev = getattr(_SCOPED_HANDLER, "fn", None)
    _SCOPED_HANDLER.fn = handler
    try:
        yield
    finally:
        _SCOPED_HANDLER.fn = prev


def _active_consent_handler() -> Callable[[str, dict[str, Any]], Any] | None:
    # Background threads never prompt interactively and always deny private cloud egress.
    if threading.current_thread() is not threading.main_thread():
        return None
    scoped = getattr(_SCOPED_HANDLER, "fn", None)
    if scoped is not None:
        return scoped
    with _LOCK:
        return _CONSENT_HANDLER


def _interpret_consent_answer(answer: Any) -> bool:
    if isinstance(answer, bool):
        return answer
    if isinstance(answer, str):
        norm = answer.strip().lower()
        return norm in {"yes", "y", "true", "allow", "ok"}
    return False


def _request_consent(prompt: str, meta: dict[str, Any]) -> bool:
    handler = _active_consent_handler()
    if handler is None:
        return False
    try:
        answer = handler(prompt, meta)
    except Exception:
        return False
    return _interpret_consent_answer(answer)


def extract_user_text(messages: list[dict] | None, fallback_text: str = "") -> str:
    if not messages:
        return fallback_text or ""
    parts: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
    if parts:
        return "\n".join(parts)
    return fallback_text or ""


def truncate_messages(messages: list[dict], max_chars: int) -> list[dict]:
    """Return a copy of messages where total user text length <= max_chars."""
    if max_chars <= 0:
        max_chars = 0
    remaining = max_chars
    out: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        if msg.get("role") != "user":
            out.append(dict(msg))
            continue
        content = msg.get("content")
        if isinstance(content, str):
            sliced = content[:remaining]
            remaining = max(0, remaining - len(sliced))
            copied = dict(msg)
            copied["content"] = sliced
            out.append(copied)
        elif isinstance(content, list):
            new_blocks = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    txt = str(block.get("text") or "")
                    sliced = txt[:remaining]
                    remaining = max(0, remaining - len(sliced))
                    b_copy = dict(block)
                    b_copy["text"] = sliced
                    new_blocks.append(b_copy)
                else:
                    new_blocks.append(block)
            copied = dict(msg)
            copied["content"] = new_blocks
            out.append(copied)
        else:
            out.append(dict(msg))
    return out


def check(
    *,
    url: str,
    label: str | None = None,
    payload: Any = "",
    feature: str = "",
    item_name: str = "this content",
    provider: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    is_gateway: bool = False,
    text_to_truncate: str | None = None,
    byte_count: int | None = None,
) -> EgressDecision:
    """Enforce egress policy before an outbound call leaves the process.

    Consent outcomes logged to memory/egress_log.jsonl:
      - 'local_allowed': Local loopback endpoint (127.0.0.1 / ::1 / localhost).
      - 'routing_allowed': CLOUD call labeled ROUTING.
      - 'disclosed_default': CLOUD STT audio transcription to Groq (feature='stt' ONLY).
      - 'granted': User granted explicit per-request consent.
      - 'denied': Denied by user response, missing consent handler, or background thread.
      - 'log_only_denied': Would be denied under enforce mode, allowed under AKIRA_EGRESS_MODE=log.
    """
    if label == ROUTING:
        eff_label = ROUTING
    elif label == PRIVATE_CONTENT:
        eff_label = PRIVATE_CONTENT
    else:
        eff_label = UNLABELED

    locality = classify_destination(url or "", is_gateway=is_gateway)
    dest_host = _destination_host(url or "")
    raw_bytes = int(byte_count) if byte_count is not None else _serialize_byte_count(payload)

    if locality == "LOCAL":
        _log_egress(
            label=eff_label,
            url=url,
            byte_count=raw_bytes,
            feature=feature,
            consent="local_allowed",
        )
        return EgressDecision(
            allowed=True,
            locality="LOCAL",
            label=eff_label,
            destination=dest_host,
            byte_count=raw_bytes,
            feature=feature,
            consent="local_allowed",
            truncated_text=text_to_truncate or "",
            max_chars=len(text_to_truncate) if text_to_truncate else 0,
        )

    if eff_label == ROUTING:
        _log_egress(
            label=ROUTING,
            url=url,
            byte_count=raw_bytes,
            feature=feature,
            consent="routing_allowed",
        )
        return EgressDecision(
            allowed=True,
            locality="CLOUD",
            label=ROUTING,
            destination=dest_host,
            byte_count=raw_bytes,
            feature=feature,
            consent="routing_allowed",
            truncated_text=text_to_truncate or "",
            max_chars=len(text_to_truncate) if text_to_truncate else 0,
        )

    # Disclosed default: user voice audio is disclosed in documentation and
    # first-run notice as routed to Groq Whisper Large v3 by default.
    # Applicable ONLY to feature="stt" (never a bypass for any other feature).
    if eff_label == PRIVATE_CONTENT and feature == "stt":
        _log_egress(
            label=PRIVATE_CONTENT,
            url=url,
            byte_count=raw_bytes,
            feature="stt",
            consent="disclosed_default",
        )
        return EgressDecision(
            allowed=True,
            locality="CLOUD",
            label=PRIVATE_CONTENT,
            destination=dest_host,
            byte_count=raw_bytes,
            feature="stt",
            consent="disclosed_default",
            provider=infer_provider_name(url, provider),
            max_chars=raw_bytes,
            truncated_text="",
        )

    # CLOUD + PRIVATE_CONTENT or UNLABELED: requires explicit consent + truncation.
    limit = max(0, int(max_chars if max_chars is not None else DEFAULT_MAX_CHARS))
    if text_to_truncate is not None:
        truncated_text = text_to_truncate[:limit]
        n = len(truncated_text)
        measured_bytes = len(truncated_text.encode("utf-8", errors="replace"))
    else:
        raw_str = payload if isinstance(payload, str) else json.dumps(payload, default=str, ensure_ascii=False)
        truncated_text = raw_str[:limit]
        n = len(truncated_text)
        measured_bytes = raw_bytes

    provider_name = infer_provider_name(url, provider)
    clean_item = (item_name or "this content").strip()
    prompt = f"Send the first {n} characters of {clean_item} to {provider_name}? Yes or no"

    granted = _request_consent(
        prompt,
        {
            "label": eff_label,
            "destination": dest_host,
            "provider": provider_name,
            "feature": feature,
            "item_name": clean_item,
            "max_chars": n,
        },
    )
    if granted:
        _log_egress(
            label=eff_label,
            url=url,
            byte_count=measured_bytes,
            feature=feature,
            consent="granted",
        )
        return EgressDecision(
            allowed=True,
            locality="CLOUD",
            label=eff_label,
            destination=dest_host,
            byte_count=measured_bytes,
            feature=feature,
            consent="granted",
            provider=provider_name,
            max_chars=n,
            truncated_text=truncated_text,
            consent_prompt=prompt,
        )

    if get_mode() == "log":
        _log_egress(
            label=eff_label,
            url=url,
            byte_count=measured_bytes,
            feature=feature,
            consent="log_only_denied",
        )
        return EgressDecision(
            allowed=True,
            locality="CLOUD",
            label=eff_label,
            destination=dest_host,
            byte_count=measured_bytes,
            feature=feature,
            consent="log_only_denied",
            provider=provider_name,
            max_chars=n,
            truncated_text=truncated_text,
            consent_prompt=prompt,
        )

    _log_egress(
        label=eff_label,
        url=url,
        byte_count=0,
        feature=feature,
        consent="denied",
    )
    raise EgressDenied(DENIED_SPOKEN_MESSAGE, prompt=prompt, provider=provider_name)


def groq_chat_create(
    client,
    *,
    egress_label: str | None = None,
    feature: str = "",
    item_name: str = "this request",
    max_chars: int = DEFAULT_MAX_CHARS,
    base_url: str | None = None,
    **kwargs,
):
    """Egress-checked wrapper around ``client.chat.completions.create(...)``."""
    raw_base = base_url or str(getattr(client, "base_url", "") or "").strip()
    url = raw_base or "https://api.groq.com/openai/v1/chat/completions"
    messages = list(kwargs.get("messages") or [])
    user_text = extract_user_text(messages)
    decision = check(
        url=url,
        label=egress_label,
        payload=kwargs,
        feature=feature,
        item_name=item_name,
        provider="Groq" if "groq" in url.lower() else None,
        max_chars=max_chars,
        text_to_truncate=user_text,
    )
    if decision.locality == "CLOUD" and decision.label != ROUTING and messages:
        kwargs["messages"] = truncate_messages(messages, decision.max_chars)
    return client.chat.completions.create(**kwargs)


def anthropic_messages_create(
    client,
    *,
    egress_label: str | None = None,
    feature: str = "",
    item_name: str = "this request",
    max_chars: int = DEFAULT_MAX_CHARS,
    timeout: float | None = None,
    **kwargs,
):
    """Egress-checked wrapper around ``client.messages.create(...)``."""
    raw_base = str(getattr(client, "base_url", "") or "").strip()
    url = raw_base or "https://api.anthropic.com/v1/messages"
    messages = list(kwargs.get("messages") or [])
    user_text = extract_user_text(messages)
    decision = check(
        url=url,
        label=egress_label,
        payload=kwargs,
        feature=feature,
        item_name=item_name,
        provider="Anthropic",
        max_chars=max_chars,
        text_to_truncate=user_text,
    )
    if decision.locality == "CLOUD" and decision.label != ROUTING and messages:
        kwargs["messages"] = truncate_messages(messages, decision.max_chars)
    target = client.with_options(timeout=timeout) if timeout is not None else client
    return target.messages.create(**kwargs)

