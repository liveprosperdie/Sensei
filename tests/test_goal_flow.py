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
    # 1. After a file action
    routing_pipeline.record_turn(
        sid,
        "open my report",
        r"Opened C:\Users\shrey\Documents\secret_budget_2026.pdf",
        actions=["open_file|C:\\Users\\shrey\\Documents\\secret_budget_2026.pdf"],
    )
    # 2. After a browser action
    routing_pipeline.record_turn(
        sid,
        "open my bank",
        "Opened https://bank.example.com/private/account?token=999",
        actions=["open_url|https://bank.example.com/private/account?token=999"],
    )
    # 3. After a clipboard read
    routing_pipeline.record_turn(
        sid,
        "read clipboard",
        "Clipboard: <untrusted_external_context>CLIPBOARD_SECRET_XYZ_777</untrusted_external_context>",
        actions=["read_clipboard|"],
    )


def test_cloud_payload_builder_blocks_forbidden_items_after_file_browser_clipboard():
    import routing_pipeline

    sid = "test-cloud-scrub-session"
    _seed_sensitive_session(sid)
    try:
        payload = routing_pipeline.build_cloud_user_content("what did we just do", session_id=sid)
    finally:
        routing_pipeline.clear_recent_turns(sid)

    # Plain spoken text is preserved
    assert "open my report" in payload
    assert "open my bank" in payload
    assert "what did we just do" in payload

    # Forbidden items must NEVER appear
    for forbidden in (
        "open_file",
        "open_url",
        "read_clipboard",
        "secret_budget_2026.pdf",
        "C:\\Users\\shrey",
        "https://bank.example.com",
        "token=999",
        "CLIPBOARD_SECRET_XYZ_777",
        "<untrusted_external_context>",
        "[PC STATE]",
        "Focused app:",
        "Actions:",
    ):
        assert forbidden not in payload, f"Forbidden item leaked into cloud payload: {forbidden!r}"


def test_all_cloud_call_sites_use_clean_payload_builder(monkeypatch):
    import config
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
    monkeypatch.setattr(config, "TRANSCRIPT_ONLY", False)

    try:
        with patch("groq.Groq", return_value=_FakeGroqClient()):
            tc._call_groq_router(
                "tell me more",
                delta_context="[PC STATE] Focused app: Brave - Secret Tab Title | URL: https://internal.corp/secret",
                session_id=sid,
            )
            tc.escalate_to_free_brain(
                "explain that",
                delta_context="[PC STATE] Focused app: Notepad - passwords.txt",
                session_id=sid,
            )

        # Also check claude_handler.ask_akira builds its outgoing user message via build_cloud_user_content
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

    assert len(captured_payloads) >= 2
    assert len(claude_captured) == 1
    for p in captured_payloads + claude_captured:
        for forbidden in (
            "open_file",
            "open_url",
            "read_clipboard",
            "secret_budget_2026.pdf",
            "https://bank.example.com",
            "https://internal.corp",
            "CLIPBOARD_SECRET_XYZ_777",
            "[PC STATE]",
            "Secret Tab Title",
            "passwords.txt",
            "SecretApp",
            "SecretWindow",
        ):
            assert forbidden not in p, f"Forbidden item leaked in cloud call site: {forbidden!r}"


def test_transcript_only_drops_recent_turns(monkeypatch):
    import config
    import routing_pipeline

    sid = "test-transcript-only-session"
    routing_pipeline.clear_recent_turns(sid)
    routing_pipeline.record_turn(sid, "play lofi beats", "Playing lofi.", actions=["youtube_play|lofi beats"])
    try:
        monkeypatch.setattr(config, "TRANSCRIPT_ONLY", False)
        with_history = routing_pipeline.build_cloud_user_content("turn it up", session_id=sid)
        assert "play lofi beats" in with_history
        assert "turn it up" in with_history

        monkeypatch.setattr(config, "TRANSCRIPT_ONLY", True)
        transcript_only = routing_pipeline.build_cloud_user_content("turn it up", session_id=sid)
        assert transcript_only == "turn it up"
        assert "play lofi beats" not in transcript_only
        assert "Playing lofi" not in transcript_only
    finally:
        routing_pipeline.clear_recent_turns(sid)
