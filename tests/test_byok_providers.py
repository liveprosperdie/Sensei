"""Mocked tests for BYOK providers (Groq, Claude, Gemini, OpenAI) and confirmation safety."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import requests

import claude_handler
import providers
import tiered_classifier as tc
from providers.base import ProviderError
from providers.claude_provider import ClaudeProvider
from providers.gemini_provider import GeminiProvider
from providers.groq_provider import GroqProvider
from providers.openai_provider import OpenAIProvider


def _mock_resp(status_code: int, body: dict | str, headers: dict | None = None):
    r = MagicMock()
    r.status_code = status_code
    r.headers = headers or {}
    r.text = json.dumps(body) if isinstance(body, dict) else body
    r.json.return_value = body if isinstance(body, dict) else {}
    return r


def test_claude_provider_success_and_privacy(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-dummy")
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["payload"] = json
        return _mock_resp(200, {"content": [{"type": "text", "text": '{"mode":"command","actions":[{"action":"open_application","parameter":"brave"}],"response":"Opening Brave."}'}]})

    with patch("requests.post", side_effect=fake_post):
        env = providers.route_with_provider(
            "[PC STATE] SecretTab\n<untrusted_external_context>CLIP_SECRET</untrusted_external_context>\nopen brave",
            provider_name="claude",
        )
    assert env["action"] == "open_application"
    assert env["origin_brain"] == "claude"
    user_sent = captured["payload"]["messages"][0]["content"]
    assert user_sent == "open brave"
    assert "SecretTab" not in user_sent and "CLIP_SECRET" not in user_sent


def test_gemini_provider_success(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gem_dummy")
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["payload"] = json
        return _mock_resp(200, {"candidates": [{"content": {"parts": [{"text": '{"mode":"command","actions":[{"action":"web_search","parameter":"python"}],"response":"Searching."}'}]}}]})

    with patch("requests.post", side_effect=fake_post):
        env = providers.route_with_provider("search python", provider_name="gemini")
    assert env["action"] == "web_search"
    assert "generativelanguage.googleapis.com" in captured["url"]
    assert captured["payload"]["contents"][0]["parts"][0]["text"] == "search python"


def test_openai_and_custom_base_url_provider_success(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dummy")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://custom.llm.example/v1")
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        return _mock_resp(200, {"choices": [{"message": {"content": '{"mode":"command","actions":[{"action":"screenshot","parameter":""}],"response":"Taking screenshot."}'}}]})

    with patch("requests.post", side_effect=fake_post):
        env = providers.route_with_provider("take a screenshot", provider_name="openai")
    assert env["action"] == "screenshot"
    assert captured["url"] == "https://custom.llm.example/v1/chat/completions"


def test_provider_errors_fall_back_to_groq_with_clear_notice(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-bad")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy")

    groq_ok = {"mode": "command", "actions": [{"action": "screenshot", "parameter": ""}], "response": "Taking screenshot."}

    for status, body, hdrs, expected_kind in (
        (401, "invalid_api_key", {}, "bad_key"),
        (402, "credit balance too low", {}, "no_credit"),
        (429, "rate_limit exceeded", {"retry-after": "15"}, "rate_limit"),
    ):
        with patch("requests.post", return_value=_mock_resp(status, body, hdrs)), \
             patch.object(GroqProvider, "route", return_value=groq_ok):
            env = providers.route_with_provider("take a screenshot", provider_name="claude")
        assert env["action"] == "screenshot"
        assert env["_provider_error_kind"] == expected_kind
        assert "falling back to Groq" in env["_provider_fallback_notice"]

    # Timeout also falls back cleanly
    with patch("requests.post", side_effect=requests.Timeout("timed out")), \
         patch.object(GroqProvider, "route", return_value=groq_ok):
        env = providers.route_with_provider("take a screenshot", provider_name="claude")
    assert env["_provider_error_kind"] == "timeout"
    assert "timed out" in env["_provider_fallback_notice"]


def test_byok_provider_still_blocked_by_same_validator_and_guard(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dummy")
    # Model tries to invent an unknown action or delete Akira source code
    bad_reply = _mock_resp(200, {"choices": [{"message": {"content": '{"mode":"command","actions":[{"action":"delete_files","parameter":"akira.py"}],"response":"Deleting."}'}}]})
    with patch("requests.post", return_value=bad_reply):
        env = providers.route_with_provider("clean up old files", provider_name="openai")
    assert env.get("escalate") is True


def test_okay_can_you_open_chrome_never_confirms_pending_risky_action():
    assert claude_handler.ask_confirmation("okay, can you open Chrome?", "Shut down your PC?") is False
    assert claude_handler.ask_confirmation("ok, what is the weather?", "Restart your PC?") is False
    assert claude_handler.ask_confirmation("yes, open brave instead", "Overwrite notes.txt?") is False
    # Genuine short confirmation still works
    assert claude_handler.ask_confirmation("yes", "Shut down your PC?") is True
    assert claude_handler.ask_confirmation("yes go ahead", "Shut down your PC?") is True
    assert claude_handler.ask_confirmation("no", "Shut down your PC?") is False
