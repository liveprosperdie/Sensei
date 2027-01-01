"""routing_pipeline.py — the ONE routing pipeline shared by voice (akira.py) and text_mode.py.

    utterance
      1. local rules      (tiered_classifier fast path, 0 tokens, <1 ms)
      2. Groq router      (anything the rules don't cover)
      3. Groq free brain  (conversation / genuine ambiguous escalations ONLY)
      4. Claude           ONLY if explicitly enabled (AKIRA_DISABLE_CLAUDE=false);
                          otherwise an honest "Claude is off" reply.

Also holds a thread-safe, sanitized recent-turn ring buffer shared by BOTH voice
and text so follow-ups like "more detailed" or "not this" refer to the last turn
without ever leaking private replies, file contents, or clipboard dumps.

If routing fails (Groq API error, JSON failure, guard rejection), returns a plain
honest error instead of letting a chat model hallucinate that an action ran.
"""

from __future__ import annotations

import config
from collections import deque
import os
import re
import threading
from typing import Any, Callable

_MAX_RECENT_TURNS = 6
_turns_lock = threading.Lock()
_recent_turns: dict[str, deque[dict[str, Any]]] = {}

# Reasons that mean routing ITSELF failed — must NEVER fall through to a chat
# model that could hallucinate "Opening..." or "Playing...".
_ROUTING_FAILURE_PREFIXES = (
    "groq_call_failed",
    "groq_router_empty_reply",
    "unparseable_or_truncated_json",
    "GROQ_API_KEY_unset",
    "guard_rules_rejected_",
    "action_guard_sanitized_",
    "no_actions_in_command_mode",
)


def _summarize_actions(actions: list[dict] | None) -> str:
    if not actions:
        return ""
    parts: list[str] = []
    for a in actions[:4]:
        if isinstance(a, dict) and a.get("action"):
            act = str(a["action"]).strip()
            param = str(a.get("parameter") or "").strip()
            parts.append(f"{act}({param[:60]})" if param else act)
    return ", ".join(parts)


def record_turn(
    session_id: str | None,
    user_text: str,
    assistant_reply: str,
    *,
    actions: list[dict] | None = None,
    private: bool = False,
) -> None:
    """Append a turn to the per-session recent-turn buffer (voice + text shared)."""
    sid = session_id or "default_session"
    u = "[redacted private turn]" if private else (user_text or "").strip()[:220]
    a = "[redacted private reply]" if private else (assistant_reply or "").strip()[:360]
    act_str = "" if private else _summarize_actions(actions)
    if not u and not a:
        return
    with _turns_lock:
        buf = _recent_turns.setdefault(sid, deque(maxlen=_MAX_RECENT_TURNS))
        buf.append({"user": u, "assistant": a, "actions": act_str})


_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"[a-zA-Z]:\\[^\s\"'<>|]+")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|]+")
_UNTRUSTED_BLOCK_RE = re.compile(
    r"<untrusted_external_context>.*?</untrusted_external_context>",
    re.IGNORECASE | re.DOTALL,
)


def _scrub_spoken_for_cloud(text: str) -> str:
    """Strip any forbidden metadata (untrusted blocks, URLs, file paths, PC state tags)
    so only plain spoken text can ever leave the PC."""
    if not text:
        return ""
    s = _UNTRUSTED_BLOCK_RE.sub("", text)
    s = _URL_RE.sub("[link]", s)
    s = _UNC_PATH_RE.sub("[path]", s)
    s = _WIN_PATH_RE.sub("[path]", s)
    kept: list[str] = []
    for ln in s.splitlines():
        st = ln.strip()
        if not st:
            continue
        if st.startswith(("[PC STATE]", "[CONTEXT DELTA]", "[LAST ASSISTANT RESPONSE]", "Actions:", "[ACTION RESULT]")):
            continue
        kept.append(st)
    return " ".join(kept).strip()


_HISTORY_FOLLOWUP_RE = re.compile(
    r"^(?:"
    r"(?:more\s+detail(?:ed|s)?|go\s+deeper|tell\s+me\s+more|elaborate(?:\s+on\s+(?:that|it|this))?|"
    r"explain\s+(?:more|further|that|it|this)|continue|keep\s+going|"
    r"(?:make\s+it\s+)?(?:shorter|simpler|longer|brief(?:er)?)|in\s+simpler\s+words|"
    r"try\s+again|repeat\s+(?:that|it)|say\s+(?:that|it)\s+again|do\s+that\s+again|"
    r"not\s+this(?:\s+one)?|not\s+that(?:\s+one)?|wrong\s+one|(?:the\s+)?other\s+one|"
    r"(?:the\s+)?next\s+one|another\s+one|skip\s+this(?:\s+one)?|change\s+it|"
    r"what\s+did\s+(?:we|i|you)\s+(?:just\s+)?(?:do|say|open|play)|"
    r"aur\s+detail\s+mein|aur\s+batao|ye\s+(?:wala\s+)?nahi|dusra\s+wala|agla\s+wala|dobara(?:\s+batao)?)"
    r")[\s.?!]*$",
    re.IGNORECASE,
)


def is_history_dependent_followup(utterance: str) -> bool:
    """True when an utterance relies on prior turns that we never send to the cloud."""
    cleaned = (utterance or "").strip()
    if not cleaned:
        return False
    return bool(_HISTORY_FOLLOWUP_RE.match(cleaned))


def extract_last_user_utterance(messages: list[dict] | None) -> str:
    """Return the latest user-role text from a message list, or empty string."""
    if not messages:
        return ""
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            content = m.get("content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = [
                    str(b.get("text", ""))
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                return " ".join(p for p in parts if p).strip()
    return ""


def build_cloud_user_content(
    utterance: str,
    session_id: str | None = None,
) -> str:
    """Single builder for EVERY cloud payload (Groq or user's own key) for routing & chat.

    Permanently utterance-only: returns ONLY the user's current spoken utterance
    (scrubbed of any injected paths, URLs, PC state, or untrusted blocks).

    NEVER contains: recent turns, action names/params, PC state, window/tab titles,
    URLs, file names/paths, file contents, page text, or clipboard.
    """
    _ = session_id  # intentionally unused — history never leaves the PC
    return _scrub_spoken_for_cloud((utterance or "").strip())


def format_recent_turns(session_id: str | None) -> str:
    """Format recent turns into a compact block for the router and chat brain."""
    sid = session_id or "default_session"
    with _turns_lock:
        buf = list(_recent_turns.get(sid, ()))
    if not buf:
        return ""
    lines = ["[RECENT TURNS]"]
    for t in buf:
        lines.append(f"User: {t['user']}")
        if t.get("actions"):
            lines.append(f"Actions: {t['actions']}")
        if t.get("assistant"):
            lines.append(f"Akira: {t['assistant']}")
    return "\n".join(lines)


def clear_recent_turns(session_id: str | None = None) -> None:
    """Clear recent-turn history for one session or all sessions."""
    with _turns_lock:
        if session_id is None:
            _recent_turns.clear()
        else:
            _recent_turns.pop(session_id, None)


def _is_routing_failure(reason: str | None) -> bool:
    r = (reason or "").strip()
    return any(r.startswith(p) for p in _ROUTING_FAILURE_PREFIXES)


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


CLOUD_NOTICE_MESSAGE = (
    "Note: Akira needs internet; voice and text go to Groq, "
    "and the free key has per-minute and daily limits."
)
_cloud_notice_shown = False


def show_cloud_notice_once() -> str | None:
    """Print the one-time Groq cloud & rate-limit notice once per process."""
    global _cloud_notice_shown
    if _cloud_notice_shown:
        return None
    _cloud_notice_shown = True
    print(CLOUD_NOTICE_MESSAGE)
    return CLOUD_NOTICE_MESSAGE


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

    # Follow-ups that depend on prior turns ("more detailed", "not this one", etc.)
    # cannot be resolved without sending history to the cloud (until local rewrite exists).
    # Ask the user to say it in full instead of ever leaking history to the cloud.
    if is_history_dependent_followup(utter):
        return {
            "mode": "conversation",
            "response": "I don't send past turns to the cloud, so please say what you want in full.",
            "end_session": False,
            "_followup_needs_full_request": True,
        }

    recent_block = format_recent_turns(session_id)
    if recent_block and delta_context:
        combined_context: str | None = f"{recent_block}\n\n{delta_context}"
    else:
        combined_context = recent_block or delta_context

    if routing_mode == "tiered":
        try:
            import tiered_classifier

            envelope = tiered_classifier.classify_and_synthesize(
                utter, delta_context=combined_context, session_id=session_id
            )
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

            # CRITICAL: if the router FAILED (API error, bad JSON, guard rejection),
            # say so plainly — NEVER hand it off to a chat brain that hallucinates execution.
            if _is_routing_failure(trigger):
                print(f"[tiered_routing] Routing failed ({trigger}) — returning honest failure (no hallucination)")
                return {
                    "mode": "conversation",
                    "response": "I couldn't route that command right now, so nothing was run. Please try again or rephrase.",
                    "end_session": False,
                    "_routing_failed": True,
                    "_routing_failure_reason": trigger,
                }

            print(f"[tiered_routing] Escalated to Free API Brain (trigger={trigger})")
            free_envelope = tiered_classifier.escalate_to_free_brain(
                utter, delta_context=combined_context, reason=trigger, session_id=session_id)
            if free_envelope and isinstance(free_envelope, dict):
                free_envelope.setdefault("origin_brain", "free")
                if isinstance(envelope, dict) and envelope.get("_route_trace"):
                    free_envelope.setdefault("_route_trace", envelope["_route_trace"])
                return free_envelope
        except Exception as _tier_err:  # noqa: BLE001
            print(f"[tiered_routing] Tiered routing exception: {_tier_err!r}")
            return {
                "mode": "conversation",
                "response": "I hit a routing error, so nothing was run. Please try again.",
                "end_session": False,
                "_routing_failed": True,
                "_routing_failure_reason": str(_tier_err),
            }

    return claude_fallback(text, session_id)
