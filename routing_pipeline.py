"""routing_pipeline.py — the ONE routing pipeline shared by voice (akira.py) and text_mode.py.

    utterance
      1. local rules      (tiered_classifier fast path, 0 tokens, <1 ms)
      2. Groq router      (anything the rules don't cover)
      3. Groq free brain  (conversation / escalations)
      4. Claude           ONLY if explicitly enabled (AKIRA_DISABLE_CLAUDE=false);
                          otherwise an honest "Claude is off" reply.

Why this module exists: text_mode used to call claude_handler.ask_akira()
directly, whose Claude kill-switch answers instantly ("needs Claude, which is
temporarily turned off") BEFORE any rule or Groq call. Voice (akira.py) went
through the tiered classifier first, so the two entry points disagreed.

This module only produces the envelope. Every safety gate (action_guard,
guard_action_envelope, guard_rules, action_router.run_guarded, real user
confirmation) still runs in the callers, unchanged.
"""

from __future__ import annotations

import os
from typing import Any, Callable


def build_delta_context(
    session_id: str | None,
    turn_index: int = 1,
    *,
    get_pc_context_fn: Callable | None = None,
    get_all_tabs_fn: Callable | None = None,
    get_note_fn: Callable | None = None,
) -> str | None:
    """Sanitised environment context for the router. Never raises; None on failure."""
    try:
        import session_context_cache

        if get_pc_context_fn is None or get_all_tabs_fn is None:
            import executor
            get_pc_context_fn = get_pc_context_fn or executor.get_pc_context
            get_all_tabs_fn = get_all_tabs_fn or executor.get_all_tabs
        cache = session_context_cache.get_cache()
        return cache.get_context_for_turn(
            session_id=session_id or "default_session",
            turn_index=turn_index,
            get_pc_context_fn=get_pc_context_fn,
            get_all_tabs_fn=get_all_tabs_fn,
            get_note_fn=get_note_fn,
        )
    except Exception as e:  # noqa: BLE001 - context is best-effort
        print(f"[tiered_routing] Environment context error: {e!r}")
        return None


def claude_fallback(text: str, session_id: str | None = None) -> dict:
    """Last resort. Honours the Claude kill-switch; never calls Claude when disabled."""
    try:
        from tiered_config import is_claude_disabled, CLAUDE_DISABLED_MESSAGE
        if is_claude_disabled():
            print("[routing] Claude API disabled via AKIRA_DISABLE_CLAUDE")
            return {
                "mode": "conversation",
                "response": CLAUDE_DISABLED_MESSAGE,
                "end_session": False,
            }
    except Exception:  # noqa: BLE001
        pass

    try:
        import claude_handler
        import llm_json

        raw = claude_handler.ask_akira(text, skip_context=True, session_id=session_id)
        if not (raw or "").strip():
            return {"mode": "conversation",
                    "response": "Having trouble connecting right now.", "end_session": False}
        response, info = llm_json.parse(raw)
        if response is None:
            print(f"[routing] unparseable reply: {raw[:400]!r}")
            return {"mode": "conversation",
                    "response": "Something went wrong on my end. Say that again.",
                    "end_session": False}
        if info["truncated"]:
            print("[routing] reply was truncated mid-string — refusing to execute the actions in it")
            return {"mode": "conversation",
                    "response": "That answer came back cut off, so I didn't run it. "
                                "If you want long content written, ask me to generate "
                                "it and I'll write it properly.",
                    "end_session": False}
        response.setdefault("origin_brain", "claude")
        return response
    except Exception as e:  # noqa: BLE001
        print(f"[routing] unexpected error: {e!r}")
        return {"mode": "conversation",
                "response": "Something went wrong. Try again.", "end_session": False}


def route_utterance(
    text: str,
    *,
    raw_text: str | None = None,
    session_id: str | None = None,
    delta_context: str | None = None,
) -> dict[str, Any]:
    """Turn one utterance into an action/conversation envelope (dict). Never raises.

    `raw_text` is the user's words before any session context was prepended; the
    rules and Groq see that. `text` is what the Claude fallback is given.
    """
    utter = raw_text or text
    routing_mode = (os.environ.get("AKIRA_ROUTING_MODE") or "tiered").strip().lower()

    if routing_mode == "tiered":
        try:
            import tiered_classifier

            envelope = tiered_classifier.classify_and_synthesize(utter, delta_context=delta_context)
            if envelope and not envelope.get("escalate"):
                print(f"[tiered_routing] Synthesized envelope: mode={envelope.get('mode')} "
                      f"action={envelope.get('action')}")
                return envelope

            # Procedural memory hook (shadow mode by default; replays only if enabled)
            try:
                import procedural_memory as pm
                recalled = pm.check_procedural_recall(utter)
                if recalled and pm.get_mode() == "replay":
                    print(f"[procedural_memory] Replaying procedure {recalled.get('procedure_id')}")
                    return recalled
            except Exception as _pm_err:  # noqa: BLE001
                print(f"[procedural_memory] Recall check warning: {_pm_err!r}")

            trigger = (envelope.get("escalate_trigger", envelope.get("reason", "router_escalate"))
                       if envelope else "synthesis_none")
            print(f"[tiered_routing] Escalated to Free API Brain (trigger={trigger})")
            free_envelope = tiered_classifier.escalate_to_free_brain(
                utter, delta_context=delta_context, reason=trigger)
            if free_envelope and isinstance(free_envelope, dict):
                free_envelope.setdefault("origin_brain", "free")
                return free_envelope
        except Exception as _tier_err:  # noqa: BLE001
            print(f"[tiered_routing] Tiered routing exception: {_tier_err!r} — attempting Free API escalation")
            try:
                import tiered_classifier
                free_envelope = tiered_classifier.escalate_to_free_brain(
                    utter, delta_context=delta_context, reason=str(_tier_err))
                if free_envelope and isinstance(free_envelope, dict):
                    free_envelope.setdefault("origin_brain", "free")
                    return free_envelope
            except Exception as _free_err:  # noqa: BLE001
                print(f"[tiered_routing] Free brain escalation error: {_free_err!r}")

    return claude_fallback(text, session_id)
