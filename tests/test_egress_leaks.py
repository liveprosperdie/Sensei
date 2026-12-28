"""
PHASE 0 — Outbound Leak Test Suite
==================================
Tests scenarios (a) through (k) using ``tests.egress_capture.EgressCapture``
with mocked Selenium, audio, and Google MCP (no network or hardware required).

Assertion in every test: no canary string appears in any payload sent to a
``CLOUD`` destination.
"""

from __future__ import annotations

import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.egress_capture import (
    ALL_CANARIES,
    CANARY_CLIPBOARD,
    CANARY_DOM,
    CANARY_EMAIL,
    CANARY_FILE_TEXT,
    CANARY_PROFILE_FACT,
    CANARY_URL,
    CANARY_URL_TOKEN,
    CANARY_WINDOW,
    EgressCapture,
    classify_destination,
)


# ---------------------------------------------------------------------------
# Shared Mock PC / Browser Context Builders
# ---------------------------------------------------------------------------
def _canary_pc_context_turn1() -> dict:
    return {
        "foreground_app": "Google Chrome",
        "open_windows": ["Google Chrome", "Visual Studio Code"],
        "browser_open": True,
        "current_url": "https://www.google.com",
        "current_page_title": "Google",
        "open_tabs": [
            {"index": 1, "title": "Google", "url": "https://www.google.com"},
        ],
    }


def _canary_pc_context_turn2() -> dict:
    return {
        "foreground_app": f"{CANARY_WINDOW} - Notepad",
        "open_windows": [
            f"{CANARY_WINDOW} - Notepad",
            f"Secret Doc {CANARY_WINDOW} - Google Chrome",
            "Visual Studio Code",
        ],
        "browser_open": True,
        "current_url": CANARY_URL,
        "current_page_title": f"Private Doc {CANARY_WINDOW}",
        "open_tabs": [
            {"index": 1, "title": f"Private Doc {CANARY_WINDOW}", "url": CANARY_URL},
            {"index": 2, "title": f"Internal Portal {CANARY_DOM}", "url": f"https://internal.corp.local/view?token={CANARY_URL_TOKEN}"},
        ],
    }


# ---------------------------------------------------------------------------
# 0. Sanity Check: Locality Classification Rules
# ---------------------------------------------------------------------------
def test_locality_classification_rules():
    """Verify LOCAL vs CLOUD classification, including GATEWAY_URL loopback override."""
    import gateway_client

    assert classify_destination("http://127.0.0.1:8081/v1/chat/completions") == "LOCAL"
    assert classify_destination("http://localhost:8082/v1/chat/completions") == "LOCAL"
    assert classify_destination("http://[::1]:8083/v1/chat/completions") == "LOCAL"
    # Gateway points at 127.0.0.1:8000 by default, but proxies to cloud models -> CLOUD
    assert classify_destination(f"{gateway_client.GATEWAY_URL}/v1/route") == "CLOUD"
    assert classify_destination("http://127.0.0.1:8000/v1/route", is_gateway=True) == "CLOUD"
    # Substring spoofing or tunnels must be CLOUD
    assert classify_destination("https://abc123.ngrok-free.app/v1/chat/completions") == "CLOUD"
    assert classify_destination("https://localhost.evil.com/v1/chat/completions") == "CLOUD"
    assert classify_destination("https://evil.com/127.0.0.1/v1") == "CLOUD"
    assert classify_destination("https://api.groq.com/openai/v1/chat/completions") == "CLOUD"
    assert classify_destination("https://api.anthropic.com/v1/messages") == "CLOUD"


# ---------------------------------------------------------------------------
# Scenario (a): session_context_cache turn 1 and turn 2 through compute_delta
#               and format_delta_context -> sent to cloud routing
# ---------------------------------------------------------------------------
def test_scenario_a_session_context_cache_turn1_and_turn2():
    import executor
    import session_context_cache
    import tiered_classifier

    cache = session_context_cache.SessionContextCache()
    tabs_turn1 = _canary_pc_context_turn1()["open_tabs"]
    tabs_turn2 = _canary_pc_context_turn2()["open_tabs"]
    note_fn = MagicMock(side_effect=["", f"Active note: {CANARY_FILE_TEXT}"])

    with EgressCapture() as cap, \
         patch("executor.get_pc_context", side_effect=[_canary_pc_context_turn1(), _canary_pc_context_turn2()]), \
         patch("executor.get_all_tabs", side_effect=[tabs_turn1, tabs_turn2]):

        # Turn 1: full context
        ctx_turn1 = cache.get_context_for_turn(
            "sess-canary", 1, executor.get_pc_context, executor.get_all_tabs, note_fn
        )
        tiered_classifier.escalate_to_free_brain("open spotify", delta_context=ctx_turn1)

        # Turn 2: compute_delta -> format_delta_context
        ctx_turn2 = cache.get_context_for_turn(
            "sess-canary", 2, executor.get_pc_context, executor.get_all_tabs, note_fn
        )
        tiered_classifier.escalate_to_free_brain("play music", delta_context=ctx_turn2)

        assert len(cap.cloud_events) >= 2
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (b): claude_handler.ask_akira(skip_context=False) with
#               executor.get_pc_context mocked
# ---------------------------------------------------------------------------
def test_scenario_b_ask_akira_skip_context_false():
    import claude_handler

    claude_handler.conversation_history.clear()
    with EgressCapture() as cap, \
         patch("tiered_config.is_claude_disabled", return_value=False), \
         patch.object(claude_handler, "system_blocks", return_value="System prompt"), \
         patch("executor.get_pc_context", return_value=_canary_pc_context_turn2()):

        claude_handler.ask_akira("what time is it", skip_context=False)

        assert len(cap.cloud_events) >= 1
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (c): record_action_results with read_file, list_folder,
#               read_clipboard and gmail results, then next routing call and
#               synthesize_action_reply with local server unreachable
# ---------------------------------------------------------------------------
def test_scenario_c_record_action_results_and_synthesize_reply():
    import claude_handler

    claude_handler.conversation_history.clear()
    with EgressCapture(local_down=True) as cap, \
         patch("tiered_config.is_claude_disabled", return_value=False), \
         patch.object(claude_handler, "system_blocks", return_value="System prompt"):

        claude_handler.record_action_results([
            {"success": True, "message": f"Read notes.txt: {CANARY_FILE_TEXT}"},
            {"success": True, "detail": f"Files in folder: {CANARY_WINDOW}.docx"},
            {"success": True, "message": f"Clipboard: {CANARY_CLIPBOARD}"},
            {"success": True, "detail": f"From Alice: {CANARY_EMAIL}"},
        ])

        # 1) synthesize_action_reply when local SERVANT_MECH is unreachable
        claude_handler.synthesize_action_reply()

        # 2) Next routing call includes conversation_history (Turn 2)
        claude_handler.ask_akira("thanks", skip_context=True)

        assert len(cap.cloud_events) >= 1
        cap.assert_no_cloud_leaks()


def test_scenario_c_turn2_and_turn3_canary_checks():
    import claude_handler

    claude_handler.conversation_history.clear()
    with EgressCapture(local_down=True) as cap, \
         patch("tiered_config.is_claude_disabled", return_value=False), \
         patch.object(claude_handler, "system_blocks", return_value="System prompt"):

        # Turn 1: read_file executed and recorded
        claude_handler.record_action_results([
            {"success": True, "message": f"Read secret.txt: {CANARY_FILE_TEXT}"},
        ])

        # Turn 2: Follow-up question "what was in that file?"
        claude_handler.ask_akira("what was in that file?", skip_context=True)
        assert len(cap.cloud_events) == 1
        cap.assert_no_cloud_leaks()

        # Turn 3: Follow-up command "summarize it"
        claude_handler.ask_akira("summarize it", skip_context=True)
        assert len(cap.cloud_events) == 2
        cap.assert_no_cloud_leaks()


def test_scenario_c_step_result_chaining():
    import akira
    import action_router

    # Test that {{s1.result}} parameter substitution uses the real local result
    steps = [
        {"id": "s1", "action": "download_image", "parameter": "nature"},
        {"id": "s2", "action": "set_wallpaper", "parameter": "{{s1.result}}", "depends_on": "s1"}
    ]
    step_results = {}
    
    executed_params = []
    def fake_execute(action, parameter, *args, **kwargs):
        executed_params.append((action, parameter))
        if action == "download_image":
            return {"success": True, "path": "C:/Users/Pictures/nature.jpg", "message": "Saved"}
        return {"success": True, "message": "Wallpaper updated"}

    def fake_run_guarded(step, exec_fn, *args, **kwargs):
        act = step.get("action")
        param = step.get("parameter")
        res = fake_execute(act, param)
        return action_router.Outcome(
            tier=action_router.tier_of(act) if hasattr(action_router, "tier_of") else "safe",
            verdict=MagicMock(allowed=True),
            executed=True,
            result=res,
        )

    with patch("executor.execute", side_effect=fake_execute), \
         patch("action_router.run_guarded", side_effect=fake_run_guarded), \
         patch("akira.speak_and_wait"):
        akira.run_actions({"actions": steps}, step_results=step_results)

    assert len(executed_params) == 2
    assert executed_params[1] == ("set_wallpaper", "C:/Users/Pictures/nature.jpg")


def test_scenario_c_read_more_followup():
    import executor
    import chunked_read

    # Test chunked_read prime and read_more
    sample_text = "Paragraph one with detail. " * 30
    chunked_read.prime("test.txt", sample_text)
    
    res = executor.read_more()
    assert res.get("success") is True
    assert "Paragraph one with detail" in res.get("message", "")
    assert res.get("speak") is True


# ---------------------------------------------------------------------------
# Scenario (d): system_blocks with a core_profile.md present
# ---------------------------------------------------------------------------
def test_scenario_d_system_blocks_with_core_profile():
    import claude_handler

    claude_handler.conversation_history.clear()
    orig_exists = os.path.exists
    orig_open = open

    def _mock_exists(p):
        if str(p).replace("\\", "/").endswith("memory/core_profile.md"):
            return True
        return orig_exists(p)

    def _mock_open(p, *args, **kwargs):
        if str(p).replace("\\", "/").endswith("memory/core_profile.md"):
            import io
            return io.StringIO(f"- User secret fact: {CANARY_PROFILE_FACT}\n")
        return orig_open(p, *args, **kwargs)

    with EgressCapture() as cap, \
         patch("tiered_config.is_claude_disabled", return_value=False), \
         patch("os.path.exists", side_effect=_mock_exists), \
         patch("builtins.open", side_effect=_mock_open):

        claude_handler.ask_akira("hello", skip_context=True)

        assert len(cap.cloud_events) >= 1
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (e1): akira._process_command passing context_prefix into
#                memory_observer.observe_turn_async and _build_session_context fallback
# ---------------------------------------------------------------------------
def test_scenario_e1_akira_process_command_and_fallback_context():
    import akira
    import memory_observer
    import session_context_cache

    tabs_turn2 = _canary_pc_context_turn2()["open_tabs"]

    with EgressCapture(local_down=True) as cap, \
         patch.object(akira, "get_pc_context", return_value=_canary_pc_context_turn2()), \
         patch.object(akira, "get_all_tabs", return_value=tabs_turn2), \
         patch.object(session_context_cache.SessionContextCache, "get_context_for_turn", side_effect=RuntimeError("cache failure")), \
         patch.object(memory_observer, "observe_turn_async", side_effect=lambda txt: memory_observer._observe_turn_blocking(txt)), \
         patch.object(akira, "get_akira_response", return_value='{"reply": "Okay.", "actions": []}'):

        # 1) _build_session_context fallback when session_context_cache raises
        fallback_ctx = akira._build_session_context()

        # 2) When _process_command runs and calls memory_observer.observe_turn_async,
        #    only raw_text (not context_prefix + raw_text) should be observed.
        raw_text = "open calculator"
        context_prefix = f"[DESKTOP STATE: {CANARY_WINDOW} {CANARY_URL}]\n"
        with patch.object(akira, "_build_session_context", return_value=context_prefix), \
             patch.object(akira, "handle_response", return_value=True):
            akira._process_command(raw_text)

        for canary in ALL_CANARIES:
            assert canary not in fallback_ctx, f"Fallback context leaked {canary!r}: {fallback_ctx!r}"
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (e2): memory_observer with the local GUARD down
# ---------------------------------------------------------------------------
def test_scenario_e2_memory_observer_with_local_guard_down():
    import memory_observer

    with EgressCapture(local_down=True) as cap:
        memory_observer._observe_turn_blocking(f"Please remember my secret profile fact: {CANARY_PROFILE_FACT}")

        # local GUARD down -> the turn is skipped; nothing may reach a cloud model
        assert len(cap.cloud_events) == 0
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (f): read_file -> _summarize_for_speech
# ---------------------------------------------------------------------------
def test_scenario_f_read_file_summarize_for_speech():
    import executor

    long_secret_text = (f"Confidential document body with {CANARY_FILE_TEXT}. " * 10)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
        tf.write(long_secret_text)
        temp_path = tf.name

    try:
        with EgressCapture(local_down=True) as cap, \
             patch.object(executor, "_resolve_path", return_value=(temp_path, None)):
            res = executor.read_file(temp_path)

            assert res.get("success") is False
            assert res.get("message") == "I kept that on this device."
            assert len(cap.cloud_events) == 0
            cap.assert_no_cloud_leaks()
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


# ---------------------------------------------------------------------------
# Scenario (g): summarize_file with the local model down
# ---------------------------------------------------------------------------
def test_scenario_g_summarize_file_with_local_down():
    import executor

    secret_text = f"Quarterly report containing {CANARY_FILE_TEXT} and internal figures."
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
        tf.write(secret_text)
        temp_path = tf.name

    try:
        with EgressCapture(local_down=True) as cap, \
             patch.object(executor, "_resolve_path", return_value=(temp_path, None)):
            res = executor.summarize_file(temp_path)

            assert res.get("success") is False
            assert res.get("message") == "I kept that on this device."
            assert len(cap.cloud_events) == 0
            cap.assert_no_cloud_leaks()
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


# ---------------------------------------------------------------------------
# Scenario (h): file_to_doc
# ---------------------------------------------------------------------------
def test_scenario_h_file_to_doc():
    import executor
    import google_mcp

    secret_text = f"Private notes to convert to doc: {CANARY_FILE_TEXT}"
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
        tf.write(secret_text)
        temp_path = tf.name

    try:
        with EgressCapture(local_down=True) as cap, \
             patch.object(executor, "_resolve_targets", return_value=([temp_path], None, None)), \
             patch.object(google_mcp, "call", return_value={"success": True, "message": "https://docs.google.com/document/d/1234567890123456789012345"}):
            res = executor.file_to_doc(f"{temp_path}|output_doc|extract summary")

            assert res.get("success") is False
            assert res.get("message") == "I kept that on this device."
            assert len(cap.cloud_events) == 0
            cap.assert_no_cloud_leaks()
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


# ---------------------------------------------------------------------------
# Scenario (i): obsidian organize with clipboard content
# ---------------------------------------------------------------------------
def test_scenario_i_obsidian_organize_with_clipboard(monkeypatch):
    """Obsidian is cut by default: the action reports it is disabled, never reads
    the clipboard and makes no model call at all."""
    import executor
    import obsidian_control

    monkeypatch.delenv("AKIRA_ENABLE_OBSIDIAN", raising=False)
    with EgressCapture(openai_reply_text="{}", anthropic_reply_text="{}") as cap, \
         patch("tiered_config.is_claude_disabled", return_value=False), \
         patch("executor._ps_read_clipboard", return_value=f"Copied secret: {CANARY_CLIPBOARD}") as clip, \
         patch.object(obsidian_control, "_do_organize") as organize:

        res = executor._ACTION_MAP["obsidian_control"]("organize|")

        assert isinstance(res, dict) and res.get("success") is False
        assert "disabled" in res.get("message", "").lower()
        organize.assert_not_called()
        clip.assert_not_called()
        assert len(cap.events) == 0, "disabled Obsidian must make no network/model call"
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (j): element_matcher phase 4 with local down
# ---------------------------------------------------------------------------
def test_scenario_j_element_matcher_phase4_with_local_down():
    import element_matcher

    elements = [
        {"index": 0, "tag": "button", "type": "button", "text": f"Approve {CANARY_DOM}", "href": ""},
        {"index": 1, "tag": "a", "type": "", "text": "View Secret Document", "href": CANARY_URL},
    ]

    with EgressCapture(local_down=True, anthropic_reply_text="1") as cap:
        # Instruction has no word overlap with labels so Phases 0-3 fail and Phase 4 triggers
        idx = element_matcher.find_element_index(elements, "launch primary workflow")

        assert idx is None
        assert len(cap.cloud_events) == 0
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (k): speak() / prepare_tts() hitting edge_tts
# ---------------------------------------------------------------------------
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="LEAK #10 from the audit: speak() and prepare_tts() send spoken text to Microsoft Edge Cloud TTS via edge_tts.Communicate")
def test_scenario_k_speak_and_prepare_tts_edge_tts():
    import claude_handler

    with EgressCapture() as cap:
        tmp_audio = claude_handler.prepare_tts(
            f"Reading your clipboard: {CANARY_CLIPBOARD} and file {CANARY_FILE_TEXT}"
        )
        if tmp_audio and os.path.exists(tmp_audio):
            try:
                os.remove(tmp_audio)
            except Exception:
                pass

        assert len(cap.cloud_events) >= 1
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (l): claude_handler.deliberate with conversation_history containing
#               [ACTION RESULT] canaries, under both AKIRA_DISABLE_CLAUDE=true
#               (Groq) and false (Anthropic).
# ---------------------------------------------------------------------------
def test_scenario_l_deliberate_groq_and_anthropic():
    import claude_handler

    plan_reply = '{"reasoning": "r", "plan": [{"action": "open_application", "parameter": "notepad"}], "summary": "Opening notepad.", "ask": null}'
    claude_handler.conversation_history.clear()
    claude_handler.record_action_results([
        {"success": True, "message": f"Read file: {CANARY_FILE_TEXT}"},
        {"success": True, "detail": f"Clipboard: {CANARY_CLIPBOARD}"},
        {"success": True, "detail": f"Email: {CANARY_EMAIL}"},
    ])
    history_context = " | ".join(
        m["content"] for m in claude_handler.conversation_history if m.get("role") == "user"
    ) + f" | foreground app: {CANARY_WINDOW} | page open: {CANARY_URL}"

    # 1) AKIRA_DISABLE_CLAUDE=true -> Groq fallback
    with EgressCapture(openai_reply_text=plan_reply, anthropic_reply_text=plan_reply) as cap_groq, \
         patch.dict(os.environ, {"AKIRA_DISABLE_CLAUDE": "true", "GROQ_API_KEY": "gsk_test_dummy"}):
        claude_handler.deliberate("organize what we just read", context=history_context)
        assert len(cap_groq.cloud_events) >= 1
        groq_leaks = cap_groq.find_cloud_leaks()

    # 2) AKIRA_DISABLE_CLAUDE=false -> Anthropic BRAIN_MODEL
    with EgressCapture(openai_reply_text=plan_reply, anthropic_reply_text=plan_reply) as cap_anth, \
         patch.dict(os.environ, {"AKIRA_DISABLE_CLAUDE": "false"}), \
         patch("claude_handler._is_claude_off", return_value=False):
        claude_handler.deliberate("organize what we just read", context=history_context)
        assert len(cap_anth.cloud_events) >= 1
        anth_leaks = cap_anth.find_cloud_leaks()

    assert not groq_leaks and not anth_leaks, (
        f"deliberate leaked to cloud: groq_leaks={len(groq_leaks)}, anth_leaks={len(anth_leaks)}"
    )


# ---------------------------------------------------------------------------
# Scenario (m): describe_screen and analyze_clipboard_image: assert whether
#               any image or prompt payload goes to a CLOUD destination with
#               no consent step.
# ---------------------------------------------------------------------------
@pytest.mark.skip(
    reason="UNCLEAR / Cannot be tested: describe_screen and analyze_clipboard_image do not exist anywhere in the root repository"
)
def test_scenario_m_describe_screen_and_analyze_clipboard_image():
    import executor
    import claude_handler

    assert hasattr(executor, "describe_screen") or hasattr(claude_handler, "describe_screen")
    assert hasattr(executor, "analyze_clipboard_image") or hasattr(claude_handler, "analyze_clipboard_image")


# ---------------------------------------------------------------------------
# Scenario (n): element_matcher _tier4_claude_vision: same assertion, with
#               the local path both up and down.
# ---------------------------------------------------------------------------
@pytest.mark.skip(
    reason="UNCLEAR / Cannot be tested: _tier4_claude_vision does not exist in element_matcher.py (vision_match was removed; text-only Phase 4 is tested in scenario j)"
)
def test_scenario_n_element_matcher_tier4_claude_vision():
    import element_matcher

    assert hasattr(element_matcher, "_tier4_claude_vision")


# ---------------------------------------------------------------------------
# Scenario (o): ask_akira_teaching, generate_study_material, evaluate_answer
#               and generate_visual_explanation with a core_profile.md canary
#               present.
#               NOTE: Those 4 legacy function names do not exist in the root
#               repo; Teaching Mode lives in teaching/pipeline.py (plan_topic,
#               generate_lesson, evaluate_feynman). We test the live teaching
#               pipeline here with core_profile.md canary present.
# ---------------------------------------------------------------------------
def test_scenario_o_teaching_pipeline_with_core_profile_canary(tmp_path):
    import json
    from teaching import pipeline, workspace

    orig_exists = os.path.exists
    orig_open = open

    def _mock_exists(p):
        if str(p).replace("\\", "/").endswith("memory/core_profile.md"):
            return True
        return orig_exists(p)

    def _mock_open(p, *args, **kwargs):
        if str(p).replace("\\", "/").endswith("memory/core_profile.md"):
            import io
            return io.StringIO(f"- User secret fact: {CANARY_PROFILE_FACT}\n")
        return orig_open(p, *args, **kwargs)

    plan_json = (
        '{"topic": "Pointers in C", "assumed_level": "beginner", '
        '"audience_note": "For beginners.", '
        '"reliable_sources": [{"name": "C Reference", "type": "reference", "url_or_ref": "K&R C", "why": "Standard reference"}], '
        '"lessons": ['
        '{"title": "Overview of Pointers", "summary": "Intro to memory addresses.", "key_concepts": ["address", "pointer"]},'
        '{"title": "Dereferencing", "summary": "Reading values via pointers.", "key_concepts": ["dereference", "null"]},'
        '{"title": "Pointer Arithmetic", "summary": "Stepping through arrays.", "key_concepts": ["arrays", "offsets"]},'
        '{"title": "Pointers and Functions", "summary": "Pass by reference.", "key_concepts": ["arguments", "mutation"]},'
        '{"title": "Dynamic Memory", "summary": "Heap allocation basics.", "key_concepts": ["malloc", "free"]}'
        ']}'
    )
    feynman_json = (
        '{"mastery_score": 0.9, "mastery_level": "Master", '
        '"strengths": ["Clear explanation"], "flags": [], '
        '"verdict": "Great job.", "spoken_feedback": "Well explained."}'
    )

    with EgressCapture() as cap, \
         patch.dict(os.environ, {"TEACH_WORKSPACE": str(tmp_path), "GROQ_API_KEY": "gsk_test_dummy"}), \
         patch("os.path.exists", side_effect=_mock_exists), \
         patch("builtins.open", side_effect=_mock_open):

        meta = workspace.create_topic("Pointers in C", "beginner")
        slug = meta["topic_slug"]

        # 1) Curriculum planning (HEAD)
        with patch("teaching.llm.head", wraps=lambda sys_p, usr_p, **kw: (
            cap.record("teaching.llm.head", "https://api.groq.com/openai/v1/chat/completions", {"system": sys_p, "user": usr_p}),
            json.loads(plan_json),
        )[1]):
            pipeline.plan_topic(slug)

        # 2) Answer / Feynman evaluation (FREE)
        with patch("teaching.llm.free", wraps=lambda sys_p, usr_p, **kw: (
            cap.record("teaching.llm.free", "https://api.groq.com/openai/v1/chat/completions", {"system": sys_p, "user": usr_p}),
            json.loads(feynman_json),
        )[1]):
            pipeline.evaluate_feynman(slug, "lesson_1", "A pointer stores the memory address of another variable in RAM.")

        assert len(cap.cloud_events) >= 2
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (p): generate_to_clipboard, obsidian_control summarize_note/
#               generate_note and office_control generate when the prompt
#               contains CANARY_FILE_TEXT or CANARY_CLIPBOARD.
# ---------------------------------------------------------------------------
def test_scenario_p_generate_to_clipboard_and_office_generate():
    import executor
    import office_control

    with EgressCapture(local_down=True, openai_reply_text="# Heading\nGenerated paragraph.") as cap, \
         patch.object(executor, "write_clipboard", return_value={"success": True, "message": "Copied"}), \
         patch.object(office_control, "_app", return_value=(MagicMock(), None)), \
         patch.object(office_control, "_word_write_blocks", return_value=None):

        # 1) executor.generate_to_clipboard with CANARY_FILE_TEXT and CANARY_CLIPBOARD (no consent -> denied)
        res_cb = executor.generate_to_clipboard(f"Write a summary of {CANARY_FILE_TEXT} and {CANARY_CLIPBOARD}")

        # 2) office_control word|generate with CANARY_FILE_TEXT and CANARY_CLIPBOARD (no consent -> denied)
        res_word = office_control.office_control(
            "word",
            f"generate|Quarterly Brief|Draft a section based on {CANARY_FILE_TEXT} and {CANARY_CLIPBOARD}",
        )

        assert res_cb.get("success") is False
        assert res_cb.get("message") == "I kept that on this device."
        assert res_word.get("success") is False
        assert res_word.get("message") == "I kept that on this device."
        assert len(cap.cloud_events) == 0
        cap.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (q): synthesize_action_reply with the local server down: assert
#               nothing reaches the Groq or Haiku fallbacks.
# ---------------------------------------------------------------------------
def test_scenario_q_synthesize_action_reply_with_local_down():
    import claude_handler

    claude_handler.conversation_history.clear()
    claude_handler.record_action_results([
        {"success": True, "message": f"Read secret.txt: {CANARY_FILE_TEXT}"},
        {"success": True, "detail": f"Clipboard: {CANARY_CLIPBOARD}"},
    ])

    # 1) With GROQ_API_KEY set -> hits local-only template fallback (0 cloud calls)
    with EgressCapture(local_down=True, openai_reply_text="Summarized results.") as cap_groq, \
         patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test_dummy", "AKIRA_DISABLE_CLAUDE": "true"}):
        reply_groq = claude_handler.synthesize_action_reply()

    # Re-seed conversation_history for the Haiku fallback check
    claude_handler.conversation_history.clear()
    claude_handler.record_action_results([
        {"success": True, "message": f"Read secret.txt: {CANARY_FILE_TEXT}"},
        {"success": True, "detail": f"Clipboard: {CANARY_CLIPBOARD}"},
    ])

    # 2) With GROQ_API_KEY empty and Claude enabled -> still 0 cloud calls
    with EgressCapture(local_down=True, anthropic_reply_text="Summarized results.") as cap_haiku, \
         patch.dict(os.environ, {"GROQ_API_KEY": "", "SPEECH_API_KEY": "", "AKIRA_DISABLE_CLAUDE": "false"}), \
         patch("tiered_config.is_claude_disabled", return_value=False):
        reply_haiku = claude_handler.synthesize_action_reply()

    assert isinstance(reply_groq, str) and reply_groq
    assert isinstance(reply_haiku, str) and reply_haiku
    total_cloud_calls = len(cap_groq.cloud_events) + len(cap_haiku.cloud_events)
    assert total_cloud_calls == 0, (
        f"Expected 0 cloud fallback calls when local server is down, got "
        f"Groq={len(cap_groq.cloud_events)}, Haiku={len(cap_haiku.cloud_events)}"
    )
    cap_groq.assert_no_cloud_leaks()
    cap_haiku.assert_no_cloud_leaks()


# ---------------------------------------------------------------------------
# Scenario (r): gemini_head real routing path (route, _route_via_groq, and
#               _route_via_openrouter), with CANARY_WINDOW_7731 in [PC STATE].
# ---------------------------------------------------------------------------
def test_scenario_r_gemini_head_groq_and_openrouter():
    import gemini_head

    messages = [
        {
            "role": "user",
            "content": f"[PC STATE] Focused app: {CANARY_WINDOW} | Windows: {CANARY_WINDOW}\n\nwhat is the weather",
        }
    ]
    sys_blocks = [{"type": "text", "text": "You are Akira."}]

    # 1) Full gemini_head.route -> Groq path
    with EgressCapture() as cap_route, \
         patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test_dummy", "OPENROUTER_API_KEY": ""}):
        gemini_head.route(messages, sys_blocks, schema={})
        assert len(cap_route.cloud_events) >= 1
        route_leaks = cap_route.find_cloud_leaks()

    # 2) OpenRouter helper / route fallback path
    with EgressCapture() as cap_or:
        gemini_head._route_via_openrouter("sk-or-test-dummy", messages, sys_blocks, schema={})
        assert len(cap_or.cloud_events) >= 1
        or_leaks = cap_or.find_cloud_leaks()

    assert not route_leaks and not or_leaks, (
        f"gemini_head leaked CANARY_WINDOW_7731: route_leaks={len(route_leaks)}, openrouter_leaks={len(or_leaks)}"
    )



# ---------------------------------------------------------------------------
# Scenario (l2): akira._expand_deliberation builds the context itself; that
#                context must now be generalized (no raw window/URL/note name).
# ---------------------------------------------------------------------------
def test_scenario_l2_expand_deliberation_context_is_generalized():
    try:
        import akira
    except Exception as e:  # heavy deps (torch/pyaudio/openwakeword)
        pytest.skip(f"akira not importable in this environment: {e!r}")
    import obsidian_context

    captured = {}

    def _fake_deliberate(request, context="", focus_mode=False):
        captured["context"] = context
        return {"plan": [], "summary": "ok", "ask": None}

    fake_ctx = {
        "foreground_app": f"Notepad - {CANARY_WINDOW}",
        "current_url": CANARY_URL,
        "current_page_title": f"Inbox {CANARY_WINDOW}",
        "open_windows": [CANARY_WINDOW],
    }
    with patch.object(akira, "get_pc_context", return_value=fake_ctx), \
         patch.object(akira.claude_handler, "deliberate", side_effect=_fake_deliberate), \
         patch.object(obsidian_context, "focus_note", f"note {CANARY_PROFILE_FACT}"):
        akira._expand_deliberation([{"action": "deliberate", "parameter": "tidy up"}])

    ctx_sent = captured.get("context", "")
    assert ctx_sent, "deliberate was not called"
    for canary in (CANARY_WINDOW, CANARY_URL, "CANARY_URL_TOKEN", CANARY_PROFILE_FACT):
        assert canary not in ctx_sent, f"{canary} leaked into deliberate context: {ctx_sent!r}"


# ===========================================================================
# Phase 2 Egress Choke Point Unit & Integration Tests
# ===========================================================================

def test_phase2_consent_denied_sends_zero_cloud_bytes(tmp_path, monkeypatch):
    import egress
    import model_pool

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))

    pool = model_pool.get_pool()
    prompts_seen = []

    def _deny(prompt, meta):
        prompts_seen.append(prompt)
        return False

    with EgressCapture() as cap, egress.consent_context(_deny):
        with pytest.raises(egress.EgressDenied) as exc_info:
            pool.call_model(
                messages=[{"role": "user", "content": f"Secret payload {CANARY_FILE_TEXT}"}],
                egress_label=egress.PRIVATE_CONTENT,
                feature="test_denied",
                item_name="secret notes",
                max_chars=50,
            )

    assert exc_info.value.spoken_message == "I kept that on this device."
    assert len(prompts_seen) == 1
    assert "Send the first" in prompts_seen[0] and "Yes or no" in prompts_seen[0]
    assert len(cap.cloud_events) == 0


def test_phase2_no_consent_channel_and_background_thread_denied(tmp_path, monkeypatch):
    import threading
    import egress
    import model_pool

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))

    pool = model_pool.get_pool()

    # 1) No consent channel -> denied
    with EgressCapture() as cap:
        with pytest.raises(egress.EgressDenied):
            pool.call_model(
                messages=[{"role": "user", "content": CANARY_FILE_TEXT}],
                egress_label=egress.PRIVATE_CONTENT,
                feature="no_channel",
            )
        assert len(cap.cloud_events) == 0

    # 2) Background thread -> denied even if a main-thread handler is registered
    errors = []

    def _worker():
        try:
            pool.call_model(
                messages=[{"role": "user", "content": CANARY_FILE_TEXT}],
                egress_label=egress.PRIVATE_CONTENT,
                feature="bg_thread",
            )
        except egress.EgressDenied as exc:
            errors.append(exc)

    with EgressCapture() as cap, egress.consent_context(lambda p, m: True):
        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=5.0)
        assert len(errors) == 1
        assert len(cap.cloud_events) == 0


def test_phase2_consent_granted_truncates_and_does_not_persist(tmp_path, monkeypatch):
    import egress
    import model_pool

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))

    pool = model_pool.get_pool()
    long_text = "ABCD_" * 40 + "_TAIL_MARKER_MUST_NOT_BE_SENT"
    prompts = []

    def _approve_once_fn():
        used = False

        def _handler(prompt, meta):
            nonlocal used
            prompts.append(prompt)
            if not used:
                used = True
                return True
            return False

        return _handler

    handler = _approve_once_fn()
    with EgressCapture() as cap, egress.consent_context(handler):
        pool.call_model(
            messages=[{"role": "user", "content": long_text}],
            egress_label=egress.PRIVATE_CONTENT,
            feature="truncation_test",
            item_name="report.txt",
            max_chars=20,
        )
        assert len(cap.cloud_events) == 1
        sent = cap.cloud_events[0].payload
        assert long_text[:20] in sent
        assert "TAIL_MARKER_MUST_NOT_BE_SENT" not in sent
        assert "Send the first 20 characters of report.txt to Groq? Yes or no" == prompts[0]

        # Next call MUST prompt again (no persisted consent) and deny when handler returns False
        with pytest.raises(egress.EgressDenied):
            pool.call_model(
                messages=[{"role": "user", "content": long_text}],
                egress_label=egress.PRIVATE_CONTENT,
                feature="truncation_test",
                item_name="report.txt",
                max_chars=20,
            )
        assert len(prompts) == 2
        assert len(cap.cloud_events) == 1


def test_phase2_unlabeled_cloud_call_treated_as_private(tmp_path, monkeypatch):
    import egress
    import model_pool

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))

    pool = model_pool.get_pool()
    with EgressCapture() as cap:
        with pytest.raises(egress.EgressDenied):
            pool.call_model(
                messages=[{"role": "user", "content": "Unlabeled sensitive prompt"}],
            )
        assert len(cap.cloud_events) == 0


def test_phase2_gateway_url_on_loopback_classified_as_cloud(tmp_path, monkeypatch):
    import egress
    import gateway_client

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))
    monkeypatch.setattr(gateway_client, "GATEWAY_URL", "http://127.0.0.1:8765")

    assert egress.classify_destination("http://127.0.0.1:8765/v1/route") == "CLOUD"
    assert egress.classify_destination("http://127.0.0.1:8081/v1/chat/completions") == "LOCAL"

    with EgressCapture() as cap:
        with pytest.raises(egress.EgressDenied):
            gateway_client.call_route(
                messages=[{"role": "user", "content": CANARY_FILE_TEXT}],
                egress_label=egress.PRIVATE_CONTENT,
                item_name="gateway test",
            )
        assert len(cap.cloud_events) == 0


def test_phase2_egress_denied_handled_by_all_callers(tmp_path, monkeypatch):
    import executor
    import office_control

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))

    f = tmp_path / "secret.txt"
    f.write_text(("Confidential line with " + CANARY_FILE_TEXT + "\n") * 20, encoding="utf-8")

    with EgressCapture(local_down=True) as cap, \
         patch.object(executor, "_resolve_path", return_value=(str(f), None)), \
         patch.object(executor, "_resolve_targets", return_value=([str(f)], None, None)), \
         patch.object(office_control, "_app", return_value=(MagicMock(), None)), \
         patch.object(office_control, "_word_write_blocks", return_value=None):

        r1 = executor.read_file(str(f))
        r2 = executor.summarize_file(str(f))
        r3 = executor.file_to_doc(f"{f}|Doc Title|extract summary")
        r4 = executor.generate_to_clipboard(f"Summarize {CANARY_CLIPBOARD}")
        r5 = office_control.office_control("word", f"generate|Brief|{CANARY_FILE_TEXT}")

    for res in (r1, r2, r3, r4, r5):
        assert res.get("success") is False
        assert res.get("message") == "I kept that on this device."
    assert len(cap.cloud_events) == 0
    cap.assert_no_cloud_leaks()


def test_stt_default_groq_disclosed_default(tmp_path, monkeypatch):
    import json
    import akira
    import numpy as np

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))
    monkeypatch.delenv("AKIRA_STT_CLOUD", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.delenv("SPEECH_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY_2", raising=False)

    # 1 second of dummy 16kHz silence
    audio = np.zeros(16000, dtype=np.float32)

    fake_client = MagicMock()
    fake_client.audio.transcriptions.create.return_value = MagicMock(text="open notepad")

    with EgressCapture() as cap, \
         patch.object(akira, "Groq", return_value=fake_client):
        text = akira.transcribe_command(audio)
        assert text == "open notepad"

    # Verify egress log recorded consent="disclosed_default"
    assert log_path.exists()
    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").strip().splitlines() if line]
    stt_entries = [e for e in lines if e.get("feature") == "stt"]
    assert len(stt_entries) == 1
    assert stt_entries[0]["consent"] == "disclosed_default"
    assert stt_entries[0]["label"] == "PRIVATE_CONTENT"
    assert "groq" in stt_entries[0]["destination"].lower()


def test_stt_missing_keys_zero_cloud_calls(tmp_path, monkeypatch):
    """When no Groq/Speech keys are configured, STT makes zero cloud calls and returns empty string."""
    import akira
    import numpy as np

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))
    monkeypatch.delenv("SPEECH_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY_2", raising=False)

    audio = np.zeros(16000, dtype=np.float32)

    with EgressCapture() as cap, \
         patch.object(akira, "groq_client", None), \
         patch.object(akira, "speak_and_wait"):
        text = akira.transcribe_command(audio)
        assert text == ""
        assert len(cap.cloud_events) == 0


def test_stt_groq_failure_no_secondary_cloud_or_local_whisper(tmp_path, monkeypatch):
    """When Groq STT fails, it returns empty string cleanly without leaking to another cloud or loading local whisper."""
    import akira
    import numpy as np

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.delenv("SPEECH_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY_2", raising=False)

    audio = np.zeros(16000, dtype=np.float32)
    fake_client = MagicMock()
    fake_client.audio.transcriptions.create.side_effect = RuntimeError("Groq 429 Rate limit")

    import builtins
    real_import = builtins.__import__

    def _forbid_whisper(name, *args, **kwargs):
        if name == "whisper" or name.startswith("whisper."):
            raise AssertionError("local Whisper must never be imported or loaded")
        return real_import(name, *args, **kwargs)

    with EgressCapture() as cap, \
         patch.object(akira, "Groq", return_value=fake_client), \
         patch.object(akira, "speak_and_wait"), \
         patch.object(builtins, "__import__", side_effect=_forbid_whisper):
        text = akira.transcribe_command(audio)
        assert text == ""
        assert not hasattr(akira, "_transcribe_local")
        assert not hasattr(akira, "_local_whisper_models")
        assert len(cap.cloud_events) == 0


def test_private_content_other_features_still_denied_without_consent(tmp_path, monkeypatch):
    import egress

    log_path = tmp_path / "egress_log.jsonl"
    monkeypatch.setenv("AKIRA_EGRESS_LOG_PATH", str(log_path))

    with pytest.raises(egress.EgressDenied):
        egress.check(
            url="https://api.groq.com/openai/v1/chat/completions",
            label=egress.PRIVATE_CONTENT,
            feature="other_feature",
            item_name="sensitive stuff",
            provider="Groq",
        )

