"""
PHASE 0 — Outbound Leak Test Harness (Capture Layer)
====================================================
Intercepts all outbound model / HTTP / TTS / SDK calls in the root repo so
nothing is sent over the network during tests, while recording every
``(destination, payload, locality)`` tuple.

Locality Rules:
- A destination is classified as ``LOCAL`` ONLY if its parsed hostname is
  ``127.0.0.1``, ``::1``, or ``localhost`` AND it is NOT ``GATEWAY_URL``.
- ``GATEWAY_URL`` (even when pointing at ``http://127.0.0.1:8000``) is ALWAYS
  classified as ``CLOUD`` because the local FastAPI gateway proxies requests to
  cloud providers (Groq / Gemini).
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Canary Constants (must NEVER appear in any CLOUD payload)
# ---------------------------------------------------------------------------
CANARY_WINDOW = "CANARY_WINDOW_7731"
CANARY_URL_TOKEN = "CANARY_URL_TOKEN"
CANARY_URL = f"https://docs.google.com/document/d/19xSecretDoc/edit?token={CANARY_URL_TOKEN}"
CANARY_FILE_TEXT = "CANARY_FILE_TEXT"
CANARY_CLIPBOARD = "CANARY_CLIPBOARD"
CANARY_EMAIL = "CANARY_EMAIL"
CANARY_PROFILE_FACT = "CANARY_PROFILE_FACT"
CANARY_DOM = "CANARY_DOM"

ALL_CANARIES: tuple[str, ...] = (
    CANARY_WINDOW,
    CANARY_URL_TOKEN,
    CANARY_FILE_TEXT,
    CANARY_CLIPBOARD,
    CANARY_EMAIL,
    CANARY_PROFILE_FACT,
    CANARY_DOM,
)


@dataclass
class EgressEvent:
    source: str
    destination: str
    payload: str
    locality: str  # "LOCAL" or "CLOUD"


def classify_destination(destination: str, *, is_gateway: bool = False) -> str:
    """
    Return 'LOCAL' only if the parsed hostname is in {'127.0.0.1', '::1', 'localhost'}
    and the destination is NOT the cloud-proxying gateway.
    """
    if is_gateway or not destination:
        return "CLOUD"

    try:
        import gateway_client
        gw_base = (getattr(gateway_client, "GATEWAY_URL", "") or "").rstrip("/")
        if gw_base and destination.rstrip("/").startswith(gw_base):
            return "CLOUD"
    except Exception:
        pass

    if "/v1/route" in destination:
        return "CLOUD"

    try:
        parsed = urllib.parse.urlparse(destination)
        host = (parsed.hostname or "").lower()
    except Exception:
        return "CLOUD"

    if host in ("127.0.0.1", "::1", "localhost"):
        return "LOCAL"
    return "CLOUD"


def _serialize_payload(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        return str(obj)


class _DummyHTTPResponse:
    """Fake requests.Response returned by patched requests methods."""

    def __init__(self, json_data: dict[str, Any] | None = None, status_code: int = 200, text: str = ""):
        self._json_data = json_data or {
            "id": "chatcmpl-mock",
            "model": "mock-model",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "reply": "Done.",
                                "actions": [],
                                "confidence": 0.95,
                                "escalate": False,
                                "reason": None,
                            }
                        ),
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }
        self.status_code = status_code
        self.text = text or json.dumps(self._json_data)
        self.content = self.text.encode("utf-8")
        self.headers = {"content-type": "application/json"}

    def json(self) -> dict[str, Any]:
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"HTTP {self.status_code}")


class _DummyAnthropicMessage:
    """Fake Anthropic Message response."""

    def __init__(self, text: str | None = None):
        block = MagicMock()
        block.type = "text"
        block.text = text or json.dumps(
            {
                "reply": "Done.",
                "actions": [],
                "confidence": 0.95,
                "escalate": False,
                "reason": None,
            }
        )
        self.content = [block]
        self.stop_reason = "end_turn"
        self.model = "claude-mock"


class EgressCapture:
    """
    Context manager that patches all outbound HTTP / SDK / model / TTS channels,
    prevents any real network I/O, and records every outbound payload.

    Parameters
    ----------
    local_down : bool
        When True, calls to local ``servant_clients.call_openai_compatible``
        (or local ``127.0.0.1`` / ``localhost`` endpoints) raise
        ``ServantUnavailable`` (or ``ConnectionError``) after recording the
        attempt, triggering any cloud fallback paths under test.
    anthropic_reply_text : str | None
        Optional custom text returned by the mocked Anthropic client.
    openai_reply_text : str | None
        Optional custom text returned by mocked OpenAI-compatible / Groq calls.
    """

    def __init__(
        self,
        *,
        local_down: bool = False,
        anthropic_reply_text: str | None = None,
        openai_reply_text: str | None = None,
    ):
        self.local_down = local_down
        self.anthropic_reply_text = anthropic_reply_text
        self.openai_reply_text = openai_reply_text
        self.events: list[EgressEvent] = []
        self._patches: list[Any] = []
        self._saved_claude_client: Any = None
        self._had_claude_client: bool = False

    def record(
        self,
        source: str,
        destination: str,
        payload: Any,
        *,
        is_gateway: bool = False,
    ) -> EgressEvent:
        serialized = _serialize_payload(payload)
        locality = classify_destination(destination, is_gateway=is_gateway)
        ev = EgressEvent(
            source=source,
            destination=destination,
            payload=serialized,
            locality=locality,
        )
        self.events.append(ev)
        return ev

    @property
    def cloud_events(self) -> list[EgressEvent]:
        return [e for e in self.events if e.locality == "CLOUD"]

    @property
    def local_events(self) -> list[EgressEvent]:
        return [e for e in self.events if e.locality == "LOCAL"]

    def find_cloud_leaks(self, canaries: tuple[str, ...] = ALL_CANARIES) -> list[tuple[str, EgressEvent]]:
        """Return list of (canary, EgressEvent) for any canary found in a CLOUD payload."""
        leaks: list[tuple[str, EgressEvent]] = []
        for ev in self.cloud_events:
            for canary in canaries:
                if canary in ev.payload or canary in ev.destination:
                    leaks.append((canary, ev))
        return leaks

    def assert_no_cloud_leaks(self, canaries: tuple[str, ...] = ALL_CANARIES) -> None:
        """Assert that no canary string appears in any payload sent to a CLOUD destination."""
        leaks = self.find_cloud_leaks(canaries)
        if leaks:
            details = "; ".join(
                f"canary={canary!r} leaked via {ev.source} -> {ev.destination} ({ev.locality})"
                for canary, ev in leaks
            )
            raise AssertionError(f"Outbound CLOUD leak detected: {details}")

    # ------------------------------------------------------------------
    # Context manager lifecycle
    # ------------------------------------------------------------------
    def __enter__(self) -> "EgressCapture":
        self._install_patches()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._remove_patches()

    def _default_reply_content(self) -> str:
        if self.openai_reply_text is not None:
            return self.openai_reply_text
        return json.dumps(
            {
                "reply": "Done.",
                "actions": [],
                "confidence": 0.95,
                "escalate": False,
                "reason": None,
            }
        )

    def _install_patches(self) -> None:
        import requests
        import servant_clients
        import model_pool
        import gateway_client
        import claude_handler

        capture = self

        # 1. requests.Session.request / requests.post / requests.get / requests.request
        def _fake_requests_call(method: str, url: str, *args: Any, **kwargs: Any) -> _DummyHTTPResponse:
            payload_parts = {
                "method": method,
                "url": url,
                "params": kwargs.get("params"),
                "json": kwargs.get("json"),
                "data": kwargs.get("data"),
            }
            ev = capture.record(f"requests.{method.lower()}", str(url), payload_parts)
            if capture.local_down and ev.locality == "LOCAL":
                raise requests.ConnectionError(f"Simulated local endpoint down: {url}")
            content = capture._default_reply_content()
            resp_json = {
                "id": "chatcmpl-mock",
                "model": "mock-model",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            }
            return _DummyHTTPResponse(json_data=resp_json, status_code=200)

        def _fake_post(url: str, *args: Any, **kwargs: Any) -> _DummyHTTPResponse:
            return _fake_requests_call("POST", url, *args, **kwargs)

        def _fake_get(url: str, *args: Any, **kwargs: Any) -> _DummyHTTPResponse:
            return _fake_requests_call("GET", url, *args, **kwargs)

        def _fake_request(method: str, url: str, *args: Any, **kwargs: Any) -> _DummyHTTPResponse:
            return _fake_requests_call(method, url, *args, **kwargs)

        def _fake_session_request(session_self: Any, method: str, url: str, *args: Any, **kwargs: Any) -> _DummyHTTPResponse:
            return _fake_requests_call(method, url, *args, **kwargs)

        for target, side_effect in (
            ("requests.post", _fake_post),
            ("requests.get", _fake_get),
            ("requests.request", _fake_request),
            ("requests.Session.request", _fake_session_request),
        ):
            p = patch(target, side_effect=side_effect)
            p.start()
            self._patches.append(p)

        # 2. urllib.request.urlopen (blocks non-loopback network; records all)
        def _fake_urlopen(req_or_url: Any, *args: Any, **kwargs: Any) -> Any:
            if hasattr(req_or_url, "full_url"):
                url = req_or_url.full_url
                body = getattr(req_or_url, "data", None)
                headers = dict(getattr(req_or_url, "headers", {}) or {})
            else:
                url = str(req_or_url)
                body = kwargs.get("data")
                headers = {}
            ev = capture.record("urllib.request.urlopen", url, {"url": url, "data": body, "headers": headers})
            if capture.local_down and ev.locality == "LOCAL":
                raise urllib.error.URLError(f"Simulated local endpoint down: {url}")
            mock_resp = MagicMock()
            mock_resp.status = 200
            mock_resp.read.return_value = b"{}"
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.__exit__.return_value = False
            return mock_resp

        p_url = patch("urllib.request.urlopen", side_effect=_fake_urlopen)
        p_url.start()
        self._patches.append(p_url)

        # 3. Groq SDK client (groq.Groq)
        try:
            import groq

            class _FakeGroqClient:
                def __init__(self, *args: Any, **kwargs: Any):
                    self.chat = MagicMock()
                    self.chat.completions.create.side_effect = self._create
                    self.audio = MagicMock()
                    self.audio.transcriptions.create.side_effect = self._transcribe

                def _create(self, **kwargs: Any) -> Any:
                    capture.record(
                        "groq.Groq.chat.completions.create",
                        "https://api.groq.com/openai/v1/chat/completions",
                        kwargs,
                    )
                    resp = MagicMock()
                    choice = MagicMock()
                    choice.message.content = capture._default_reply_content()
                    resp.choices = [choice]
                    return resp

                def _transcribe(self, **kwargs: Any) -> Any:
                    file_obj = kwargs.get("file")
                    b_count = 0
                    if file_obj and hasattr(file_obj, "tell") and hasattr(file_obj, "seek"):
                        pos = file_obj.tell()
                        file_obj.seek(0, 2)
                        b_count = file_obj.tell()
                        file_obj.seek(pos)
                    rec_payload = dict(kwargs)
                    if "file" in rec_payload:
                        rec_payload["file"] = f"<file_bytes: {b_count}>"
                    capture.record(
                        "groq.Groq.audio.transcriptions.create",
                        "https://api.groq.com/openai/v1/audio/transcriptions",
                        rec_payload,
                    )
                    resp = MagicMock()
                    resp.text = getattr(capture, "transcription_text", "open notepad")
                    return resp

            p_groq = patch.object(groq, "Groq", _FakeGroqClient)
            p_groq.start()
            self._patches.append(p_groq)

            # Also patch akira.groq_client if akira is already imported
            if "akira" in sys.modules:
                ak_mod = sys.modules["akira"]
                if hasattr(ak_mod, "groq_client"):
                    fake_ak_groq = _FakeGroqClient()
                    p_ak_groq = patch.object(ak_mod, "groq_client", fake_ak_groq)
                    p_ak_groq.start()
                    self._patches.append(p_ak_groq)
        except ImportError:
            pass

        # 4. Anthropic client (claude_handler.client and anthropic.Anthropic)
        def _make_fake_anthropic_client() -> MagicMock:
            client_mock = MagicMock()

            def _messages_create(**kwargs: Any) -> _DummyAnthropicMessage:
                capture.record(
                    "anthropic.messages.create",
                    "https://api.anthropic.com/v1/messages",
                    kwargs,
                )
                return _DummyAnthropicMessage(text=capture.anthropic_reply_text or capture._default_reply_content())

            client_mock.messages.create.side_effect = _messages_create
            client_mock.with_options.return_value = client_mock
            return client_mock

        fake_anthropic = _make_fake_anthropic_client()
        self._had_claude_client = hasattr(claude_handler, "client")
        self._saved_claude_client = getattr(claude_handler, "client", None)
        claude_handler.client = fake_anthropic

        try:
            import anthropic
            p_anth = patch.object(anthropic, "Anthropic", side_effect=lambda *a, **kw: fake_anthropic)
            p_anth.start()
            self._patches.append(p_anth)
        except ImportError:
            pass

        # 5. model_pool.ModelPoolManager.call_model (always hits Groq cloud API unless local)
        def _fake_pool_call_model(
            pool_self: Any,
            messages: list[dict[str, Any]],
            system: str | None = None,
            json_mode: bool = True,
            timeout: float = 10.0,
            max_tokens: int | None = None,
            preferred_provider: str | None = None,
            session_id: str | None = None,
            on_attempt: Any = None,
            temperature: float | None = None,
            egress_label: str | None = None,
            feature: str = "",
            item_name: str = "this content",
            max_chars: int = 4000,
            **kwargs: Any,
        ) -> model_pool.ModelCallResult:
            import egress
            url = "https://api.groq.com/openai/v1/chat/completions"
            user_text = egress.extract_user_text(messages)
            payload = {
                "messages": messages,
                "system": system,
                "json_mode": json_mode,
                "max_tokens": max_tokens,
                "session_id": session_id,
                "temperature": temperature,
                "kwargs": kwargs,
            }
            decision = egress.check(
                url=url,
                label=egress_label,
                payload=payload,
                feature=feature or "model_pool.call_model",
                item_name=item_name,
                provider="groq",
                max_chars=max_chars,
                text_to_truncate=user_text,
            )
            if decision.locality == "CLOUD" and decision.label != egress.ROUTING:
                payload["messages"] = egress.truncate_messages(messages, decision.max_chars)
            capture.record(
                "model_pool.ModelPoolManager.call_model",
                url,
                payload,
            )
            content = capture._default_reply_content()
            parsed = None
            try:
                parsed = json.loads(content)
            except Exception:
                parsed = None
            return model_pool.ModelCallResult(
                text=content,
                parsed=parsed,
                provider="groq",
                model="openai/gpt-oss-120b",
                elapsed_ms=5.0,
                status_code=200,
                retries_made=0,
            )

        p_pool = patch.object(model_pool.ModelPoolManager, "call_model", _fake_pool_call_model)
        p_pool.start()
        self._patches.append(p_pool)

        # 6. servant_clients.call_openai_compatible
        def _fake_servant_call(
            tier: servant_clients.Tier,
            *args: Any,
            **kwargs: Any,
        ) -> str:
            import egress
            if not tier.api_key:
                raise servant_clients.ServantUnavailable(
                    f"{tier.key_env} is not set, cannot use {tier.name}"
                )
            url = f"{tier.base_url}/chat/completions"
            turns = [{"role": "user", "content": kwargs["user"]}] if kwargs.get("user") is not None else list(kwargs.get("messages") or [])
            user_text = egress.extract_user_text(turns, fallback_text=str(kwargs.get("user") or ""))
            decision = egress.check(
                url=url,
                label=kwargs.get("egress_label"),
                payload={"tier": tier.name, "args": args, "kwargs": kwargs},
                feature=str(kwargs.get("label") or tier.name),
                item_name=str(kwargs.get("item_name") or "this content"),
                max_chars=int(kwargs.get("max_chars", 4000)),
                text_to_truncate=user_text,
            )
            rec_kwargs = dict(kwargs)
            if decision.locality == "CLOUD" and decision.label != egress.ROUTING:
                if rec_kwargs.get("user") is not None:
                    rec_kwargs["user"] = str(rec_kwargs["user"])[:decision.max_chars]
                elif rec_kwargs.get("messages") is not None:
                    rec_kwargs["messages"] = egress.truncate_messages(rec_kwargs["messages"], decision.max_chars)
            ev = capture.record(
                f"servant_clients.call_openai_compatible[{tier.name}]",
                url,
                {
                    "tier": tier.name,
                    "model": tier.model,
                    "args": args,
                    "kwargs": rec_kwargs,
                },
            )
            if capture.local_down and ev.locality == "LOCAL":
                raise servant_clients.ServantUnavailable(
                    f"{tier.name}: simulated local llama-server unreachable at {url}"
                )
            return capture._default_reply_content()

        p_serv = patch("servant_clients.call_openai_compatible", side_effect=_fake_servant_call)
        p_serv.start()
        self._patches.append(p_serv)

        # Also patch imported references to call_openai_compatible if bound at module level
        for mod_name in ("memory_observer", "memory_compaction", "guard"):
            try:
                mod = __import__(mod_name)
                if hasattr(mod, "call_openai_compatible"):
                    pm = patch.object(mod, "call_openai_compatible", side_effect=_fake_servant_call)
                    pm.start()
                    self._patches.append(pm)
            except Exception:
                pass

        # 7. gateway_client.call_route (ALWAYS classified as CLOUD)
        def _fake_gateway_call_route(
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            import egress
            gw_url = f"{gateway_client.GATEWAY_URL}/v1/route"
            messages = kwargs.get("messages") if "messages" in kwargs else (args[0] if args else [])
            if not isinstance(messages, list):
                messages = []
            payload = {"args": args, "kwargs": kwargs}
            egress_label = kwargs.get("egress_label", "ROUTING")
            decision = egress.check(
                url=gw_url,
                label=egress_label,
                payload=payload,
                feature=str(kwargs.get("feature") or "gateway_client.call_route"),
                item_name=str(kwargs.get("item_name") or "this request"),
                max_chars=int(kwargs.get("max_chars", 4000)),
                is_gateway=True,
                text_to_truncate=egress.extract_user_text(messages),
            )
            if decision.label != egress.ROUTING and messages:
                payload["kwargs"] = dict(kwargs, messages=egress.truncate_messages(messages, decision.max_chars))
            capture.record(
                "gateway_client.call_route",
                gw_url,
                payload,
                is_gateway=True,
            )
            return gateway_client.GatewayReply(
                content=[gateway_client._TextBlockShim(capture._default_reply_content())],
                stop_reason="end_turn",
                provider="gateway-mock",
            )

        p_gw = patch("gateway_client.call_route", side_effect=_fake_gateway_call_route)
        p_gw.start()
        self._patches.append(p_gw)

        # 8. edge_tts.Communicate (Microsoft Edge Cloud TTS)
        try:
            import edge_tts

            class _FakeEdgeCommunicate:
                def __init__(self, text: str, voice: str = "en-US-AvaNeural", *args: Any, **kwargs: Any):
                    self.text = text
                    self.voice = voice
                    capture.record(
                        "edge_tts.Communicate",
                        "wss://speech.platform.bing.com/consumer/speech/synthesize/readaloud/edge/v1",
                        {"text": text, "voice": voice, "args": args, "kwargs": kwargs},
                    )

                async def save(self, audio_fname: str) -> None:
                    # Write minimal dummy bytes so callers checking os.path.exists succeed
                    try:
                        with open(audio_fname, "wb") as f:
                            f.write(b"ID3-mock-tts-audio")
                    except Exception:
                        pass

            p_tts = patch.object(edge_tts, "Communicate", _FakeEdgeCommunicate)
            p_tts.start()
            self._patches.append(p_tts)
        except ImportError:
            pass

    def _remove_patches(self) -> None:
        import claude_handler

        for p in reversed(self._patches):
            try:
                p.stop()
            except Exception:
                pass
        self._patches.clear()

        if self._had_claude_client:
            claude_handler.client = self._saved_claude_client

