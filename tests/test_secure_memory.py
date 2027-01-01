"""Fake-data tests for secure_memory (short-term RAM, AES-GCM encrypted long-term, redaction, commands, migration)."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import guard_rules
import secure_memory as sm
import tiered_classifier as tc


def _new_store(tmp_path: Path) -> sm.SecureMemoryStore:
    return sm.SecureMemoryStore(store_path=tmp_path / "secure_memory.enc", key_bytes=os.urandom(32))


def test_short_term_memory_in_ram_and_cleared_on_exit():
    st = sm.ShortTermMemory(max_turns=4)
    st.add("open brave", "Opening Brave.")
    st.add("my otp is 998877", "Ignored.")
    snap = st.snapshot()
    assert len(snap) == 2
    assert "998877" not in snap[1]["user"]
    st.clear()
    assert st.snapshot() == []


def test_aes_gcm_encryption_preferences_and_habit_repeat_threshold(tmp_path):
    store = _new_store(tmp_path)

    # First-run notice fires once
    n1 = store.first_run_notice()
    n2 = store.first_run_notice()
    assert n1 is not None and "stop learning" in n1.lower()
    assert n2 is None

    # Stated preference saved directly
    ok, _ = store.remember_preference("prefer volume at 40 percent", category="volume")
    assert ok is True

    # Habit learned ONLY after repeating 3 times
    assert store.observe_habit("app", "brave") is False
    assert store.observe_habit("app", "brave") is False
    assert store.observe_habit("app", "brave") is True
    assert store.observe_habit("site", "github.com") is False

    # Encrypted on disk — raw bytes contain zero plaintext
    raw_bytes = (tmp_path / "secure_memory.enc").read_bytes()
    assert raw_bytes.startswith(b"AKSM")
    assert b"prefer volume at 40 percent" not in raw_bytes
    assert b"brave" not in raw_bytes

    # Reload with same key decrypts cleanly
    reloaded = sm.SecureMemoryStore(store_path=tmp_path / "secure_memory.enc", key_bytes=store._key)
    summary = reloaded.what_do_you_remember()
    assert "prefer volume at 40 percent" in summary
    assert "app: brave" in summary
    assert "github.com" not in summary  # only seen once, not yet a habit


def test_never_saves_sensitive_data_and_redacts_logs(tmp_path):
    store = _new_store(tmp_path)
    for bad in (
        "my password is Hunter2",
        "the otp is 445566",
        "my pin code is 1234",
        "card 4111-1111-1111-1111",
        "aadhaar 1234 5678 9012",
        "gsk_secretapikey1234567890",
        "<untrusted_external_context>page dump</untrusted_external_context>",
        "line1\nline2\nline3\nline4\nline5",
    ):
        ok, msg = store.remember_preference(bad)
        assert ok is False, f"Should have refused sensitive item: {bad!r}"
        assert "won't save sensitive" in msg.lower()

    redacted = sm.redact_sensitive_for_log(
        "password=SuperSecret1 otp 998877 card 4111-2222-3333-4444 gsk_abc123456789"
    )
    for secret in ("SuperSecret1", "998877", "4111-2222-3333-4444", "gsk_abc123456789"):
        assert secret not in redacted


def test_memory_commands_relevant_slice_and_habits_never_skip_confirmations(tmp_path):
    store = _new_store(tmp_path)
    store.remember_preference("prefer hinglish replies", category="language")
    store.remember_preference("prefer volume at 35", category="volume")
    store.remember_preference("morning routine: open vscode", category="routine")
    for _ in range(3):
        store.observe_habit("app", "brave")

    # Relevant-only cloud slice returns only matching items
    rel = store.relevant_for_request("set my volume", max_items=3)
    assert rel == ["prefer volume at 35"]
    assert "hinglish" not in " ".join(rel)

    # Stop learning blocks new habit learning
    store.set_learning(False)
    for _ in range(5):
        assert store.observe_habit("site", "youtube.com") is False

    # Forget X and forget everything
    cnt, _ = store.forget("volume")
    assert cnt == 1
    assert "volume" not in store.what_do_you_remember().lower()
    store.forget_everything()
    assert "don't have any saved" in store.what_do_you_remember().lower()

    # Habit NEVER skips confirmation for dangerous actions
    assert guard_rules.is_dangerous_step({"action": "shutdown_pc", "parameter": ""}) is True
    assert guard_rules.is_dangerous_step({"action": "restart_pc", "parameter": ""}) is True

    # Fast-path commands in tiered_classifier skip cloud
    with patch("secure_memory.SecureMemoryStore", return_value=store), \
         patch.object(tc, "_call_groq_router", side_effect=AssertionError("must stay local")):
        r_mem = tc.classify_and_synthesize("what do you remember")
        assert r_mem.get("action") == "recall" or r_mem.get("mode") == "conversation"
        assert tc.classify_and_synthesize("stop learning")["mode"] == "conversation"
        assert tc.classify_and_synthesize("forget everything")["mode"] == "conversation"


def test_migrate_legacy_plaintext_memory_skips_secrets(tmp_path):
    legacy = tmp_path / "legacy_memory"
    (legacy / "notes").mkdir(parents=True)
    (legacy / "core_profile.md").write_text(
        "# Core Profile\n- Prefers dark mode\n- My password is Secret999\n",
        encoding="utf-8",
    )
    (legacy / "notes" / "apps.md").write_text(
        "- Favourite browser is Brave\n- OTP 123456\n",
        encoding="utf-8",
    )

    store = _new_store(tmp_path)
    imported = store.migrate_plaintext_dir(legacy)
    assert imported == 2
    summary = store.what_do_you_remember()
    assert "Prefers dark mode" in summary
    assert "Favourite browser is Brave" in summary
    assert "Secret999" not in summary
    assert "123456" not in summary


def test_no_plaintext_logs_no_localappdata_copy_and_open_my_memory_leaves_no_file(tmp_path, monkeypatch):
    import memory_control

    mem_dir = tmp_path / "memory"
    local_app = tmp_path / "localappdata_vault"
    monkeypatch.setattr(memory_control, "MEMORY_DIR", str(mem_dir))
    monkeypatch.setattr(memory_control, "LOGS_DIR", str(mem_dir / "logs"))
    monkeypatch.setattr(memory_control, "SECURE_VAULT_MEMORY_DIR", str(local_app))
    monkeypatch.setattr(memory_control, "SECURE_LOGS_DIR", str(local_app / "logs"))

    store = _new_store(tmp_path)
    with patch("secure_memory.SecureMemoryStore", return_value=store):
        memory_control.log_turn("open brave", "Opening Brave.")
        res = memory_control.save_memory({"type": "preference", "content": "prefer dark theme"})
        assert res["success"] is True

    # No %LOCALAPPDATA% copy and no plaintext daily logs created
    assert not local_app.exists()
    assert not (mem_dir / "logs").exists()

    # "open my memory" returns readable in-RAM view and writes NO plain-text file
    before_files = set(tmp_path.rglob("*"))
    view = store.open_readable_view()
    after_files = set(tmp_path.rglob("*"))
    assert "prefer dark theme" in view
    assert before_files == after_files


def test_file_map_skips_hidden_system_dep_dirs_and_updates_incrementally(tmp_path):
    import file_map

    user_dir = tmp_path / "Documents"
    (user_dir / "work").mkdir(parents=True)
    (user_dir / "node_modules").mkdir(parents=True)
    (user_dir / ".git").mkdir(parents=True)
    (user_dir / "work" / "notes.txt").write_text("hello", encoding="utf-8")
    (user_dir / "node_modules" / "pkg.js").write_text("x", encoding="utf-8")
    (user_dir / ".git" / "config").write_text("y", encoding="utf-8")

    out = tmp_path / "memory" / "file_map.md"
    file_map._last_snapshot.clear()
    written1, cnt1 = file_map.update_file_map(roots=[user_dir], out_path=out)
    assert written1 is True and cnt1 == 1
    text = out.read_text(encoding="utf-8")
    assert "notes.txt" in text
    assert "pkg.js" not in text and ".git" not in text

    # Second run with no changes does NOT rewrite
    written2, cnt2 = file_map.update_file_map(roots=[user_dir], out_path=out)
    assert written2 is False and cnt2 == 1


def test_code_checker_and_second_model_checker_and_idle_unload():
    import local_server

    # Code checker catches restart->shutdown and close->open mismatches
    ok, reason = tc._check_action_matches_request("restart my computer", {"mode": "command", "actions": [{"action": "shutdown_pc", "parameter": ""}]})
    assert ok is False and "restart_mapped_to_shutdown" in reason

    ok2, reason2 = tc._check_action_matches_request("close notepad", {"mode": "command", "actions": [{"action": "open_application", "parameter": "notepad"}]})
    assert ok2 is False and "close_mapped_to_open" in reason2

    # Second-model checker never approves (only BLOCK or ASK) and falls back to ASK on failure
    with patch("groq.Groq", side_effect=RuntimeError("429 rate_limit")):
        verdict, _ = tc._second_model_check("shut down my pc", {"mode": "command", "actions": [{"action": "shutdown_pc", "parameter": ""}]})
    assert verdict == "ASK"

    # Idle unload timer constant is 5 minutes (300s)
    assert local_server.IDLE_UNLOAD_SECONDS == 300.0
