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
