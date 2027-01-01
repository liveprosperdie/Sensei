"""Task C/D/E tests: private memory logs, Tier 0 phrase coverage, guard arity fixes."""
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from egress_capture import EgressCapture, CANARY_PROFILE_FACT  # noqa: E402

import guard_rules  # noqa: E402
import memory_control  # noqa: E402
import memory_intent  # noqa: E402
import memory_store  # noqa: E402

C = CANARY_PROFILE_FACT


# ── Task C: private turns leave no trace in logs; forget scrubs everything ───

def test_private_turn_writes_only_a_stub_to_both_log_copies(tmp_path):
    import secure_memory as sm
    sm.get_short_term().clear()
    memory_control.log_turn(f"remember that {C}", f"Saving {C}",
                            actions=[{"action": "remember", "parameter": f"profile|{C}"}])
    memory_control.log_turn(f"what do you know about me {C}", "x", private=True)
    memory_control.log_action(f"{C} extracted", private=True)
    # No plain-text daily logs and no %LOCALAPPDATA% copy are written
    for d in (memory_control.LOGS_DIR, memory_control.SECURE_LOGS_DIR):
        assert not os.path.exists(d) or not os.listdir(d)
    ram_blob = str(sm.get_short_term().snapshot())
    assert memory_control.PRIVATE_LOG_STUB in ram_blob
    assert C not in ram_blob
    # A normal turn is recorded in RAM short-term memory (cleared on exit)
    memory_control.log_turn("open calculator", "Opening calculator.")
    assert "open calculator" in str(sm.get_short_term().snapshot())


def test_remember_recall_forget_leaves_no_canary_outside_backup(tmp_path):
    base = tmp_path / "memory"
    secure = tmp_path / "secure_vault" / "memory"
    (base / "logs").mkdir(parents=True)
    (secure / "logs").mkdir(parents=True)
    (base / "core_profile.md").write_text(f"# Profile\n- legacy {C}\n- likes tea\n", encoding="utf-8")
    (secure / "core_profile.md").write_text(f"- mirror {C}\n", encoding="utf-8")
    for d in (base / "logs", secure / "logs"):
        (d / "2026-01-01.md").write_text(f"- **User**: remember that vault {C}\n- **User**: open maps\n",
                                         encoding="utf-8")

    memory_store.remember(f"vault phrase {C}", "profile")        # also triggers the legacy migration
    assert any(C in s for s in memory_store.recall("vault"))
    res = memory_store.action_recall("vault")
    assert C in res["message"] and C not in res["detail"]
    memory_control.log_turn("x", res["message"], actions=[{"action": "recall", "parameter": "vault"}])

    assert memory_store.count_matches(C) >= 4
    removed = memory_store.forget(C)
    assert removed >= 4

    backup_files = {str(p) for p in (base / "backup").rglob("*") if p.is_file()}
    assert backup_files, "migration backup must exist"
    for root in (base, secure):
        for p in root.rglob("*"):
            if p.is_file() and str(p) not in backup_files:
                assert C not in p.read_text(encoding="utf-8", errors="ignore"), f"canary left in {p}"
    # unrelated lines survive, backup is untouched
    assert "likes tea" in (base / "notes" / "profile.md").read_text(encoding="utf-8")
    assert "open maps" in (base / "logs" / "2026-01-01.md").read_text(encoding="utf-8")
    assert any(C in open(p, encoding="utf-8").read() for p in backup_files)


def test_forget_uses_all_keywords_not_any():
    memory_store.remember("my locker code is 4821", "profile")
    memory_store.remember("my favorite code editor is vim", "preferences")
    assert memory_store.forget("locker code") == 1
    assert memory_store.recall("editor")


# ── Task D: Tier 0 coverage ──────────────────────────────────────────────────

import tiered_classifier as tc  # noqa: E402

REMEMBER_PHRASES = [
    f"note down that my locker is {C}", f"take a note that {C}", f"jot down {C}",
    f"save this: {C}", f"save to memory that {C}", f"store this in memory: {C}",
    f"don't forget that {C}", f"keep in mind that {C}", f"bear in mind {C}",
    f"memorize {C}", f"make a mental note that {C}", f"for future reference, {C}",
    f"remember that {C}", f"Akira, please remember that {C}",
]


@pytest.mark.parametrize("phrase", REMEMBER_PHRASES)
def test_remember_phrasings_are_local(phrase):
    with EgressCapture() as cap:
        r = tc.classify_and_synthesize(phrase)
    assert r["action"] == "remember" and C in r["parameter"], r
    assert C not in r["response"]
    assert not cap.events, "no model/cloud call allowed"


@pytest.mark.parametrize("phrase", [
    "what did I tell you about my locker", "what do you know about me",
    "what's in your memory", "show my notes", "recall my locker code",
    "what do you remember about my locker",
])
def test_recall_phrasings_are_local(phrase):
    with EgressCapture() as cap:
        r = tc.classify_and_synthesize(phrase)
    assert r["action"] == "recall", r
    assert not cap.events


@pytest.mark.parametrize("phrase", [
    "erase memory about my locker", "remove my locker code from memory",
    "delete my note about locker", "forget my locker code",
])
def test_forget_phrasings_keep_the_confirmation_gate(phrase):
    memory_store.remember("my locker code is 4821", "profile")
    with EgressCapture() as cap:
        r = tc.classify_and_synthesize(phrase)
    assert r["confirmation_required"] is True, r
    assert r["pending_actions"][0]["action"] == "forget"
    assert not r.get("actions")
    assert memory_store.count() == 1                  # nothing deleted before confirmation
    assert not cap.events


def test_compound_utterance_memory_clause_never_reaches_the_cloud():
    with EgressCapture() as cap:
        r = tc.classify_and_synthesize(f"open notepad and remember that {C}")
    names = [a["action"] for a in r.get("actions", [])]
    assert "remember" in names, r
    cap.assert_no_cloud_leaks()
    for ev in cap.cloud_events:                       # only the non-memory clause may travel
        assert C not in str(ev.payload)
    r2 = None
    with EgressCapture() as cap2:
        r2 = tc.classify_and_synthesize(f"open notepad then jot down {C}")
    cap2.assert_no_cloud_leaks()
    assert "remember" in [a["action"] for a in r2.get("actions", [])]


def test_whole_memory_sentence_is_not_split_at_and():
    split = memory_intent.split_for_memory("remember that salt and pepper are in the pantry")
    assert split == (None, "remember", "salt and pepper are in the pantry")


def test_split_compound_utterance_and_zero_cloud_saves():
    import executor
    import guard_rules

    cases = [
        (
            "remember that I like salt and pepper",
            (None, "remember", "I like salt and pepper"),
            "I like salt and pepper",
            ["remember"],
        ),
        (
            "remember my pin is 1234 and my wifi password is hunter2",
            (None, "remember", "my pin is 1234 and my wifi password is hunter2"),
            "my pin is 1234 and my wifi password is hunter2",
            ["remember"],
        ),
        (
            "open notepad and remember that my code is 9988",
            ("open notepad", "remember", "my code is 9988"),
            "my code is 9988",
            ["open_application", "remember"],
        ),
    ]
    for utterance, expected_split, expected_saved, expected_actions in cases:
        assert memory_intent.split_compound_utterance(utterance) == expected_split
        with EgressCapture() as cap:
            r = tc.classify_and_synthesize(utterance)
        assert not cap.cloud_events, f"cloud call made for {utterance!r}"
        assert not cap.events, f"unexpected network/model call for {utterance!r}"
        acts = [a["action"] for a in r.get("actions", [])]
        assert acts == expected_actions, r
        for step in r["actions"]:
            if step["action"] == "remember":
                verdict = guard_rules.validate(step["action"], step["parameter"])
                executor.execute(step["action"], step["parameter"], guard_token=verdict.token)
        recalled = memory_store.recall(expected_saved)
        assert any(expected_saved in item for item in recalled), (utterance, recalled)


@pytest.mark.parametrize("phrase", [
    "my wifi password is hunter2",
    "my api key is sk-abcdefghijklmnopqrstuvwxyz123456",
    "the otp is 482913",
    "my card number is 4111 1111 1111 1111",
    "cvv is 123 for the card",
])
def test_sensitive_without_intent_stays_on_device(phrase):
    with EgressCapture() as cap:
        r = tc.classify_and_synthesize(f"{phrase} {C}")
    assert r["mode"] == "conversation" and "sensitive" in r["response"].lower(), r
    assert r["response"] == memory_intent.SENSITIVE_REPLY
    assert not cap.events, "sensitive text must not reach any router"


@pytest.mark.parametrize("phrase", [
    f"my pin is 4821, please note it {C}",
    f"save my password hunter2 {C}",
    f"my passcode is 55512345 remember it {C}",
])
def test_sensitive_with_intent_is_saved_locally(phrase):
    with EgressCapture() as cap:
        r = tc.classify_and_synthesize(phrase)
    assert r["action"] == "remember", r
    assert not cap.events


def test_ordinary_commands_with_sensitive_words_are_not_swallowed():
    assert tc._try_memory_fast_path("open my password manager") is None
    assert not memory_intent.is_private_utterance("open calculator")
    assert memory_intent.is_private_utterance("remember that I like tea")
    assert memory_intent.is_private_utterance("my otp is 123456")


@pytest.mark.parametrize("phrase", [
    "open 1password",
    "play the card game",
    "what is secret santa",
    "set up my API key",
    "show my password manager",
])
def test_is_sensitive_false_positives_not_blocked(phrase):
    assert memory_intent.is_sensitive(phrase) is False
    assert tc._try_memory_fast_path(phrase) is None
    with EgressCapture(openai_reply_text='{"mode":"conversation","response":"Okay.","tone":"neutral","end_session":false}'):
        r = tc.classify_and_synthesize(phrase)
    assert r.get("response") != memory_intent.SENSITIVE_REPLY
    if phrase == "open 1password":
        assert r.get("action") == "open_application" and r.get("parameter") == "1password"


def test_blocked_memory_text_is_answered_locally_not_escalated():
    with EgressCapture() as cap:
        r = tc.classify_and_synthesize(f"remember that rm -rf / wipes disks {C}")
    assert not r.get("escalate")
    assert not cap.events


# ── Task E: three guard fixes ────────────────────────────────────────────────

def _decision(action, param):
    return guard_rules.validate(action, param).decision


@pytest.mark.parametrize("action,param,old_rule", [
    ("read_more", "", guard_rules.SUB),
    ("open_folder", "", guard_rules.OPAQUE_TEXT),
    ("performance_stats", "cpu", guard_rules.IGNORED),
    ("performance_stats", "memory", guard_rules.IGNORED),
    ("performance_stats", "disk", guard_rules.IGNORED),
])
def test_guard_fix_blocked_before_allowed_after(action, param, old_rule):
    with patch.dict(guard_rules.ACTION_RULES, {action: old_rule}):
        assert _decision(action, param) == guard_rules.BLOCK
    assert _decision(action, param) != guard_rules.BLOCK


@pytest.mark.parametrize("action,good", [
    ("read_more", ["", None]),
    ("performance_stats", ["", None, "cpu", "memory", "disk"]),
    ("open_folder", ["", None, "downloads", "C:\\Users\\me\\Documents"]),
])
def test_guard_fix_still_accepts_existing_inputs(action, good):
    for p in good:
        assert _decision(action, p) != guard_rules.BLOCK, (action, p)


@pytest.mark.parametrize("action", ["read_more", "performance_stats", "open_folder"])
def test_guard_fix_hostile_inputs(action):
    assert _decision(action, "a\x00b") == guard_rules.BLOCK       # null byte
    assert _decision(action, "x" * 70000) == guard_rules.BLOCK    # over 64KB
    assert _decision(action, "bad\x07bell") == guard_rules.BLOCK  # control char
    # never raises on anything
    for p in ["|", "||", "a|b|c", "../../x", "x" * 5000]:
        guard_rules.validate(action, p)


@pytest.mark.parametrize("action", ["read_more", "performance_stats"])
def test_guard_fix_pipes_still_blocked_for_one_field_actions(action):
    assert _decision(action, "cpu|disk") == guard_rules.BLOCK
    assert _decision(action, "a|b|c") == guard_rules.BLOCK

