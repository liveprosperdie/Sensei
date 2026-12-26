"""Task 6/7 tests: Obsidian cut flag + local private memory (never to the cloud)."""
import importlib
import os
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from egress_capture import EgressCapture, CANARY_PROFILE_FACT  # noqa: E402

import memory_store  # noqa: E402


# ── memory_store ─────────────────────────────────────────────────────────────

def test_remember_recall_roundtrip_and_layout(tmp_path):
    memory_store.remember("I prefer dark mode in every editor", "preferences")
    memory_store.remember("Sensei is my voice assistant project", "projects")
    assert memory_store.list_topics() == ["preferences", "projects"]
    assert memory_store.count() == 2
    assert os.path.isfile(tmp_path / "memory" / "notes" / "preferences.md")
    hits = memory_store.recall("dark mode")
    assert hits and hits[0].startswith("preferences:") and "dark mode" in hits[0]
    assert memory_store.recall("project sensei")[0].startswith("projects:")
    assert memory_store.recall("quantum chromodynamics") == []


def test_remember_dedupes_and_rejects_empty():
    assert memory_store.remember("likes tea")["duplicate"] is False
    assert memory_store.remember("Likes TEA")["duplicate"] is True
    assert memory_store.count() == 1
    with pytest.raises(ValueError):
        memory_store.remember("   ")


def test_topic_cannot_escape_notes_dir(tmp_path):
    memory_store.remember("x", "../../evil")
    notes = tmp_path / "memory" / "notes"
    assert all(p.parent == notes for p in notes.glob("*.md"))
    assert not (tmp_path / "evil.md").exists()


def test_forget_only_inside_notes_and_needs_keywords(tmp_path):
    outside = tmp_path / "memory" / "keep.txt"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("do not touch", encoding="utf-8")
    memory_store.remember("my passport number is 12345", "profile")
    memory_store.remember("I like green tea", "preferences")
    assert memory_store.forget("it") == 0            # no usable keyword: deletes nothing
    assert memory_store.count_matches("passport") == 1
    assert memory_store.forget("passport") == 1
    assert memory_store.count() == 1
    assert outside.read_text(encoding="utf-8") == "do not touch"


def test_legacy_migration_copies_with_backup_and_never_overwrites(tmp_path):
    base = tmp_path / "memory"
    base.mkdir(parents=True, exist_ok=True)
    legacy = base / "core_profile.md"
    legacy.write_text("# Akira Core Profile\n- Name is Shrey\n", encoding="utf-8")
    original = legacy.read_text(encoding="utf-8")
    assert memory_store.recall("shrey") == ["profile: Name is Shrey"]
    assert legacy.read_text(encoding="utf-8") == original            # original untouched
    assert list((base / "backup").glob("core_profile.md.bak*"))      # backup kept
    memory_store.remember("second fact", "profile")
    memory_store.migrate_legacy()                                    # idempotent
    assert memory_store.count() == 2


def test_recall_action_reply_has_private_suffix_and_stub_detail():
    memory_store.remember("my cat is called Miso", "profile")
    res = memory_store.action_recall("cat")
    assert res["message"].endswith(memory_store.PRIVATE_SUFFIX)
    assert "Miso" in res["message"]
    assert res["detail"] == "recall: 1 note found"      # what the cloud history gets
    assert "Miso" not in res["detail"] and res["private"] is True
    empty = memory_store.action_recall("zebra")
    assert empty["message"].endswith(memory_store.PRIVATE_SUFFIX)
    assert empty["detail"] == "recall: 0 notes found"


def test_record_action_results_stores_only_the_stub():
    import claude_handler
    memory_store.remember(f"secret {CANARY_PROFILE_FACT}", "profile")
    claude_handler.conversation_history.clear()
    claude_handler.record_action_results([memory_store.action_recall("secret")])
    joined = " ".join(m["content"] for m in claude_handler.conversation_history)
    assert "recall: 1 note found" in joined
    assert CANARY_PROFILE_FACT not in joined


# ── Tier 0 ───────────────────────────────────────────────────────────────────

def test_tier0_patterns_handled_before_any_cloud_call():
    import tiered_classifier as tc
    with EgressCapture() as cap:
        r0 = tc.classify_and_synthesize("remember that my wifi password is hunter2")
        assert r0["action"] == "remember" and "hunter2" in r0["parameter"]
        assert "hunter2" not in r0["response"]
        r = tc.classify_and_synthesize(f"remember that my locker code is {CANARY_PROFILE_FACT}")
        assert r["action"] == "remember" and CANARY_PROFILE_FACT in r["parameter"]
        assert CANARY_PROFILE_FACT not in r["response"]          # spoken text never echoes it
        r2 = tc.classify_and_synthesize("what do you remember about my locker")
        assert r2["action"] == "recall"
        r3 = tc.classify_and_synthesize("what do you remember")
        assert r3["action"] == "recall" and r3["parameter"] == ""
        assert not cap.events, "Tier 0 memory commands must make no model call"


def test_tier0_forget_requires_confirmation_and_deletes_nothing_yet():
    import tiered_classifier as tc
    memory_store.remember("my gym locker code is 4821", "profile")
    r = tc.classify_and_synthesize("forget my locker code")
    assert r["confirmation_required"] is True
    assert r["pending_actions"][0]["action"] == "forget"
    assert not r.get("actions")
    assert "4821" not in r["response"] and "locker" not in r["response"]
    assert memory_store.count() == 1                        # nothing deleted until confirmed
    none = tc.classify_and_synthesize("forget my dentist")
    assert none["mode"] == "conversation"


def test_forget_is_confirmation_gated_in_akira_safety_net():
    import akira
    assert akira._is_dangerous_step({"action": "forget", "parameter": "x"})


def test_executor_actions_registered_and_guard_rules_cover_them():
    import executor
    import guard_rules
    for name in ("remember", "recall", "forget"):
        assert name in executor._ACTION_MAP and name in guard_rules.ACTION_RULES
    assert guard_rules.validate("remember", "projects|working on Sensei | voice").decision != guard_rules.BLOCK
    assert guard_rules.validate("recall", "").decision != guard_rules.BLOCK


def test_executor_remember_recall_run_locally():
    import executor
    with EgressCapture() as cap:
        assert executor._ACTION_MAP["remember"]("projects|Sensei voice assistant")["success"]
        assert "Sensei" in executor._ACTION_MAP["recall"]("sensei")["message"]
        assert not cap.events


# ── Never to the cloud (canary) ──────────────────────────────────────────────

def test_cloud_hint_is_fixed_constant_without_memory_content():
    import claude_handler
    memory_store.remember(f"profile {CANARY_PROFILE_FACT}", "profile")
    text = "\n".join(b["text"] for b in claude_handler.system_blocks("date"))
    assert memory_store.MEMORY_HINT in text
    assert CANARY_PROFILE_FACT not in text
    import tiered_classifier as tc
    assert memory_store.MEMORY_HINT in tc._build_router_system_prompt()
    assert CANARY_PROFILE_FACT not in tc._build_router_system_prompt()


def test_canary_in_memory_notes_never_in_any_cloud_payload(tmp_path, monkeypatch):
    import json
    import claude_handler
    import gateway_client
    import gemini_head
    import memory_compaction
    import tiered_classifier as tc
    from teaching import pipeline, workspace

    memory_store.remember(f"The vault phrase is {CANARY_PROFILE_FACT}", "profile")
    (tmp_path / "memory" / "core_profile.md").write_text(
        f"- legacy {CANARY_PROFILE_FACT}\n", encoding="utf-8")

    # Seed an old log (>30 days) for memory_compaction
    logs_dir = tmp_path / "memory" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "2020-01-01.md").write_text(f"Old log mentioning {CANARY_PROFILE_FACT}\n", encoding="utf-8")
    monkeypatch.setattr(memory_compaction, "LOGS_DIR", str(logs_dir))

    claude_handler.conversation_history.clear()
    plan = ('{"reasoning": "r", "plan": [], "summary": "ok", "ask": null}')
    teach_plan_json = (
        '{"topic": "Pointers in C", "assumed_level": "beginner", '
        '"audience_note": "For beginners.", '
        '"reliable_sources": [{"name": "C Ref", "type": "reference", "url_or_ref": "K&R", "why": "Std"}], '
        '"lessons": ['
        '{"title": "L1", "summary": "S1", "key_concepts": ["a", "b"]},'
        '{"title": "L2", "summary": "S2", "key_concepts": ["c", "d"]},'
        '{"title": "L3", "summary": "S3", "key_concepts": ["e", "f"]},'
        '{"title": "L4", "summary": "S4", "key_concepts": ["g", "h"]},'
        '{"title": "L5", "summary": "S5", "key_concepts": ["i", "j"]}'
        ']}'
    )

    with EgressCapture(openai_reply_text=plan, anthropic_reply_text=plan, local_down=True) as cap, \
         patch.dict(os.environ, {"TEACH_WORKSPACE": str(tmp_path / "teach"), "GROQ_API_KEY": "gsk_test_dummy"}), \
         patch("tiered_config.is_claude_disabled", return_value=False):
        # 1) ask_akira routing
        claude_handler.ask_akira("open calculator", skip_context=True)
        # 2) gemini_head (_route_via_groq and _route_via_openrouter)
        sys_b = claude_handler.system_blocks("date")
        gemini_head._route_via_groq("gsk_test_dummy", [{"role": "user", "content": "hi"}], sys_b, schema={})
        gemini_head._route_via_openrouter("sk-or-dummy", [{"role": "user", "content": "hi"}], sys_b, schema={})
        # 3) gateway call
        gateway_client.call_route("hi", {"system": sys_b}, session_id="s1")
        # 4) tiered_classifier Groq router
        try:
            tc._call_groq_router("open calculator")
        except Exception:
            pass
        # 5) recall turn feeds cloud history only the stub
        claude_handler.record_action_results([memory_store.action_recall("vault")])
        # 6) deliberate & synthesize_action_reply
        claude_handler.deliberate("what should I do next", context="foreground app: Notepad")
        claude_handler.synthesize_action_reply()
        # 7) teaching pipeline
        meta = workspace.create_topic("Pointers in C", "beginner")
        with patch("teaching.llm.head", wraps=lambda sys_p, usr_p, **kw: (
            cap.record("teaching.llm.head", "https://api.groq.com/openai/v1/chat/completions", {"system": sys_p, "user": usr_p}),
            json.loads(teach_plan_json),
        )[1]):
            pipeline.plan_topic(meta["topic_slug"])
        # 8) memory_compaction (runs locally only; when local is down it fails closed with 0 cloud calls)
        memory_compaction.run_compaction()

        assert len(cap.cloud_events) >= 6, "expected cloud calls across all tested paths"
        cap.assert_no_cloud_leaks()
        # Assert cloud routing payloads received the fixed MEMORY_HINT and never the canary
        routing_payloads = "\n".join(str(e.payload) for e in cap.cloud_events)
        assert memory_store.MEMORY_HINT in routing_payloads
        assert CANARY_PROFILE_FACT not in routing_payloads


def test_memory_observer_skips_when_local_guard_is_down_and_never_uses_cloud():
    import memory_observer
    with EgressCapture(local_down=True) as cap:
        memory_observer._observe_turn_blocking(f"I always drink {CANARY_PROFILE_FACT}")
        assert not cap.cloud_events


def test_memory_observer_skips_when_guard_is_not_actually_local(monkeypatch):
    import memory_observer
    import servant_clients
    monkeypatch.setattr(servant_clients, "GUARD",
                        servant_clients.Tier("GUARD", "m", "https://localhost.evil.com/v1", "NOPE"))
    with EgressCapture() as cap:
        memory_observer._observe_turn_blocking("my name is Sam")
        assert not cap.events


def test_private_reply_uses_local_tts_only():
    import claude_handler
    with EgressCapture() as cap, \
         patch.object(claude_handler, "pyttsx3", None):
        claude_handler.speak("Here's what I remember: tea. (from my private local memory)", private=True)
        assert not [e for e in cap.events if "edge" in e.destination.lower() or e.locality == "CLOUD"]


# ── Obsidian cut flag ────────────────────────────────────────────────────────

def test_obsidian_disabled_by_default_everywhere(monkeypatch):
    monkeypatch.delenv("AKIRA_ENABLE_OBSIDIAN", raising=False)
    import claude_handler
    import executor
    import feature_flags
    import guard_rules
    import obsidian_context
    import session_context_cache as scc
    import tiered_classifier as tc

    assert feature_flags.obsidian_enabled() is False
    # prompt: the Obsidian block is gone (module was imported with the flag off)
    assert "obsidian_control|" not in claude_handler.AKIRA_PROMPT
    assert "OBSIDIAN (the user's" not in claude_handler.AKIRA_PROMPT
    assert "LOCAL MEMORY" in claude_handler.AKIRA_PROMPT
    # routing action enum + Groq router spec
    claude_handler._action_enum_cache = None
    assert "obsidian_control" not in claude_handler._action_enum()
    assert "obsidian_control" not in tc._build_action_rules_spec()
    # code + guard rule stay
    assert "obsidian_control" in guard_rules.ACTION_RULES
    assert "obsidian_control" in executor._ACTION_MAP
    # executor says so plainly
    res = executor._ACTION_MAP["obsidian_control"]("search|anything")
    assert res["success"] is False and "Obsidian is disabled" in res["message"]
    # no note context anywhere
    assert obsidian_context.session_line() == ""
    obsidian_context.set_focus_mode(True)
    try:
        assert obsidian_context.is_focus_mode() is False
    finally:
        obsidian_context.set_focus_mode(False)
    st = scc.get_cache().capture_state(lambda: {}, lambda: [], get_note_fn=lambda: "Obsidian note open: Secret Plans")
    assert st.note_context == ""
    blocks = "\n".join(b["text"] for b in claude_handler.system_blocks("d"))
    assert "FOCUS MODE" not in blocks


def test_obsidian_can_be_reenabled(monkeypatch):
    monkeypatch.setenv("AKIRA_ENABLE_OBSIDIAN", "1")
    import executor
    import feature_flags
    assert feature_flags.obsidian_enabled() is True
    with patch.dict(sys.modules, {"obsidian_control": type(sys)("obsidian_control")}):
        sys.modules["obsidian_control"].obsidian_control = lambda a, b=None: {"success": True, "message": f"ran {a}"}
        assert executor._ACTION_MAP["obsidian_control"]("status")["message"] == "ran status"

