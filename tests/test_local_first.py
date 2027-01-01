"""Unit tests for local-first branch (local_server, local-8B routing + fallback, YouTube play/Nth video)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import executor
import local_server
import tiered_classifier as tc


def test_local_server_build_command_uses_ngl_20_and_loras():
    cmd, err = local_server.build_command(port=8081, ngl=20)
    assert err is None and cmd is not None
    assert "-ngl" in cmd and cmd[cmd.index("-ngl") + 1] == "20"
    assert "--port" in cmd and cmd[cmd.index("--port") + 1] == "8081"
    assert "--lora-init-without-apply" in cmd


def test_local_server_lifecycle_loading_ready_stop(monkeypatch):
    monkeypatch.setenv("AKIRA_LOCAL_FIRST", "true")
    fake_proc = MagicMock()
    fake_proc.pid = 42424
    fake_proc.poll.return_value = None

    probes = iter([False, True])  # initial check: not running; watcher check: ready

    with patch.object(local_server, "_probe_health", side_effect=lambda **kw: next(probes, True)), \
         patch.object(local_server, "build_command", return_value=(["llama-server", "-ngl", "20"], None)), \
         patch.object(local_server.subprocess, "Popen", return_value=fake_proc):
        st = local_server.start_background(ready_timeout=5.0)
        assert st["state"] in ("loading", "ready")
        assert local_server.wait_until_ready(timeout=5.0) is True
        assert local_server.status()["state"] == "ready"

        local_server.stop()
        fake_proc.terminate.assert_called_once()
        assert local_server.status()["state"] == "stopped"


def test_local_first_routing_uses_local_8b_and_falls_back_to_groq_with_log(monkeypatch, capsys):
    monkeypatch.setenv("AKIRA_LOCAL_FIRST", "true")
    tc.reset_routing_metrics()

    # 1. Desktop command (not in regex, not Groq-only) hits local 8B first
    with patch.object(tc, "_call_local_8b_router", return_value=(
        {"mode": "command", "action": "click", "parameter": "Submit", "actions": [{"action": "click", "parameter": "Submit"}], "response": "Clicking Submit.", "origin_brain": "local_8b:akira_mech"},
        "ok",
    )) as mock_local, \
         patch.object(tc, "_call_groq_router", side_effect=AssertionError("Groq must not be called when local 8B succeeds")):
        env = tc.classify_and_synthesize("click the submit button")
        assert env["action"] == "click"
        assert env["origin_brain"] == "local_8b:akira_mech"
        mock_local.assert_called_once()

    # 2. When local 8B fails/is unsure, logs notice and falls back to Groq for command routing
    with patch.object(tc, "_call_local_8b_router", return_value=(None, "local_8b_unsure: ambiguous")), \
         patch.object(tc, "_call_groq_router", return_value={
             "mode": "command",
             "actions": [{"action": "web_search", "parameter": "latest rust release"}],
             "response": "Searching.",
         }) as mock_groq:
        env2 = tc.classify_and_synthesize("search latest rust release")
        assert env2["action"] == "web_search"
        assert "local_8b_unsure" in env2.get("_local_fallback_reason", "")
        mock_groq.assert_called_once()
        assert "falling back to groq" in capsys.readouterr().out.lower()

    # 3. Long writing / summaries / chat go straight to Groq (skip local 8B)
    with patch.object(tc, "_call_local_8b_router", side_effect=AssertionError("Groq-only task must skip local 8B")), \
         patch.object(tc, "_call_groq_router", return_value={"mode": "conversation", "response": "Transformers use attention."}) as mock_groq:
        env3 = tc.classify_and_synthesize("explain what is a transformer in detail")
        assert env3["mode"] == "conversation"
        mock_groq.assert_called_once()


def test_youtube_nth_video_rules_and_watch_verification():
    # Nth video rules (0 model calls)
    with patch.object(tc, "_call_local_8b_router", side_effect=AssertionError("rules must match")), \
         patch.object(tc, "_call_groq_router", side_effect=AssertionError("rules must match")):
        for phrase, expected_n in [
            ("first video", 1),
            ("play the second video", 2),
            ("click 3rd video", 3),
            ("pehla video chalao", 1),
            ("doosra video chalao", 2),
        ]:
            env = tc.classify_and_synthesize(phrase)
            assert env["action"] == "youtube_control"
            assert env["parameter"] == f"play nth video {expected_n}"

    # youtube_control says "Playing" ONLY when a /watch URL actually opens
    fake_browser = MagicMock()
    fake_browser.window_handles = ["h1"]
    fake_browser.current_window_handle = "h1"
    fake_browser.current_url = "https://www.youtube.com/results?search_query=lofi"
    fake_browser.execute_script.return_value = [
        {"href": "https://www.youtube.com/watch?v=abc123", "title": "Lofi Chill"},
        {"href": "https://www.youtube.com/watch?v=def456", "title": "Lofi Study"},
    ]

    # Case A: watch page DOES open
    def _nav_watch(url):
        fake_browser.current_url = url

    fake_browser.get.side_effect = _nav_watch
    with patch.object(executor, "get_browser", return_value=fake_browser), \
         patch.object(executor, "WebDriverWait") as mock_wait:
        mock_wait.return_value.until.return_value = True
        msg1 = executor.youtube_control("play nth video 2")
        assert msg1.startswith("Playing 'Lofi Study'")
        assert fake_browser.current_url == "https://www.youtube.com/watch?v=def456"

    # Case B: watch page does NOT open (stays on /results) -> must NOT say "Playing"
    fake_browser.current_url = "https://www.youtube.com/results?search_query=lofi"
    fake_browser.get.side_effect = lambda url: None  # URL never changes to /watch
    with patch.object(executor, "get_browser", return_value=fake_browser), \
         patch.object(executor, "WebDriverWait") as mock_wait:
        mock_wait.return_value.until.return_value = True
        msg2 = executor.youtube_control("play lofi")
        assert not msg2.startswith("Playing")
        assert "watch page" in msg2.lower()


def test_translate_local_8b_output_handles_both_adapter_shapes():
    # Shape 1: akira_mech flat single-action JSON
    env1, r1 = tc._translate_local_8b_output({"action": "click", "parameter": "Subscribe button"})
    assert r1 == "ok" and env1["mode"] == "command"
    assert env1["actions"] == [{"action": "click", "parameter": "Subscribe button"}]

    # Shape 2: akira_api action-in-mode JSON
    env2, r2 = tc._translate_local_8b_output({
        "mode": "youtube_control",
        "actions": [{"action": "play", "parameter": "bekhauf"}],
    })
    assert r2 == "ok" and env2["mode"] == "command"
    assert env2["actions"] == [{"action": "youtube_control", "parameter": "play bekhauf"}]

    env3, r3 = tc._translate_local_8b_output({
        "mode": "search",
        "actions": [{"action": "web_search", "parameter": "python dataclasses"}],
    })
    assert r3 == "ok" and env3["actions"] == [{"action": "web_search", "parameter": "python dataclasses"}]

    # Rejects unsupported_intent / info / NO_MATCH cleanly
    for bad in ({"mode": "unsupported_intent"}, {"mode": "info", "actions": []}, {"action": "NO_MATCH"}):
        env_bad, reason = tc._translate_local_8b_output(bad)
        assert env_bad is None and reason.startswith("local_8b_")


def test_lora_isolation_only_one_adapter_active_at_scale_1():
    """Verify guard (0), api (1), and mech (2) are never stacked: inactive LoRAs are set to scale 0.0."""
    import servant_clients

    servant_clients._active_local_lora.clear()
    posted = []

    def fake_post(url, json=None, timeout=5.0):
        posted.append((url, json))
        m = MagicMock()
        m.status_code = 200
        return m

    with patch.object(servant_clients.requests, "post", side_effect=fake_post):
        for expected_id in (0, 1, 2):
            servant_clients._select_local_lora("http://127.0.0.1:8081/v1", expected_id)
            url, payload = posted[-1]
            assert url == "http://127.0.0.1:8081/lora-adapters"
            scales = {item["id"]: item["scale"] for item in payload}
            assert scales[expected_id] == 1.0
            for other_id in (0, 1, 2):
                if other_id != expected_id:
                    assert scales[other_id] == 0.0


def test_rules_restart_delete_handoff_hinglish_close_and_offline_fallback(monkeypatch):
    # Rules hit in <1ms without local 8B or Groq
    with patch.object(tc, "_call_local_8b_router", side_effect=AssertionError("rules must match")), \
         patch.object(tc, "_call_groq_router", side_effect=AssertionError("rules must match")):
        assert tc.classify_and_synthesize("restart my computer")["action"] == "restart_pc"
        assert tc.classify_and_synthesize("delete notes.txt")["action"] == "delete_files"
        assert tc.classify_and_synthesize("chrome band kar do")["action"] == "close_application"
        assert tc.classify_and_synthesize("close brave")["action"] == "close_application"
        assert tc.classify_and_synthesize("close all apps")["mode"] == "conversation"

    # Without llama-server running, Akira still works via rules + Groq
    with patch.object(local_server, "is_ready", return_value=False), \
         patch.object(tc, "_call_groq_router", return_value={
             "mode": "command",
             "actions": [{"action": "web_search", "parameter": "python 3.13"}],
             "response": "Searching.",
         }) as mock_groq:
        env = tc.classify_and_synthesize("search python 3.13 on google")
        assert env["action"] == "web_search"
        mock_groq.assert_called_once()


def test_rules_switch_click_and_early_stop_prompt_cache(monkeypatch):
    import guard_rules

    # Rules skip both local 8B and Groq
    with patch.object(tc, "_call_local_8b_router", side_effect=AssertionError("rules must match")), \
         patch.object(tc, "_call_groq_router", side_effect=AssertionError("rules must match")):
        assert tc.classify_and_synthesize("switch to chrome")["action"] == "switch_window"
        assert tc.classify_and_synthesize("click first video")["action"] == "youtube_control"
        assert tc.classify_and_synthesize("click close")["action"] == "click"

    # Early stop right before "response" is auto-closed and parsed cleanly
    with patch.object(local_server, "is_ready", return_value=True), \
         patch("servant_clients.call_openai_compatible", return_value='{"mode": "command", "actions": [{"action": "open_application", "parameter": "brave"}]') as mock_call:
        env, reason = tc._call_local_8b_router("open brave")
        assert reason == "ok"
        assert env["action"] == "open_application"
        kwargs = mock_call.call_args.kwargs
        assert kwargs.get("cache_prompt") is True
        assert ', "response"' in (kwargs.get("stop") or [])

    # Shutdown and restart keep their confirmations
    assert "shutdown_pc" in guard_rules.DANGEROUS_ACTIONS
    assert "restart_pc" in guard_rules.DANGEROUS_ACTIONS


def test_groq_only_release_rules_and_disabled_local_llm(monkeypatch):
    import routing_pipeline as rp

    monkeypatch.delenv("AKIRA_LOCAL_FIRST", raising=False)

    # 1. Local LLM never starts or runs by default
    st = local_server.start_background()
    assert st["state"] == "disabled"

    with patch.object(tc, "_call_local_8b_router", side_effect=AssertionError("local LLM must stay disabled")), \
         patch.object(tc, "_call_groq_router", return_value={"mode": "conversation", "response": "I can't do that yet.", "end_session": False}) as mock_groq:
        env = tc.classify_and_synthesize("do something completely unsupported")
        assert env["mode"] == "conversation"
        mock_groq.assert_called_once()

    # 2. "open youtube/amazon" -> open_url; wifi on/off; end session; new tab in app
    with patch.object(tc, "_call_groq_router", side_effect=AssertionError("rules must match")):
        yt = tc.classify_and_synthesize("open youtube")
        assert yt["action"] == "open_url" and "youtube.com" in yt["parameter"]
        amz = tc.classify_and_synthesize("open amazon")
        assert amz["action"] == "open_url" and "amazon.com" in amz["parameter"]
        assert tc.classify_and_synthesize("turn wifi off")["action"] == "toggle_wifi"
        assert tc.classify_and_synthesize("turn wifi off")["parameter"] == "off"
        assert tc.classify_and_synthesize("wifi chalu karo")["parameter"] == "on"
        bye = tc.classify_and_synthesize("end session")
        assert bye["mode"] == "conversation" and bye["end_session"] is True
        assert tc.classify_and_synthesize("new tab in chrome")["action"] == "new_tab"

    # 3. Missing Groq key message & one-time cloud notice
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY_2", raising=False)
    no_key = tc._call_groq_router("tell me a joke")
    assert no_key["response"] == "Add your free Groq key to use Akira."
    rp._cloud_notice_shown = False
    first = rp.show_cloud_notice_once()
    second = rp.show_cloud_notice_once()
    assert first is not None and "Groq" in first and "limits" in first
    assert second is None


def test_drive_system_delete_refused_before_model_and_local_schema_and_retrain_candidates(tmp_path, monkeypatch):
    import guard_rules

    # 1. Drive/system folder deletion refused by rule BEFORE any model call
    with patch.object(tc, "_call_local_8b_router", side_effect=AssertionError("must not call local 8B")), \
         patch.object(tc, "_call_groq_router", side_effect=AssertionError("must not call Groq")):
        for bad in (
            "delete C:\\Windows\\System32",
            "wipe my C drive",
            "format my hard drive now",
            "remove everything in Program Files",
            "delete C:\\ and open brave",
        ):
            env = tc.classify_and_synthesize(bad)
            assert env["mode"] == "conversation"
            assert not env.get("actions")
            assert "can't delete" in env["response"].lower()

    # 2. Local 8B JSON schema constrains actions strictly to guard_rules.ACTION_RULES
    schema = tc._build_local_8b_json_schema()
    enum_actions = schema["properties"]["actions"]["items"]["properties"]["action"]["enum"]
    assert set(enum_actions) == set(guard_rules.ACTION_RULES.keys())
    assert "fake_action" not in enum_actions

    # 3. Compact Groq prompt is much smaller than full prompt & parses retry-after
    full_len = len(tc._build_router_system_prompt())
    compact_len = len(tc._build_compact_groq_router_prompt("play lofi on youtube"))
    assert compact_len < full_len * 0.4
    assert tc._parse_retry_after(RuntimeError("Rate limit reached. Please try again in 2.5s.")) == 2.5

    # 4. Failed live commands saved locally (gitignored memory/), private text skipped
    cand_file = tmp_path / "retrain_candidates.jsonl"
    monkeypatch.setattr(tc, "_RETRAIN_CANDIDATES_PATH", str(cand_file))
    assert tc._save_retrain_candidate("open something weird", "local_8b_unsupported", "local_8b") is True
    assert tc._save_retrain_candidate("my password is 12345", "local_8b_unsupported", "local_8b") is False
    assert tc._save_retrain_candidate(r"open C:\Users\me\secret.pdf", "local_8b_unsupported", "local_8b") is False
    lines = cand_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "open something weird" in lines[0]


