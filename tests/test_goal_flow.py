"""Unit tests for goal-flow branch: log redaction, local 8B -c 2048 context trimming."""

from __future__ import annotations

import os
from unittest.mock import patch

import memory_control
import tiered_classifier as tc


def test_memory_logs_omit_action_parameters_in_both_locations(tmp_path, monkeypatch):
    mem_dir = tmp_path / "memory"
    logs_dir = mem_dir / "logs"
    sec_dir = tmp_path / "secure_memory"
    sec_logs = sec_dir / "logs"
    monkeypatch.setattr(memory_control, "MEMORY_DIR", str(mem_dir))
    monkeypatch.setattr(memory_control, "LOGS_DIR", str(logs_dir))
    monkeypatch.setattr(memory_control, "SECURE_VAULT_MEMORY_DIR", str(sec_dir))
    monkeypatch.setattr(memory_control, "SECURE_LOGS_DIR", str(sec_logs))

    secret_param = "super_secret_file_path_12345.docx"
    memory_control.log_turn(
        user_text="open my file",
        assistant_response="Opened it.",
        actions=[
            {"action": "open_file", "parameter": secret_param},
            f"write_clipboard|{secret_param}",
        ],
    )

    for folder in (logs_dir, sec_logs):
        files = list(folder.glob("*.md"))
        assert len(files) == 1
        text = files[0].read_text(encoding="utf-8")
        assert "`open_file`" in text
        assert "`write_clipboard`" in text
        assert secret_param not in text


def test_fit_local_8b_context_trims_oldest_turns_and_keeps_current_utterance():
    sys_prompt = tc._build_local_8b_router_prompt()
    long_turns = ["[RECENT TURNS]"]
    for i in range(40):
        long_turns.append(f"User: old command number {i} " + ("x" * 180))
        long_turns.append(f"Akira: reply number {i} " + ("y" * 180))
    delta = "\n".join(long_turns) + "\n\n[PC STATE] Active: Desktop"
    current = "play lofi on youtube right now"

    fitted = tc._fit_local_8b_context(sys_prompt, current, delta, ctx_limit=2048, max_out=220)
    assert current in fitted
    assert "old command number 0 " not in fitted
    total_chars = len(sys_prompt) + len(fitted)
    assert total_chars <= int((2048 - 220 - 64) * 3.5) + len(current) + 32


def _seed_sensitive_session(sid: str) -> None:
    import routing_pipeline

    routing_pipeline.clear_recent_turns(sid)
    # 1. After a file action (with file path & file contents)
    routing_pipeline.record_turn(
        sid,
        "open my report",
        r"Opened C:\Users\shrey\Documents\secret_budget_2026.pdf — CONFIDENTIAL_FILE_BODY_42",
        actions=["open_file|C:\\Users\\shrey\\Documents\\secret_budget_2026.pdf"],
    )
    # 2. After a browser action (with URL, tab title & page text)
    routing_pipeline.record_turn(
        sid,
        "open my bank",
        "Opened https://bank.example.com/private/account?token=999 | PRIVATE_PAGE_TEXT_99",
        actions=["open_url|https://bank.example.com/private/account?token=999"],
    )
    # 3. After a clipboard read
    routing_pipeline.record_turn(
        sid,
        "read clipboard",
        "Clipboard: <untrusted_external_context>CLIPBOARD_SECRET_XYZ_777</untrusted_external_context>",
        actions=["read_clipboard|"],
    )


_FORBIDDEN_CLOUD_TOKENS = (
    # Recent turns
    "[RECENT TURNS]",
    "open my report",
    "open my bank",
    "read clipboard",
    # Action names & params
    "open_file",
    "open_url",
    "read_clipboard",
    "Actions:",
    # PC state & window/tab titles
    "[PC STATE]",
    "Focused app:",
    "Secret Tab Title",
    "SecretApp",
    "SecretWindow",
    # URLs & file paths / names
    "secret_budget_2026.pdf",
    "passwords.txt",
    "C:\\Users\\shrey",
    "https://bank.example.com",
    "https://internal.corp",
    "token=999",
    # File contents, page text, clipboard
    "CONFIDENTIAL_FILE_BODY_42",
    "PRIVATE_PAGE_TEXT_99",
    "CLIPBOARD_SECRET_XYZ_777",
    "<untrusted_external_context>",
)


def test_cloud_payload_builder_is_permanently_utterance_only():
    import config
    import routing_pipeline

    assert not hasattr(config, "TRANSCRIPT_ONLY")

    sid = "test-cloud-scrub-session"
    _seed_sensitive_session(sid)
    try:
        payload = routing_pipeline.build_cloud_user_content("set a timer for five minutes", session_id=sid)
    finally:
        routing_pipeline.clear_recent_turns(sid)

    assert payload == "set a timer for five minutes"
    for forbidden in _FORBIDDEN_CLOUD_TOKENS:
        assert forbidden not in payload, f"Forbidden item leaked into cloud payload: {forbidden!r}"


def test_all_cloud_call_sites_send_only_current_utterance(monkeypatch):
    import claude_handler
    import routing_pipeline

    sid = "test-cloud-sites-session"
    _seed_sensitive_session(sid)
    captured_payloads: list[str] = []

    class _FakeChoice:
        class _Msg:
            content = '{"mode": "conversation", "response": "Done.", "actions": []}'

        message = _Msg()

    class _FakeGroqClient:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    for m in kwargs.get("messages") or []:
                        if m.get("role") == "user":
                            captured_payloads.append(str(m.get("content") or ""))
                    return type("_R", (), {"choices": [_FakeChoice()]})()

    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_dummy_key")

    try:
        with patch("groq.Groq", return_value=_FakeGroqClient()):
            tc._call_groq_router(
                "explain docker containers",
                delta_context=(
                    "[RECENT TURNS]\nUser: open my report\n"
                    "[PC STATE] Focused app: Brave - Secret Tab Title | URL: https://internal.corp/secret\n"
                    "CONFIDENTIAL_FILE_BODY_42 PRIVATE_PAGE_TEXT_99 CLIPBOARD_SECRET_XYZ_777"
                ),
                session_id=sid,
            )
            tc.escalate_to_free_brain(
                "explain kubernetes pods",
                delta_context="[PC STATE] Focused app: Notepad - passwords.txt",
                session_id=sid,
            )

        claude_captured: list[str] = []

        def _fake_routing_call(messages, *args, **kwargs):
            for m in messages or []:
                if m.get("role") == "user":
                    claude_captured.append(str(m.get("content") or ""))
            return type("_R", (), {"content": [type("_B", (), {"text": '{"response": "Ok.", "actions": []}'})()]})()

        monkeypatch.setenv("AKIRA_DISABLE_CLAUDE", "false")
        with patch.object(claude_handler, "_routing_call", side_effect=_fake_routing_call):
            claude_handler.ask_akira("explain quantum entanglement simply", session_id=sid)
    finally:
        routing_pipeline.clear_recent_turns(sid)

    assert captured_payloads == ["explain docker containers", "explain kubernetes pods"]
    assert claude_captured == ["explain quantum entanglement simply"]
    for p in captured_payloads + claude_captured:
        for forbidden in _FORBIDDEN_CLOUD_TOKENS:
            assert forbidden not in p, f"Forbidden item leaked in cloud call site: {forbidden!r}"


def test_history_dependent_followups_ask_to_say_in_full_without_cloud_call():
    import routing_pipeline

    sid = "test-followup-session"
    routing_pipeline.clear_recent_turns(sid)
    routing_pipeline.record_turn(sid, "play lofi beats", "Playing lofi.", actions=["youtube_control|play lofi beats"])
    try:
        with patch("tiered_classifier._call_groq_router", side_effect=AssertionError("cloud must not be called")), \
             patch("tiered_classifier.escalate_to_free_brain", side_effect=AssertionError("cloud must not be called")):
            for phrase in ("more detailed", "not this one", "tell me more", "the other one", "aur detail mein", "ye nahi"):
                env = routing_pipeline.route_utterance(phrase, session_id=sid)
                assert env["mode"] == "conversation"
                assert env.get("_followup_needs_full_request") is True
                assert "in full" in env["response"].lower()
    finally:
        routing_pipeline.clear_recent_turns(sid)
