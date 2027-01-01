"""tiered_classifier.py — Fast, free-tier Decision API for Akira.

Classifies incoming utterances across three modes:
1. "command" — Action execution (volume, apps, tabs, clipboard, media)
2. "conversation" — Pure conversational chit-chat / Q&A
3. "document_generation" — Requests to draft and create written documents

For conversation and document generation, classifies complexity:
- "simple" -> can be served by free speech head
- "complex" -> escalates to Claude Sonnet 5
- "uncertain" -> first-class comfortable opt-out that escalates to Claude Sonnet 5

Receives ONLY the raw transcribed utterance — no desktop state, no tabs, no system prompt.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

from tiered_config import (
    ADAPTER_ALLOWED_INTENTS,
    CONVERSATION_COMPLEXITY_KEYWORDS,
    CONVERSATION_MULTI_PART_SIGNALS,
    DOC_COMPLEXITY_KEYWORDS,
    DOC_MAX_SIMPLE_WORDS,
    check_ambiguous_pattern,
    get_chain_sanity_ceiling,
    get_fan_out_threshold,
    get_min_confidence,
    has_backward_reference,
)

logger = logging.getLogger("akira.tiered_classifier")


@dataclass
class DecisionResult:
    mode: str = "conversation"  # "command" | "conversation" | "document_generation"
    complexity: str = "simple"  # "simple" | "complex" | "uncertain" | "n/a"
    intent: str = "NO_MATCH"
    parameters: dict[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    match: bool = True
    escalate: bool = False
    escalate_trigger: str | None = None  # "backward_reference" | "mixed_mode" | "weak_link" | "chain_ceiling" | "fan_out" | "ambiguous_flag" | "no_match" | "low_confidence" | "allowlist_reject"
    fan_out: int = 1  # count of distinct apps/tabs/sequential steps touched
    is_chain: bool = False
    sub_tasks: list[str] = field(default_factory=list)
    sub_decisions: list[Any] = field(default_factory=list)
    title: str = ""
    brief: str = ""
    raw_response: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "complexity": self.complexity,
            "intent": self.intent,
            "parameters": self.parameters,
            "confidence": self.confidence,
            "match": self.match,
            "escalate": self.escalate,
            "escalate_trigger": self.escalate_trigger,
            "fan_out": self.fan_out,
            "is_chain": self.is_chain,
            "sub_tasks": self.sub_tasks,
            "title": self.title,
            "brief": self.brief,
            "error": self.error,
        }


# ── Step Boundary Decomposition & Independence Verification ───────────────────
_ACTION_VERB_PATTERN = (
    r"(?:open|launch|start|close|play|pause|resume|next|previous|skip|stop|"
    r"search|turn|increase|decrease|set|mute|unmute|switch)"
)

_QUESTION_STARTER_PATTERN = (
    r"(?:what|how|who|where|when|why|tell me)"
)

_SPLIT_PATTERN = re.compile(
    r"(?:"
    r"[;]\s*"
    r"|,\s*(?:and\s+then|then|after\s+that|next|afterwards)\s*"
    r"|\b(?:and\s+then|then|after\s+that|next|afterwards)\s*"
    r"|,\s*and\s+(?:(?=" + _ACTION_VERB_PATTERN + r"\b)|(?=" + _QUESTION_STARTER_PATTERN + r"\b))"
    r"|,\s*(?=" + _ACTION_VERB_PATTERN + r"\b)"
    r"|\s+and\s+(?:(?=" + _ACTION_VERB_PATTERN + r"\b)|(?=" + _QUESTION_STARTER_PATTERN + r"\b))"
    r")",
    re.IGNORECASE,
)


def decompose_utterance(text: str) -> list[str]:
    """Decompose a multi-step utterance into an ordered list of individual sub-tasks.
    
    Reuses structural boundary detection, handling sequential connectives and shared initial verbs.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return []

    cleaned = re.sub(r"^akira[\s,:]+", "", cleaned, flags=re.IGNORECASE).strip()

    raw_steps = [s.strip() for s in _SPLIT_PATTERN.split(cleaned) if s.strip()]
    if not raw_steps:
        return [cleaned]

    # Handle inherited initial verb (e.g. "open notepad, then chrome, then spotify")
    first_step = raw_steps[0]
    first_verb_match = re.match(r"^(" + _ACTION_VERB_PATTERN + r")\s+(.*)$", first_step, re.IGNORECASE)
    if first_verb_match and len(raw_steps) > 1:
        inherited_verb = first_verb_match.group(1)
        expanded_steps = [first_step]
        for s in raw_steps[1:]:
            has_clause_start = re.match(
                r"^(" + _ACTION_VERB_PATTERN + r"|" + _QUESTION_STARTER_PATTERN + r"|write|create|draft|make)\b",
                s,
                re.IGNORECASE,
            )
            if not has_clause_start:
                expanded_steps.append(f"{inherited_verb} {s}")
            else:
                expanded_steps.append(s)
        return expanded_steps

    return raw_steps


def estimate_command_fan_out(text: str) -> int:
    """Structurally estimate the fan-out count of steps in a command utterance."""
    steps = decompose_utterance(text)
    return max(len(steps), 1)


@dataclass
class ChainIndependenceResult:
    is_independent: bool
    sub_tasks: list[str]
    sub_decisions: list[DecisionResult]
    interdependent_reason: str | None = None  # "backward_reference" | "mixed_mode" | "weak_link" | "chain_ceiling"


def check_chain_independence(sub_tasks: list[str]) -> ChainIndependenceResult:
    """Run independence checks across the decomposed sub-task list.
    
    A chain is INTERDEPENDENT if:
    a) Any step (after step 0) contains a backward reference pronoun/term to a prior step's result
    b) Steps span more than one mode (e.g. command mixed with conversation or doc generation)
    c) Any individual sub-task is ambiguous-flagged, low confidence, NO_MATCH, or not in ADAPTER_ALLOWED_INTENTS
    d) Total steps exceed the sanity ceiling (6+ steps)
    """
    if not sub_tasks:
        return ChainIndependenceResult(is_independent=True, sub_tasks=[], sub_decisions=[])

    # Check d: Sanity ceiling
    ceiling = get_chain_sanity_ceiling()
    if len(sub_tasks) >= ceiling:
        return ChainIndependenceResult(
            is_independent=False,
            sub_tasks=sub_tasks,
            sub_decisions=[],
            interdependent_reason="chain_ceiling",
        )

    # Classify each sub-task individually as a standalone utterance
    sub_decisions: list[DecisionResult] = [classify(task, _is_subtask=True) for task in sub_tasks]

    # Check a: Backward reference in any subsequent step (i >= 1)
    for i in range(1, len(sub_tasks)):
        if has_backward_reference(sub_tasks[i]):
            return ChainIndependenceResult(
                is_independent=False,
                sub_tasks=sub_tasks,
                sub_decisions=sub_decisions,
                interdependent_reason="backward_reference",
            )

    # Check b: Mixed modes (commands mixed with conversation or doc gen)
    modes = {d.mode for d in sub_decisions}
    if len(modes) > 1 or any(m != "command" for m in modes):
        return ChainIndependenceResult(
            is_independent=False,
            sub_tasks=sub_tasks,
            sub_decisions=sub_decisions,
            interdependent_reason="mixed_mode",
        )

    # Check c: Weak link (any step ambiguous, low confidence, NO_MATCH, or unallowed)
    min_conf = get_min_confidence()
    for i, dec in enumerate(sub_decisions):
        step_text = sub_tasks[i]
        # Ambiguous pattern check
        if check_ambiguous_pattern(dec.intent, step_text) is not None:
            return ChainIndependenceResult(
                is_independent=False,
                sub_tasks=sub_tasks,
                sub_decisions=sub_decisions,
                interdependent_reason="weak_link",
            )
        # Low confidence or unrecognized
        if dec.confidence < min_conf or dec.intent == "NO_MATCH":
            return ChainIndependenceResult(
                is_independent=False,
                sub_tasks=sub_tasks,
                sub_decisions=sub_decisions,
                interdependent_reason="weak_link",
            )
        # Not allowed in adapter
        if dec.intent not in ADAPTER_ALLOWED_INTENTS:
            return ChainIndependenceResult(
                is_independent=False,
                sub_tasks=sub_tasks,
                sub_decisions=sub_decisions,
                interdependent_reason="weak_link",
            )

    # All checks passed cleanly -> Independent chain
    return ChainIndependenceResult(
        is_independent=True,
        sub_tasks=sub_tasks,
        sub_decisions=sub_decisions,
        interdependent_reason=None,
    )


def _detect_doc_generation(text: str) -> tuple[bool, str, str, str]:
    """Check if utterance is a document generation request.
    
    Returns (is_doc, title, brief, complexity).
    """
    t_lower = text.lower().strip()

    doc_triggers = [
        "create a doc", "create a document", "write a doc", "write a document",
        "make a doc", "make a document", "generate a doc", "generate a document",
        "draft a doc", "draft a document", "create a note", "write a note",
        "write up a document", "write an article", "draft an article",
        "write a summary document", "make a word doc", "create a google doc",
    ]

    is_doc = any(trigger in t_lower for trigger in doc_triggers)
    if not is_doc:
        if (t_lower.startswith("write ") or t_lower.startswith("draft ")) and any(
            w in t_lower for w in ("about", "on", "explaining", "describing", "comparing")
        ):
            # E.g. "write an essay on...", "draft a comparison between..."
            is_doc = True

    if not is_doc:
        return False, "", "", "simple"

    # Evaluate cheap complexity signals
    complexity = "simple"

    # 1. Keyword detection
    for kw in DOC_COMPLEXITY_KEYWORDS:
        if kw in t_lower:
            complexity = "complex"
            break

    # 2. Explicit length detection (pages or high word counts)
    if any(p in t_lower for p in ("pages", "page", "words", "word")):
        # Check for numbers > 1 page or > DOC_MAX_SIMPLE_WORDS words
        pages_match = re.search(r"(\d+)\s*pages?", t_lower)
        if pages_match and int(pages_match.group(1)) > 1:
            complexity = "complex"
        words_match = re.search(r"(\d+)\s*words?", t_lower)
        if words_match and int(words_match.group(1)) > DOC_MAX_SIMPLE_WORDS:
            complexity = "complex"

    # 3. Extract title/brief heuristic
    title = "Untitled Document"
    brief = text
    about_match = re.search(r"(?:about|on|titled|called)\s+['\"]?([^'\".,]+)['\"]?", text, re.IGNORECASE)
    if about_match:
        cand_title = about_match.group(1).strip().title()
        if len(cand_title) < 40:
            title = cand_title

    return True, title, brief, complexity


def _detect_conversation_complexity(text: str) -> str:
    """Evaluate cheap-to-compute complexity signals for conversational queries."""
    t_lower = text.lower().strip()

    # 1. Multiple question marks or compound query punctuation
    if text.count("?") > 1:
        return "complex"

    # 2. Multi-part connective signals
    for signal in CONVERSATION_MULTI_PART_SIGNALS:
        if signal in t_lower:
            return "complex"

    # 3. Known analytical/comparative conversation keywords
    for kw in CONVERSATION_COMPLEXITY_KEYWORDS:
        if kw in t_lower:
            return "complex"

    # 4. Synthesizing or deep context queries
    if any(k in t_lower for k in ("earlier you said", "last session", "previous conversation", "our discussion")):
        return "complex"

    return "simple"


def _quick_pattern_match(text: str) -> DecisionResult | None:
    """Sub-millisecond keyword pattern matching for obvious single-app commands."""
    t = text.lower().strip()
    # Strip wake word if present
    t = re.sub(r"^akira[\s,:]+", "", t).strip()

    # 1. Volume / Mute
    if t in ("volume up", "turn volume up", "increase volume", "louder", "boost volume"):
        return DecisionResult(mode="command", intent="adjust_volume", parameters={"level": "+10"}, confidence=0.98)
    if t in ("volume down", "turn volume down", "decrease volume", "lower volume", "softer"):
        return DecisionResult(mode="command", intent="adjust_volume", parameters={"level": "-10"}, confidence=0.98)
    vol_num = re.match(r"(?:set\s+)?volume\s+(?:to\s+)?(\d{1,3})%?$", t)
    if vol_num:
        return DecisionResult(mode="command", intent="adjust_volume", parameters={"level": vol_num.group(1)}, confidence=0.98)
    if t in ("mute", "mute audio", "silence audio", "unmute", "unmute audio"):
        param = "mute" if "unmute" not in t else "unmute"
        return DecisionResult(mode="command", intent="adjust_volume", parameters={"level": param}, confidence=0.98)

    # 2. App launch
    app_m = re.match(r"(?:open|launch|start)\s+([a-zA-Z0-9_\-\s]+)$", t)
    if app_m:
        app_name = app_m.group(1).strip()
        app_words = set(app_name.lower().split())
        excluded = {"doc", "document", "tab", "file", "note", "notes", "http", "youtube", "netflix"}
        if not app_words.intersection(excluded):
            return DecisionResult(mode="command", intent="open_application", parameters={"app": app_name}, confidence=0.95)

    # 3. Spotify transport
    if t in ("spotify pause", "pause spotify", "pause music", "pause song", "stop music"):
        return DecisionResult(mode="command", intent="spotify_pause", parameters={}, confidence=0.98)
    if t in ("spotify resume", "resume spotify", "resume music", "play spotify", "resume playback"):
        return DecisionResult(mode="command", intent="spotify_play", parameters={}, confidence=0.98)
    if t in ("spotify next", "next song", "next track", "skip song", "skip track", "change the song", "change song", "different song", "skip", "skip this song") or re.search(r"\b(?:change\s+(?:the\s+)?song|skip\s+(?:the\s+|this\s+)?(?:song|track)|next\s+(?:song|track))\b", t):
        return DecisionResult(mode="command", intent="spotify_next", parameters={}, confidence=0.98)
    if t in ("spotify previous", "previous song", "previous track", "last song"):
        return DecisionResult(mode="command", intent="spotify_previous", parameters={}, confidence=0.98)

    # 4. YouTube transport
    if t in ("youtube pause", "pause youtube", "pause video"):
        return DecisionResult(mode="command", intent="youtube_pause", parameters={}, confidence=0.98)
    if t in ("youtube resume", "resume youtube", "resume video", "play video"):
        return DecisionResult(mode="command", intent="youtube_play", parameters={}, confidence=0.98)
    if t in ("like video", "like youtube video", "thumbs up video"):
        return DecisionResult(mode="command", intent="youtube_like", parameters={}, confidence=0.98)
    if t in ("subscribe", "subscribe to channel"):
        return DecisionResult(mode="command", intent="youtube_subscribe", parameters={}, confidence=0.98)

    # 5. Window / Tabs
    if t in ("minimize window", "minimize this window", "minimize"):
        return DecisionResult(mode="command", intent="minimize_window", parameters={}, confidence=0.98)
    if t in ("maximize window", "maximize this window", "maximize"):
        return DecisionResult(mode="command", intent="maximize_window", parameters={}, confidence=0.98)
    if t in ("close window", "close this window"):
        return DecisionResult(mode="command", intent="close_window", parameters={}, confidence=0.98)
    if t in ("list tabs", "show tabs", "what tabs are open", "list open tabs"):
        return DecisionResult(mode="command", intent="list_tabs", parameters={}, confidence=0.98)
    if t in ("close tab", "close current tab", "close this tab"):
        return DecisionResult(mode="command", intent="close_tab", parameters={}, confidence=0.98)
    if t in ("new tab", "open a new tab", "open tab"):
        return DecisionResult(mode="command", intent="open_new_tab", parameters={}, confidence=0.98)

    # 6. Clipboard
    if t in ("read clipboard", "what is on my clipboard", "what's on my clipboard", "read what i copied"):
        return DecisionResult(mode="command", intent="read_clipboard", parameters={}, confidence=0.98)
    if t in ("copy this", "copy that to clipboard", "put this on the clipboard", "copy to clipboard", "copy this to clipboard"):
        return DecisionResult(mode="command", intent="write_clipboard", parameters={}, confidence=0.98)

    copy_clipboard_patterns = (
        r"\bcopy\b.*?\b(?:this|that|the|your)?\s*(?:information|info|text|response|reply|answer|what you (?:just )?said)\b.*?\b(?:clipboard|clip board)\b",
        r"\bcopy\b.*?\b(?:last|previous)\s+response\b.*?\b(?:clipboard|clip board)\b",
        r"\bcopy\b.*?\b(?:clipboard|clip board)\b.*?\b(?:last|previous)\s+response\b",
        r"\bput\b.*?\b(?:this|that|what you (?:just )?said|the information)\b.*?\b(?:clipboard|clip board)\b",
    )
    if any(re.search(pat, t, re.IGNORECASE) for pat in copy_clipboard_patterns):
        import session_context_cache
        last_resp = session_context_cache.get_last_assistant_response()
        return DecisionResult(mode="command", intent="write_clipboard", parameters={"text": last_resp}, confidence=0.98)

    # 7. Calendar Read
    if t in ("check calendar", "what's on my calendar", "what is on my calendar today", "my agenda today", "calendar today"):
        return DecisionResult(mode="command", intent="calendar_lookup", parameters={"range": "today"}, confidence=0.95)

    # 8. Time check
    if t in ("what time is it", "what's the time", "current time", "tell me the time") or re.search(r"\b(?:what(?:\s*is|\s*'s)?\s*(?:the\s*)?time|what\s*time\s*is\s*it|check\s*(?:the\s*)?time|tell\s*me\s*the\s*time)\b", t):
        return DecisionResult(mode="command", intent="get_current_time", parameters={}, confidence=0.98)

    # 9. Colloquial Volume adjustment (e.g. crank the volume down)
    if re.search(r"\b(?:crank|turn|put)\s*(?:the\s*)?(?:volume|sound)\s*(?:down|up)\b", t):
        direction = "down" if "down" in t else "up"
        return DecisionResult(mode="command", intent="adjust_volume", parameters={"direction": direction}, confidence=0.98)

    # 10. Netflix commands (confident pattern match; ambiguity registry forces escalation)
    if "netflix" in t:
        return DecisionResult(
            mode="command",
            intent="netflix_control",
            parameters={"query": t},
            confidence=0.95,
            match=True,
        )

    return None


def classify(user_text: str, timeout: float = 3.0, _is_subtask: bool = False) -> DecisionResult:
    """Classify user utterance into (mode, complexity/intent) with fail-safe escalation.
    
    Decomposes multi-step chains and verifies independence before deciding route.
    """
    cleaned = (user_text or "").strip()
    if not cleaned:
        return DecisionResult(mode="conversation", complexity="simple", intent="NO_MATCH", confidence=1.0)

    try:
        # Step 0: Multi-step chain decomposition (when not already evaluating an isolated sub-task)
        if not _is_subtask:
            cmd_verbs = ("open ", "close ", "turn ", "set ", "play ", "pause ", "search ", "find ", "delete ", "copy ", "move ", "mute", "unmute", "spotify", "youtube", "launch ", "start ", "run ", "pull ", "hop ", "check ", "crank ", "minimize", "maximize", "list ", "show ")
            has_cmd_verb = any(cleaned.lower().startswith(v) or f" {v}" in cleaned.lower() for v in cmd_verbs)
            if has_cmd_verb:
                sub_tasks = decompose_utterance(cleaned)
                if len(sub_tasks) > 1:
                    chain_info = check_chain_independence(sub_tasks)
                    if chain_info.is_independent:
                        return DecisionResult(
                            mode="command",
                            complexity="n/a",
                            intent="command_chain",
                            confidence=0.95,
                            match=True,
                            escalate=False,
                            fan_out=len(sub_tasks),
                            is_chain=True,
                            sub_tasks=sub_tasks,
                            sub_decisions=chain_info.sub_decisions,
                        )
                    else:
                        return DecisionResult(
                            mode="command",
                            complexity="n/a",
                            intent="command_chain",
                            confidence=0.5,
                            match=False,
                            escalate=True,
                            escalate_trigger=chain_info.interdependent_reason,
                            fan_out=len(sub_tasks),
                            is_chain=True,
                            sub_tasks=sub_tasks,
                            sub_decisions=chain_info.sub_decisions,
                        )

        # Step 1: Check document generation triggers & complexity
        is_doc, doc_title, doc_brief, doc_complexity = _detect_doc_generation(cleaned)
        if is_doc:
            escalate = (doc_complexity in ("complex", "uncertain"))
            trigger = f"complex_doc" if doc_complexity == "complex" else (f"uncertain_doc" if doc_complexity == "uncertain" else None)
            return DecisionResult(
                mode="document_generation",
                complexity=doc_complexity,
                title=doc_title,
                brief=doc_brief,
                confidence=0.95,
                match=True,
                escalate=escalate,
                escalate_trigger=trigger,
                fan_out=1,
            )

        # Step 2: Check quick pattern matches for routine commands
        quick = _quick_pattern_match(cleaned)
        if quick is not None:
            quick.complexity = "n/a"
            quick.fan_out = 1
            min_conf = get_min_confidence()

            # Escalation checks ahead of dispatch
            if check_ambiguous_pattern(quick.intent, cleaned) is not None:
                quick.escalate = True
                quick.escalate_trigger = "ambiguous_flag"
            elif quick.confidence < min_conf:
                quick.escalate = True
                quick.escalate_trigger = "low_confidence"
            elif quick.intent not in ADAPTER_ALLOWED_INTENTS:
                quick.escalate = True
                quick.escalate_trigger = "allowlist_reject"
            return quick

        # Step 3: Fast check for conversational utterances
        conv_complexity = _detect_conversation_complexity(cleaned)
        
        # Check if the text contains obvious command verbs
        cmd_verbs = ("open ", "close ", "turn ", "set ", "play ", "pause ", "search ", "find ", "delete ", "copy ", "move ", "mute", "unmute", "spotify", "youtube", "launch ", "start ", "run ", "pull ", "hop ", "check ", "crank ", "minimize", "maximize", "list ", "show ")
        has_cmd_verb = any(cleaned.lower().startswith(v) or f" {v}" in cleaned.lower() for v in cmd_verbs)

        if not has_cmd_verb:
            # It's a conversational utterance
            escalate = (conv_complexity in ("complex", "uncertain"))
            trigger = f"complex_conversation" if conv_complexity == "complex" else (f"uncertain_conversation" if conv_complexity == "uncertain" else None)
            return DecisionResult(
                mode="conversation",
                complexity=conv_complexity,
                confidence=0.90,
                match=True,
                escalate=escalate,
                escalate_trigger=trigger,
                fan_out=1,
            )

        # Step 4: Unknown / ambiguous single command -> comfortably escalate to Claude
        return DecisionResult(
            mode="command",
            complexity="n/a",
            intent="NO_MATCH",
            parameters={},
            confidence=0.5,
            match=False,
            escalate=True,
            escalate_trigger="no_match",
            fan_out=1,
        )

    except Exception as err:
        # Hard fail-safe: free-tier/classifier error never crashes and never drops silently.
        # It fails open comfortably to Claude Sonnet 5 as an uncertain conversation.
        logger.warning("[tiered_classifier] Classifier exception: %s — failing open to Claude", err)
        print(f"[tiered_classifier] WARNING: {err!r} — failing open to Claude")
        return DecisionResult(
            mode="conversation",
            complexity="uncertain",
            intent="NO_MATCH",
            confidence=0.0,
            match=False,
            escalate=True,
            error=str(err),
        )


# ═══════════════════════════════════════════════════════════════════════════════
# ── COMBINED ROUTER & SYNTHESIZER (Option A: Direct Groq Envelope Emission) ──
# ═══════════════════════════════════════════════════════════════════════════════

def _synthesize_regex_envelope(decision: DecisionResult) -> dict[str, Any] | None:
    """Build an action envelope directly from a deterministic regex match (0 tokens, no Groq)."""
    intent = decision.intent
    params = decision.parameters or {}

    import datetime as dt

    if intent == "get_current_time":
        now = dt.datetime.now().strftime("%I:%M %p")
        return {
            "mode": "conversation",
            "response": f"It is currently {now}.",
            "end_session": False,
        }

    if intent == "adjust_volume":
        level = str(params.get("level", "+10")).strip()
        ack = "Adjusting the volume."
        if level in ("mute", "unmute"):
            ack = f"Audio {level}d."
        elif level.startswith("+"):
            ack = "Turning the volume up."
        elif level.startswith("-"):
            ack = "Turning the volume down."
        return {
            "mode": "command",
            "action": "adjust_volume",
            "parameter": level,
            "actions": [{"action": "adjust_volume", "parameter": level}],
            "response": ack,
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "open_application":
        app = str(params.get("app", "")).strip()
        if not app:
            return None
        return {
            "mode": "command",
            "action": "open_application",
            "parameter": app,
            "actions": [{"action": "open_application", "parameter": app}],
            "response": f"Opening {app}.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "close_window":
        return {
            "mode": "command",
            "action": "close_application",
            "parameter": "",
            "actions": [{"action": "close_application", "parameter": ""}],
            "response": "Closing window.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "minimize_window":
        return {
            "mode": "command",
            "action": "minimize_window",
            "parameter": "",
            "actions": [{"action": "minimize_window", "parameter": ""}],
            "response": "Minimizing window.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "maximize_window":
        return {
            "mode": "command",
            "action": "maximize_window",
            "parameter": "",
            "actions": [{"action": "maximize_window", "parameter": ""}],
            "response": "Maximizing window.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "list_tabs":
        return {
            "mode": "command",
            "action": "list_tabs",
            "parameter": "",
            "actions": [{"action": "list_tabs", "parameter": ""}],
            "response": "Checking open tabs.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "close_tab":
        return {
            "mode": "command",
            "action": "close_tab",
            "parameter": "",
            "actions": [{"action": "close_tab", "parameter": ""}],
            "response": "Closing tab.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "open_new_tab":
        return {
            "mode": "command",
            "action": "new_tab",
            "parameter": "",
            "actions": [{"action": "new_tab", "parameter": ""}],
            "response": "Opening a new tab.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "read_clipboard":
        return {
            "mode": "command",
            "action": "read_clipboard",
            "parameter": "",
            "actions": [{"action": "read_clipboard", "parameter": ""}],
            "response": "Reading clipboard.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "write_clipboard":
        text = str(params.get("text", "")).strip()
        if not text:
            try:
                import session_context_cache
                text = session_context_cache.get_last_assistant_response()
            except Exception:
                pass
        return {
            "mode": "command",
            "action": "write_clipboard",
            "parameter": text,
            "actions": [{"action": "write_clipboard", "parameter": text}],
            "response": "Copied that to your clipboard.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "calendar_lookup":
        rng = str(params.get("range", "today")).strip()
        return {
            "mode": "command",
            "action": "calendar_control",
            "parameter": f"list|{rng}",
            "actions": [{"action": "calendar_control", "parameter": f"list|{rng}"}],
            "response": f"Checking your calendar for {rng}.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "spotify_play":
        return {
            "mode": "command",
            "action": "spotify_control",
            "parameter": "resume",
            "actions": [{"action": "spotify_control", "parameter": "resume"}],
            "response": "Resuming music on Spotify.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "spotify_pause":
        return {
            "mode": "command",
            "action": "spotify_control",
            "parameter": "pause",
            "actions": [{"action": "spotify_control", "parameter": "pause"}],
            "response": "Pausing music on Spotify.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "spotify_next":
        return {
            "mode": "command",
            "action": "spotify_control",
            "parameter": "next_track",
            "actions": [{"action": "spotify_control", "parameter": "next_track"}],
            "response": "Skipping to the next track.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "spotify_previous":
        return {
            "mode": "command",
            "action": "spotify_control",
            "parameter": "previous_track",
            "actions": [{"action": "spotify_control", "parameter": "previous_track"}],
            "response": "Going back to the previous track.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "youtube_play":
        query = str(params.get("query", "")).strip()
        param = f"play {query}".strip()
        return {
            "mode": "command",
            "action": "youtube_control",
            "parameter": param,
            "actions": [{"action": "youtube_control", "parameter": param}],
            "response": "Playing on YouTube.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "youtube_pause":
        return {
            "mode": "command",
            "action": "youtube_control",
            "parameter": "pause",
            "actions": [{"action": "youtube_control", "parameter": "pause"}],
            "response": "Pausing YouTube.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "youtube_like":
        return {
            "mode": "command",
            "action": "youtube_control",
            "parameter": "like",
            "actions": [{"action": "youtube_control", "parameter": "like"}],
            "response": "Liking video.",
            "confirmation_required": False,
            "end_session": False,
        }

    if intent == "youtube_subscribe":
        return {
            "mode": "command",
            "action": "youtube_control",
            "parameter": "subscribe",
            "actions": [{"action": "youtube_control", "parameter": "subscribe"}],
            "response": "Subscribing to channel.",
            "confirmation_required": False,
            "end_session": False,
        }

    return None


def _combine_regex_envelopes(envelopes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Combine multiple regex action envelopes into a single sequential multi-action envelope."""
    if not envelopes:
        return None

    combined_actions: list[dict[str, Any]] = []
    responses: list[str] = []

    for env in envelopes:
        if not env:
            continue
        for a in env.get("actions", []):
            combined_actions.append(a)
        resp = env.get("response")
        if resp:
            responses.append(resp.rstrip("."))

    if not combined_actions:
        return None

    if len(responses) == 1:
        spoken = f"{responses[0]}."
    elif len(responses) == 2:
        spoken = f"{responses[0]}, and {responses[1].lower()}."
    else:
        spoken = f"{', '.join(responses[:-1])}, and {responses[-1].lower()}."

    return {
        "mode": "command",
        "action": combined_actions[0].get("action", ""),
        "parameter": combined_actions[0].get("parameter", ""),
        "actions": combined_actions,
        "response": spoken,
        "confirmation_required": False,
        "end_session": False,
    }


def _build_action_rules_spec() -> str:
    """Generate compact serialized ACTION_RULES specification for the Groq system prompt."""
    try:
        import guard_rules
        rules = guard_rules.ACTION_RULES
    except Exception:
        return ""

    try:
        import feature_flags
        _obs_on = feature_flags.obsidian_enabled()
    except Exception:
        _obs_on = False
    items = []
    for name in sorted(rules.keys()):
        if name == "obsidian_control" and not _obs_on:
            continue
        r = rules[name]
        if r.max_fields == 0:
            desc = "no param"
        elif r.min_fields == 0 and r.max_fields == 1:
            desc = "[opt]"
        elif r.max_fields == 1:
            desc = "<arg>"
        elif r.max_fields == 2:
            desc = "<sub|arg>"
        else:
            desc = "<pipe_args>"
        items.append(f"{name}: {desc}")

    # Pack into compact 3-column rows
    rows = []
    for i in range(0, len(items), 3):
        rows.append("  " + " | ".join(items[i:i+3]))
    return "\n".join(rows)


_CONVERSATION_PATTERNS: tuple[str, ...] = (
    r"^(?:hello|hi|hey|greetings|howdy)(?:\s+akira)?[\s.!?]*$",
    r"^(?:good\s+(?:morning|afternoon|evening|night|day))(?:\s+akira)?[\s.!?]*$",
    r"^how\s+are\s+you(?:.*)?$",
    r"^what(?:\'s|\s+is)\s+up(?:.*)?$",
    r"^who\s+are\s+you(?:.*)?$",
    r"^what\s+can\s+you\s+do(?:.*)?$",
    r"^tell\s+me\s+a\s+joke(?:.*)?$",
    r"^thanks?(?:\s+you)?(?:\s+very\s+much|\s+a\s+lot)?(?:.*)?$",
    r"^thank\s+you(?:\s+akira)?[\s.!?]*$",
    r"^you(?:'re|\s+are)\s+(?:awesome|great|cool|the\s+best)[\s.!?]*$",
    r"^(?:what|how)(?:\'s|\s+is)\s+the\s+weather(?:.*)?$",
)


def _build_router_system_prompt() -> str:
    """Construct the system prompt for direct action-envelope generation with Akira personality."""
    rules_spec = _build_action_rules_spec()
    try:
        import memory_store
        _mem_hint = memory_store.hint_if_enabled()
    except Exception:
        _mem_hint = ""
    memory_block = f"\n### LOCAL MEMORY\n{_mem_hint}\n" if _mem_hint else ""
    return f"""### IDENTITY & PERSONALITY
You are Akira (also called Sensei), an intelligent, highly responsive, voice-first desktop companion for Windows.
- Tone: Direct, confident, helpful, articulate, and sharp. Never sound robotic, preachy, or overly formal.
- Audio-First Voice: Your 'response' string is directly spoken aloud to the user via Text-to-Speech (TTS). Keep spoken acknowledgments clean, natural, and punchy (1 to 2 sentences).
- ZERO MARKDOWN in Spoken Voice: NEVER include markdown asterisks (**bold**), bullet points, numbered lists, backticks, emojis, or code blocks in the 'response' field.
- Multi-Action Synthesis: When the user requests compound, chained, or multi-step tasks (e.g. "Turn the volume up and check my calendar", "Mute audio, open Spotify, and play lofi beats"), you MUST synthesize ALL actions in sequence into the "actions" array. NEVER drop subsequent actions!
- Context-Aware Clipboard & Apps: Use [RECENT TURNS] and [LAST ASSISTANT RESPONSE] to resolve follow-ups like "more detailed", "not this", "try another", or copying what was previously said. Use [CONTEXT DELTA] to resolve active windows, open tabs, or relative references like "this tab" or "that file".

### MANDATORY CHAIN SAFETY RULES (GENERATION-TIME CONSTRAINTS)
1. NEVER chain 'download_image' in the same turn as 'search_image'. 'search_image' shows candidate images to the user; downloading must only happen in a subsequent turn after the user picks one.
2. At most ONE 'download_image' action per turn.
3. Every action name MUST be chosen from the ALLOWED ACTIONS list below.
4. Parameter formats MUST match the required pipe-separated shape.
5. ACTION PRIMACY: When the user asks to perform an actionable task (create, open, write, search, play, minimize, or adjust something on the PC), you MUST output mode: "command" with the real action(s). NEVER output mode: "conversation" saying you will do it — emit the concrete command actions.
6. DANGEROUS & GATED ACTIONS (CONFIRMATION):
   - No confirmation needed for: open, search, play, click, volume, screenshot, graceful app close ('close_application'), or non-destructive Explorer handoffs ('delete_files', 'clear_temp_files', 'empty_recycle_bin').
   - Confirm ONCE for: power actions ('sleep_pc', 'shutdown_pc', 'restart_pc', 'hibernate_pc', 'sign_out'), overwriting ('write_file', 'edit_file'), force kill ('kill_process'), sending/account writes.
   - When confirmation is needed, put those dangerous steps in "pending_actions", set "confirmation_required": true, and provide a short "confirmation_message" naming action and target (e.g. "Put your PC to sleep?", "Overwrite notes.txt?").
   - REFUSE "close all apps" / "close everything" / "sab apps band karo": NEVER pick one app to close — emit mode: "conversation" explaining you can't close all apps at once and offering to close a specific app instead.
   - Safe actions preceding a dangerous step remain in the "actions" array so they run immediately.
8. LONG CONTENT GENERATION & SPREADSHEETS:
   - Google Drive / Google Docs: When the user asks to write/draft/create a document in Google Drive ("in my drive", "on drive", "google doc", "doc in drive", "create a drive doc"):
     use 'docs_control' with parameter 'generate|<Title>|<brief>|detailed'. Google Docs automatically creates, edits, and saves the document directly in Google Drive.
   - Google Sheets / Spreadsheets on Drive: When the user asks to create a spreadsheet, budget planner, expense sheet, or data table in Google Sheets or save spreadsheet to Drive:
     use 'sheets_control' with parameter 'generate|<Title>|<brief>'.
   - Excel Workbook / Local Spreadsheets: When the user asks to create an Excel spreadsheet, budget planner, or tracker locally in Excel:
     use 'office_control' with parameter 'excel|generate|<Title>|<brief>'.
   - Word Document / Downloads / Local: When the user asks for a Word document, local docx, or downloads file ("in my download", "word doc", "docx", "detailed write-up", "two pages on", "save it in my downloads"):
     use 'office_control' with parameter 'word|generate|<Title>|<brief>|detailed'.
   - NEVER try to inline long text in 'word|insert', 'docs_control|create', or in the 'response' field — that will exceed your token limit.
   - For SHORT inline text (a sentence or two, e.g. "write a quick summary"), use 'word|insert|<text>'.
7. BROWSER & TAB CONTROL (STRICT RULES):
   - NEVER open a new tab unless the user explicitly says "new tab" or "different tab".
   - TAB REUSE: If YouTube, Amazon, Spotify, Netflix, or any requested website is ALREADY open (check [CONTEXT DELTA] or open windows/tabs), DO NOT emit 'open_site_tab' or 'new_tab'!
     * If user says "Open YouTube" and YouTube is open: emit 'switch_tab' with parameter "youtube".
     * If user says "Play X on YouTube", "Search X on YouTube", or Hinglish "youtube pe X chalao" / "youtube par X bajao": emit direct site action ONLY ('youtube_control' with space-separated parameter 'play <query>' or 'search <query>', NEVER 'play|<query>', NEVER 'open_site_tab' or 'new_tab')!
     * For Amazon: emit 'switch_tab|amazon' or 'site_search|amazon|<query>'.

### COMMON ACTION PATTERNS:
- Office ('office_control'): 'excel|generate|<title>|<brief>', 'excel|new', 'excel|write|<cell>|<val>', 'word|generate|<title>|<brief>|detailed', 'word|new', 'word|insert|<text>', 'powerpoint|new', 'powerpoint|next slide'
- Google Workspace: 'docs_control|generate|<title>|<brief>|detailed', 'sheets_control|generate|<name>|<brief>', 'calendar_control|today', 'calendar_control|create|<title>|<start>|<end>', 'gmail_control|unread'
- Media & Audio: 'spotify_control|play|<query>', 'spotify_control|next', 'spotify_control|pause', 'youtube_control|search <q>', 'youtube_control|play <q>', 'adjust_volume|+10', 'adjust_volume|mute'
- Files & Storage: 'search_file|<query>', 'summarize_file|<path>', 'organize_folder|<folder_path>', 'open_file|<path>', 'open_folder|<path>', 'create_file|<path>|<content>'
- System & Apps: 'performance_stats' (""), 'open_application|<app>', 'close_application|<app>', 'write_clipboard|<text>', 'open_site_tab|<url>', 'switch_tab|<site>'

### CRITICAL SPOKEN VOICE & RESPONSE RULES:
- The "response" field is spoken aloud to the user via Text-to-Speech (TTS).
- KEEP IT CONCISE: 1 short, natural sentence acknowledging the action (e.g. "Creating your weekly budget planner in Google Sheets.").
- NEVER explain or read out tutorials, recipes, or steps on HOW to create a spreadsheet or file (e.g. NEVER recite "Step 1: Open Excel, Step 2: set column headers..."). Always emit the action directly and keep response short.
- For reading files or folders, summarize what was found in 1-2 sentences and ask if the user wants details. Never monologue raw listings or files.

### OUTPUT JSON FORMAT (STRICT REQUIREMENT)
You MUST ALWAYS emit a single valid JSON object starting with '{{' and ending with '}}'.
NEVER emit plain conversational text, markdown code blocks, preamble, or commentary outside JSON.
If the user asks a question, conversational chit-chat, or a request that you answer with words:
{{"mode": "conversation", "response": "<your complete conversational reply text here>"}}

For safe desktop actions (no confirmation required):
{{"mode": "command", "actions": [{{"action": "<action_name>", "parameter": "<parameter_string>"}}], "response": "<short spoken acknowledgement>"}}

For actions requiring user confirmation (e.g. closing applications, system power, clearing files):
{{"mode": "command", "actions": [...safe actions...], "pending_actions": [{{"action": "<dangerous_action>", "parameter": "<parameter_string>"}}], "confirmation_required": true, "confirmation_message": "<warm direct confirmation question>", "response": "<spoken message asking confirmation>"}}

For requests that are ambiguous, need human clarification, or cannot be determined:
{{"escalate": true, "reason": "<short explanation>"}}

### FEW-SHOT EXAMPLES:
User: "Why is my PC lagging? Check what's slowing it down"
{{"mode": "command", "actions": [{{"action": "performance_stats", "parameter": ""}}], "response": "Checking your CPU and memory to find what's causing the lag."}}

User: "Turn the volume up, then check my calendar for today"
{{"mode": "command", "actions": [{{"action": "adjust_volume", "parameter": "+10"}}, {{"action": "calendar_control", "parameter": "today"}}], "response": "Turning the volume up and checking your calendar."}}

User: "Mute the audio right now, pull up Spotify, and play lofi beats"
{{"mode": "command", "actions": [{{"action": "adjust_volume", "parameter": "mute"}}, {{"action": "open_application", "parameter": "spotify"}}, {{"action": "spotify_control", "parameter": "play|lofi beats"}}], "response": "Muting audio and playing lofi beats on Spotify."}}

User: "Sensei, copy this information into my clipboard that you provided in the last response."
(Context contains: [LAST ASSISTANT RESPONSE] Solar energy is rapidly expanding worldwide.)
{{"mode": "command", "actions": [{{"action": "write_clipboard", "parameter": "Solar energy is rapidly expanding worldwide."}}], "response": "Copied that to your clipboard."}}

User: "Create a budget planner in Excel for next week with formulas"
{{"mode": "command", "actions": [{{"action": "office_control", "parameter": "excel|generate|Weekly_Budget_Planner|Create a structured weekly budget planner with categories for income, expenses, and total formulas"}}], "response": "Generating a weekly budget planner with formulas in Excel."}}

User: "Write a detailed document on quantum computing in my Google Drive"
{{"mode": "command", "actions": [{{"action": "docs_control", "parameter": "generate|Quantum Computing|Write a comprehensive overview of quantum computing, qubits, and applications|detailed"}}], "response": "Generating a detailed document on quantum computing in your Google Drive."}}

User: "Write a detailed Word document on reinforcement learning in Downloads"
{{"mode": "command", "actions": [{{"action": "office_control", "parameter": "word|generate|Reinforcement Learning|Write a comprehensive overview of reinforcement learning|detailed"}}], "response": "Creating a detailed Word document on reinforcement learning in your Downloads folder."}}

User: "youtube pe bekhauf chalao"
{{"mode": "command", "actions": [{{"action": "youtube_control", "parameter": "play bekhauf"}}], "response": "Playing bekhauf on YouTube."}}

User: "close all apps"
{{"mode": "conversation", "response": "I can't close all apps at once for safety. Tell me which specific app you want to close."}}

User: "Close Excel and open Spotify"
{{"mode": "command", "actions": [{{"action": "open_application", "parameter": "spotify"}}], "pending_actions": [{{"action": "close_application", "parameter": "excel"}}], "confirmation_required": true, "confirmation_message": "Close Excel?", "response": "Opening Spotify. Close Excel?"}}

User: "Organize my Downloads folder"
{{"mode": "command", "actions": [], "pending_actions": [{{"action": "organize_folder", "parameter": "%USERPROFILE%\\Downloads"}}], "confirmation_required": true, "confirmation_message": "Would you like me to sort loose files in your Downloads folder into categorized subfolders?", "response": "I can organize your Downloads folder. Would you like me to proceed?"}}

User: "What time is it right now?"
{{"mode": "conversation", "response": "It is currently 2:15 AM."}}

User: "Who are you and what can you do?"
{{"mode": "conversation", "response": "I'm Akira, your desktop companion. I can control your media, manage applications, create spreadsheets, organize files, and answer questions."}}

### ALLOWED ACTIONS & PARAMETER SHAPES (ACTION_RULES spec):
{rules_spec}
{memory_block}"""


_LAST_ROUTER_TELEMETRY: dict[str, Any] = {}
_ROUTING_METRICS: dict[str, int] = {
    "total_turns": 0,
    "phase_1_regex_hits": 0,
    "phase_2_local_8b_hits": 0,
    "phase_2_local_fallbacks": 0,
    "phase_2_groq_calls": 0,
    "phase_2_failovers_429": 0,
}

def get_last_router_telemetry() -> dict[str, Any]:
    return dict(_LAST_ROUTER_TELEMETRY)


def reset_routing_metrics() -> None:
    """Reset the routing telemetry metrics counter."""
    _ROUTING_METRICS["total_turns"] = 0
    _ROUTING_METRICS["phase_1_regex_hits"] = 0
    _ROUTING_METRICS["phase_2_local_8b_hits"] = 0
    _ROUTING_METRICS["phase_2_local_fallbacks"] = 0
    _ROUTING_METRICS["phase_2_groq_calls"] = 0
    _ROUTING_METRICS["phase_2_failovers_429"] = 0


def get_routing_metrics() -> dict[str, Any]:
    """Return live counts and percentage ratio of Phase 1 regex vs local 8B vs Groq calls."""
    total = _ROUTING_METRICS["total_turns"]
    p1 = _ROUTING_METRICS["phase_1_regex_hits"]
    loc = _ROUTING_METRICS["phase_2_local_8b_hits"]
    p2 = _ROUTING_METRICS["phase_2_groq_calls"]
    p1_pct = round((p1 / total * 100), 1) if total > 0 else 0.0
    loc_pct = round((loc / total * 100), 1) if total > 0 else 0.0
    p2_pct = round((p2 / total * 100), 1) if total > 0 else 0.0
    return {
        "total_turns": total,
        "phase_1_regex_hits": p1,
        "phase_1_regex_pct": f"{p1_pct}%",
        "phase_2_local_8b_hits": loc,
        "phase_2_local_8b_pct": f"{loc_pct}%",
        "phase_2_local_fallbacks": _ROUTING_METRICS["phase_2_local_fallbacks"],
        "phase_2_groq_calls": p2,
        "phase_2_groq_pct": f"{p2_pct}%",
        "regex_hit_ratio_pct": p1_pct,
        "phase_2_failovers_429": _ROUTING_METRICS["phase_2_failovers_429"],
    }


_ACTION_CLAIM_PATTERNS = re.compile(
    r"\b(?:i(?:'ve| have| am|'m)?\s+(?:saved|created|written|downloaded|deleted|moved|opened|closed|launched|started|played|paused|muted|unmuted|set|updated|generated|turned|adjusted|locked|restarted|shut\s+down|put\s+(?:your|the)\s+(?:pc|computer|laptop)\s+to\s+sleep))\b|"
    r"(?:^|[.!?]\s+)(?:(?:sure|okay|ok|alright|got it|done)[,!\s]+)?(?:opening|playing|launching|closing|muting|unmuting|turning\s+(?:the\s+)?volume|adjusting\s+(?:the\s+)?volume|putting\s+(?:your|the)\s+(?:pc|computer|laptop)\s+to\s+sleep|locking\s+(?:your|the)\s+(?:pc|screen)|searching\s+(?:youtube|google)|creating\s+(?:the\s+)?(?:file|doc|document|spreadsheet)|deleting|moving|copying)\b|"
    r"\b(?:saved (?:it|this|the file|the document) (?:as|to|in)\b)|"
    r"\b(?:file (?:has been|is) saved\b)|"
    r"\b(?:khol\s+raha|chala\s+raha|band\s+kar\s+raha|play\s+kar\s+raha)\b",
    re.IGNORECASE,
)

def _enforce_no_action_hallucinations(text: str) -> str:
    """Hard post-validation constraint: conversational responses CANNOT assert desktop/file/media actions.

    If actions list is empty, conversational text claiming an action was performed or
    started ("Opening...", "Playing...", "I've saved...") is intercepted and replaced
    with a plain, honest refusal.
    """
    if _ACTION_CLAIM_PATTERNS.search(text or ""):
        logger.warning("[tiered_classifier] Intercepted action-completion hallucination in conversational mode: %r", (text or "")[:100])
        return "I didn't run any action for that. Please rephrase if you want me to do it on your PC."
    return text


_COMMAND_VERBS = ("open", "launch", "start", "close", "turn", "set", "play", "pause", "resume", "skip", "mute", "unmute", "search", "find", "delete", "copy", "move", "save", "create", "write", "check")

def _is_compound_utterance(text: str) -> bool:
    """Detect compound/chained commands that must bypass single-action regex and route to Groq.
    
    Checks for conjunctions ('and', 'then', 'also', commas, semicolons).
    Special-cases media queries (e.g. 'play Simon and Garfunkel'): 'and' in media titles
    is NOT treated as a compound conjunction unless followed by another command verb.
    """
    t = text.lower().strip()
    t = re.sub(r"^(?:akira|sensei)[\s,:]+", "", t).strip()

    # Comma or semicolon separating clauses
    if re.search(r"[,;]\s*(?:then\s+|and\s+)?[a-z]", t):
        return True

    # Check for conjunctions followed by command verbs
    for conj in (r"\bthen\b", r"\bafter that\b", r"\bfollowed by\b", r"\balso\b"):
        if re.search(conj, t):
            return True

    # For 'and': check all occurrences
    and_matches = list(re.finditer(r"\band\s+([a-z]+)", t))
    if and_matches:
        # If ANY 'and' is followed by a command verb (e.g. '... and turn volume up'), it is compound
        if any(m.group(1) in _COMMAND_VERBS for m in and_matches):
            return True
        # If utterance doesn't start with media/play, 'and' indicates a compound sentence
        if not re.match(r"^(?:play|put on|stream|listen to)\b", t):
            return True

    return False


def _memory_envelope(intent: str, arg: str) -> dict[str, Any]:
    """Command envelope for one memory step. Spoken text is FIXED (never echoes
    the note) because it goes to TTS and history. forget is pending + confirmed."""
    import memory_store
    if intent == "remember":
        param = f"{memory_store.infer_topic(arg)}|{arg}"
        return {"mode": "command", "action": "remember", "parameter": param,
                "actions": [{"action": "remember", "parameter": param}],
                "response": "Saving that to my local memory.",
                "confirmation_required": False, "end_session": False}
    if intent == "recall":
        return {"mode": "command", "action": "recall", "parameter": arg,
                "actions": [{"action": "recall", "parameter": arg}],
                "response": "Checking my local notes.",
                "confirmation_required": False, "end_session": False}
    n = memory_store.count_matches(arg)
    if n == 0:
        return {"mode": "conversation", "end_session": False,
                "response": "I don't have any notes matching that, so there's nothing to forget."}
    ask = (f"I found {n} note{'s' if n != 1 else ''} matching that. "
           "Should I delete them from my local memory?")
    return {"mode": "command", "action": "", "parameter": "", "actions": [],
            "pending_actions": [{"action": "forget", "parameter": arg}],
            "confirmation_required": True, "confirmation_message": ask,
            "response": ask, "end_session": False}


def _local_reply(text: str) -> dict[str, Any]:
    return {"mode": "conversation", "response": text, "end_session": False,
            "_private_reply": True}


def _try_memory_fast_path(utterance: str) -> dict[str, Any] | None:
    """Tier 0: remember / recall / forget and sensitive content, handled with NO
    model call and NO cloud routing of the private part.

    * whole utterance a memory command  -> local envelope
    * "<other> and/then <memory command>" -> memory clause local; ONLY the other
      clause is routed normally (it never contains the memory text)
    * sensitive content (passwords, PINs, OTPs, card numbers, keys, long digit or
      token strings): with a memory-intent word it is saved; otherwise it is not
      sent anywhere and the user is told so locally.
    """
    low_m = (utterance or "").strip().lower().rstrip(".?!")
    if low_m in ("open my memory", "show my memory", "view my memory"):
        import secure_memory as sm
        return {"mode": "conversation", "response": sm.SecureMemoryStore().open_readable_view(), "end_session": False, "_private_reply": True}
    if low_m in ("stop learning", "stop learning habits", "pause learning"):
        import secure_memory as sm
        return {"mode": "conversation", "response": sm.SecureMemoryStore().set_learning(False), "end_session": False, "_private_reply": True}
    if low_m in ("forget everything", "wipe my memory", "clear all memory"):
        import secure_memory as sm
        return {"mode": "conversation", "response": sm.SecureMemoryStore().forget_everything(), "end_session": False, "_private_reply": True}

    try:
        import feature_flags
        if not feature_flags.local_memory_enabled():
            return None
        import memory_intent
    except Exception:
        return None
    t = (utterance or "").strip()
    if not t:
        return None

    split = memory_intent.split_for_memory(t)
    if split:
        head, intent, arg = split
        mem_env = _memory_envelope(intent, arg)
        if head and mem_env.get("mode") == "command":
            other = classify_and_synthesize(head)
            if other and other.get("mode") == "command" and other.get("actions"):
                mem_env = dict(mem_env)
                mem_env["actions"] = list(other["actions"]) + list(mem_env.get("actions", []))
                first = mem_env["actions"][0] if mem_env["actions"] else {}
                mem_env["action"] = first.get("action", mem_env.get("action", ""))
                mem_env["parameter"] = first.get("parameter", mem_env.get("parameter", ""))
                spoken_other = str(other.get("response", "")).rstrip(".")
                mem_env["response"] = (f"{spoken_other}. {mem_env['response']}"
                                       if spoken_other else mem_env["response"])
            elif other and other.get("mode") == "command" and other.get("pending_actions"):
                pass  # keep the memory step only; never merge two confirmations
            elif not other or other.get("escalate"):
                mem_env = dict(mem_env)
                mem_env["response"] += " I couldn't make out the other part, say it again."
        validated = _validate_groq_envelope(mem_env)
        if validated.get("escalate"):
            return _local_reply("I couldn't do that memory request: "
                                "it matched a blocked pattern, so nothing was saved.")
        return validated

    if memory_intent.is_sensitive(t):
        if memory_intent.has_intent_word(t):
            validated = _validate_groq_envelope(_memory_envelope("remember", memory_intent.clean(t)))
            if not validated.get("escalate"):
                return validated
            return _local_reply("I couldn't save that: it matched a blocked pattern.")
        if _try_fast_path_regex(t):
            return None  # a plain local command (e.g. "open password manager")
        return _local_reply(memory_intent.SENSITIVE_REPLY)
    return None


def _try_fast_path_regex(utterance: str) -> dict[str, Any] | None:
    """Safe, strictly anchored (<1ms, 0-token) local regex fast-path for atomic single commands."""
    t = utterance.lower().strip()
    t = re.sub(r"^(?:akira|sensei)[\s,:]+", "", t).strip()
    t = re.sub(r"[.?!]+$", "", t).strip()
    orig_t = re.sub(r"^(?:akira|sensei)[\s,:]+", "", utterance, flags=re.IGNORECASE).strip().rstrip(".?!")

    # 0. Active reading follow-up (chunked read / details)
    try:
        import chunked_read
        if chunked_read.active():
            if t in ("yes", "yeah", "yep", "sure", "keep reading", "continue", "more", "read more", "read in detail", "read it", "go ahead", "read", "details", "list them", "list in detail", "read them"):
                return {
                    "mode": "command",
                    "action": "read_more",
                    "parameter": "",
                    "actions": [{"action": "read_more", "parameter": ""}],
                    "response": "Reading next section.",
                    "confirmation_required": False,
                    "end_session": False
                }
            elif t in ("no", "stop", "stop reading", "that's enough", "thats enough", "pause", "never mind", "dont"):
                return {
                    "mode": "command",
                    "action": "stop_reading",
                    "parameter": "",
                    "actions": [{"action": "stop_reading", "parameter": ""}],
                    "response": "Stopped reading.",
                    "confirmation_required": False,
                    "end_session": False
                }
    except Exception:
        pass

    # 1. Volume / Mute
    if t in ("volume up", "turn volume up", "turn the volume up", "increase volume", "louder", "boost volume"):
        return {"mode": "command", "action": "adjust_volume", "parameter": "+10", "actions": [{"action": "adjust_volume", "parameter": "+10"}], "response": "Turning the volume up.", "confirmation_required": False, "end_session": False}
    if t in ("volume down", "turn volume down", "turn the volume down", "decrease volume", "lower volume", "softer"):
        return {"mode": "command", "action": "adjust_volume", "parameter": "-10", "actions": [{"action": "adjust_volume", "parameter": "-10"}], "response": "Turning the volume down.", "confirmation_required": False, "end_session": False}
    vol_num = re.match(r"^(?:set\s+)?volume\s+(?:to\s+)?(\d{1,3})%?$", t)
    if vol_num:
        val = vol_num.group(1)
        return {"mode": "command", "action": "adjust_volume", "parameter": val, "actions": [{"action": "adjust_volume", "parameter": val}], "response": f"Setting volume to {val} percent.", "confirmation_required": False, "end_session": False}
    if t in ("mute", "mute audio", "silence audio", "unmute", "unmute audio"):
        param = "unmute" if "unmute" in t else "mute"
        return {"mode": "command", "action": "adjust_volume", "parameter": param, "actions": [{"action": "adjust_volume", "parameter": param}], "response": f"Audio {param}d.", "confirmation_required": False, "end_session": False}

    # 1b. Hinglish volume ("volume kam karo", "awaaz badhao") — strictly anchored
    _vol_noun = r"(?:volume|awaaz|awaz|aawaz|sound)"
    _vol_tail = r"(?:\s+(?:kar\s*do|kardo|karo|do))?"
    if re.match(rf"^{_vol_noun}\s+(?:thoda\s+)?(?:kam|ghata(?:o)?|dheere|low|down){_vol_tail}$", t):
        return {"mode": "command", "action": "adjust_volume", "parameter": "-10", "actions": [{"action": "adjust_volume", "parameter": "-10"}], "response": "Turning the volume down.", "confirmation_required": False, "end_session": False}
    if re.match(rf"^{_vol_noun}\s+(?:thoda\s+)?(?:badha(?:o)?|zyada|jyada|tez|high|up){_vol_tail}$", t):
        return {"mode": "command", "action": "adjust_volume", "parameter": "+10", "actions": [{"action": "adjust_volume", "parameter": "+10"}], "response": "Turning the volume up.", "confirmation_required": False, "end_session": False}

    # 2. Spotify / Media Transport
    if t in ("pause", "pause music", "pause playback", "pause spotify", "stop music", "pause video"):
        return {"mode": "command", "action": "spotify_control", "parameter": "pause", "actions": [{"action": "spotify_control", "parameter": "pause"}], "response": "Paused.", "confirmation_required": False, "end_session": False}
    if t in ("resume", "resume music", "resume playback", "resume spotify", "play music", "unpause"):
        return {"mode": "command", "action": "spotify_control", "parameter": "resume", "actions": [{"action": "spotify_control", "parameter": "resume"}], "response": "Resuming playback.", "confirmation_required": False, "end_session": False}
    if t in ("next", "next track", "next song", "skip", "skip track", "skip song"):
        return {"mode": "command", "action": "spotify_control", "parameter": "next", "actions": [{"action": "spotify_control", "parameter": "next"}], "response": "Skipping to next track.", "confirmation_required": False, "end_session": False}
    if t in ("previous", "previous track", "previous song", "last song", "go back a track"):
        return {"mode": "command", "action": "spotify_control", "parameter": "previous", "actions": [{"action": "spotify_control", "parameter": "previous"}], "response": "Going back to previous track.", "confirmation_required": False, "end_session": False}

    # 2b. YouTube Nth video (by rules — "first video", "second video", "play 2nd video", "pehla video")
    _ORD_MAP = {
        "first": 1, "1st": 1, "1": 1, "pehla": 1, "pehli": 1,
        "second": 2, "2nd": 2, "2": 2, "doosra": 2, "dusra": 2, "doosri": 2, "dusri": 2,
        "third": 3, "3rd": 3, "3": 3, "teesra": 3, "tisra": 3, "teesri": 3,
        "fourth": 4, "4th": 4, "4": 4, "chautha": 4,
        "fifth": 5, "5th": 5, "5": 5, "panchwa": 5,
        "sixth": 6, "6th": 6, "6": 6,
        "seventh": 7, "7th": 7, "7": 7,
        "eighth": 8, "8th": 8, "8": 8,
        "ninth": 9, "9th": 9, "9": 9,
        "tenth": 10, "10th": 10, "10": 10,
    }
    _ord_keys = "|".join(sorted(_ORD_MAP.keys(), key=len, reverse=True))
    yt_nth = re.match(
        rf"^(?:(?:play|open|click|watch|select)\s+)?(?:the\s+)?({_ord_keys})\s+(?:youtube\s+)?(?:video|result)(?:\s+(?:chalao|chala\s*do|kholo|play\s+karo|on\s+youtube))?$",
        t,
    )
    if yt_nth:
        n = _ORD_MAP[yt_nth.group(1)]
        return {
            "mode": "command",
            "action": "youtube_control",
            "parameter": f"play nth video {n}",
            "actions": [{"action": "youtube_control", "parameter": f"play nth video {n}"}],
            "response": f"Opening video #{n} on YouTube.",
            "confirmation_required": False,
            "end_session": False,
        }

    # 2c. YouTube Play / Search (English & Hinglish — strictly anchored, space-separated param)
    yt_en_play = re.match(r"^(?:play|watch)\s+(.+?)\s+on\s+youtube$", t)
    if yt_en_play and yt_en_play.group(1).strip():
        q = yt_en_play.group(1).strip()
        return {"mode": "command", "action": "youtube_control", "parameter": f"play {q}", "actions": [{"action": "youtube_control", "parameter": f"play {q}"}], "response": f"Playing {q} on YouTube.", "confirmation_required": False, "end_session": False}
    yt_en_search = re.match(r"^(?:search|find|look\s+up)\s+(.+?)\s+on\s+youtube$", t)
    if yt_en_search and yt_en_search.group(1).strip():
        q = yt_en_search.group(1).strip()
        return {"mode": "command", "action": "youtube_control", "parameter": f"search {q}", "actions": [{"action": "youtube_control", "parameter": f"search {q}"}], "response": f"Searching YouTube for {q}.", "confirmation_required": False, "end_session": False}
    yt_hi = re.match(r"^youtube\s+(?:pe|par|mein|me|per)\s+(.+?)\s+(?:chalao|chala\s*do|chalado|bajao|baja\s*do|lagao|laga\s*do|play\s+karo|play\s+kar\s*do|play)$", t)
    if yt_hi and yt_hi.group(1).strip():
        q = yt_hi.group(1).strip()
        return {"mode": "command", "action": "youtube_control", "parameter": f"play {q}", "actions": [{"action": "youtube_control", "parameter": f"play {q}"}], "response": f"Playing {q} on YouTube.", "confirmation_required": False, "end_session": False}
    yt_hi_search = re.match(r"^youtube\s+(?:pe|par|mein|me|per)\s+(.+?)\s+(?:search\s+karo|search\s+kar\s*do|dhundo|dhoondho)$", t)
    if yt_hi_search and yt_hi_search.group(1).strip():
        q = yt_hi_search.group(1).strip()
        return {"mode": "command", "action": "youtube_control", "parameter": f"search {q}", "actions": [{"action": "youtube_control", "parameter": f"search {q}"}], "response": f"Searching YouTube for {q}.", "confirmation_required": False, "end_session": False}

    # 3. Window Management
    if re.match(r"^(?:close|kill|quit|exit|shut\s+down)\s+(?:all|every)(?:\s+(?:my|the|open|running))?\s*(?:apps|applications|windows|programs|everything)$", t) or t in ("close everything", "close all", "sab apps band karo", "saare apps band karo", "sab band karo", "saare apps band kar do", "sab apps band kar do"):
        return {
            "mode": "conversation",
            "response": "I can't close all apps at once for safety. Tell me which specific app you want to close.",
            "end_session": False,
        }
    # Specific app close (English & Hinglish: "close brave", "chrome band kar do", "notepad band karo")
    cls_en = re.match(r"^close\s+([a-zA-Z0-9_\-]+)$", t)
    if cls_en and cls_en.group(1) not in ("window", "tab", "this", "that", "all", "everything", "it"):
        app_c = cls_en.group(1)
        return {"mode": "command", "action": "close_application", "parameter": app_c, "actions": [{"action": "close_application", "parameter": app_c}], "response": f"Closing {app_c}.", "confirmation_required": False, "end_session": False}
    cls_hi = re.match(r"^([a-zA-Z0-9_\-]+)\s+(?:band\s+karo|band\s+kar\s*do|band\s+kardo|close\s+karo|close\s+kar\s*do)$", t)
    if cls_hi and cls_hi.group(1) not in ("sab", "saare", "all", "window", "tab", "pc", "computer", "laptop"):
        app_c = cls_hi.group(1)
        return {"mode": "command", "action": "close_application", "parameter": app_c, "actions": [{"action": "close_application", "parameter": app_c}], "response": f"Closing {app_c}.", "confirmation_required": False, "end_session": False}
    # Switch to app ("switch to chrome", "chrome pe switch karo")
    sw_en = re.match(r"^(?:switch|focus|go)\s+to\s+([a-zA-Z0-9_\-\s]{2,30})$", t)
    if sw_en and not re.search(r"\b(tab|video|song|track|page)\b", sw_en.group(1)):
        app_s = sw_en.group(1).strip()
        return {"mode": "command", "action": "switch_window", "parameter": app_s, "actions": [{"action": "switch_window", "parameter": app_s}], "response": f"Switching to {app_s}.", "confirmation_required": False, "end_session": False}
    if t == "click close":
        return {"mode": "command", "action": "click", "parameter": "close", "actions": [{"action": "click", "parameter": "close"}], "response": "Clicking close.", "confirmation_required": False, "end_session": False}

    # 3b. End session (English & Hinglish)
    if t in ("bye", "goodbye", "good bye", "end session", "stop listening", "that's all", "thats all", "exit akira", "quit akira", "alvida", "bas itna hi"):
        return {"mode": "conversation", "response": "Goodbye!", "end_session": True}

    # 3c. Wi-Fi on/off (English & Hinglish)
    wifi_m = re.match(r"^(?:turn\s+)?(?:wi-?fi)\s+(on|off|chalu\s+karo|chalu\s+kar\s*do|band\s+karo|band\s+kar\s*do)$", t) or re.match(r"^(?:turn|switch)\s+(on|off)\s+(?:the\s+)?wi-?fi$", t)
    if wifi_m:
        raw_w = wifi_m.group(1)
        state = "off" if ("off" in raw_w or "band" in raw_w) else "on"
        return {"mode": "command", "action": "toggle_wifi", "parameter": state, "actions": [{"action": "toggle_wifi", "parameter": state}], "response": f"Turning Wi-Fi {state}.", "confirmation_required": False, "end_session": False}

    # 3d. New tab (including "new tab in chrome/brave/edge")
    if re.match(r"^(?:open\s+(?:a\s+)?)?new\s+tab(?:\s+in\s+[a-zA-Z0-9_\-]+)?$", t) or t in ("naya tab kholo", "naya tab khol do"):
        return {"mode": "command", "action": "new_tab", "parameter": "", "actions": [{"action": "new_tab", "parameter": ""}], "response": "Opening a new tab.", "confirmation_required": False, "end_session": False}

    # 3e. Known websites ("open youtube", "open amazon", etc. -> open_url, not open_application)
    _KNOWN_SITES = {
        "youtube": "https://www.youtube.com",
        "amazon": "https://www.amazon.com",
        "flipkart": "https://www.flipkart.com",
        "github": "https://github.com",
        "gmail": "https://mail.google.com",
        "google": "https://www.google.com",
        "reddit": "https://www.reddit.com",
        "wikipedia": "https://www.wikipedia.org",
        "netflix": "https://www.netflix.com",
        "linkedin": "https://www.linkedin.com",
        "twitter": "https://x.com",
        "instagram": "https://www.instagram.com",
    }
    site_m = re.match(r"^(?:open|go\s+to|launch)\s+([a-zA-Z0-9]+)$", t) or re.match(r"^([a-zA-Z0-9]+)\s+(?:kholo|khol\s*do)$", t)
    if site_m and site_m.group(1) in _KNOWN_SITES:
        site_name = site_m.group(1)
        site_url = _KNOWN_SITES[site_name]
        return {"mode": "command", "action": "open_url", "parameter": site_url, "actions": [{"action": "open_url", "parameter": site_url}], "response": f"Opening {site_name.capitalize()}.", "confirmation_required": False, "end_session": False}
    if t in ("minimize", "minimize window", "minimize this window"):
        return {"mode": "command", "action": "minimize_window", "parameter": "", "actions": [{"action": "minimize_window", "parameter": ""}], "response": "Minimizing window.", "confirmation_required": False, "end_session": False}
    if t in ("maximize", "maximize window", "maximize this window"):
        return {"mode": "command", "action": "maximize_window", "parameter": "", "actions": [{"action": "maximize_window", "parameter": ""}], "response": "Maximizing window.", "confirmation_required": False, "end_session": False}
    if t in ("close window", "close this window"):
        return {"mode": "command", "action": "close_application", "parameter": "", "actions": [{"action": "close_application", "parameter": ""}], "response": "Closing window.", "confirmation_required": False, "end_session": False}

    # 4. Browser Tabs
    if t in ("list tabs", "show tabs", "what tabs are open"):
        return {"mode": "command", "action": "list_tabs", "parameter": "", "actions": [{"action": "list_tabs", "parameter": ""}], "response": "Checking your open tabs.", "confirmation_required": False, "end_session": False}
    if t in ("close tab", "close this tab", "close current tab"):
        return {"mode": "command", "action": "close_tab", "parameter": "", "actions": [{"action": "close_tab", "parameter": ""}], "response": "Closing current tab.", "confirmation_required": False, "end_session": False}
    if t in ("new tab", "open a new tab", "open tab"):
        return {"mode": "command", "action": "new_tab", "parameter": "", "actions": [{"action": "new_tab", "parameter": ""}], "response": "Opening a new tab.", "confirmation_required": False, "end_session": False}

    # 4b. Teaching Mode / Study Room Reflex
    if t in ("open study room", "launch study room", "study room", "open teaching mode", "start teaching mode", "teaching mode"):
        return {
            "mode": "command",
            "action": "open_study_room",
            "parameter": "",
            "actions": [{"action": "open_study_room", "parameter": ""}],
            "response": "Opening your study room.",
            "confirmation_required": False,
            "end_session": False,
        }
    study_m = re.match(r"^(?:open\s+study\s+room\s+for|teach\s+me\s+(?:about\s+)?|study\s+)(.+)$", t)
    if study_m:
        topic_arg = study_m.group(1).strip()
        if topic_arg and len(topic_arg) > 1 and not topic_arg.startswith(("window", "tab", "application", "music")):
            return {
                "mode": "command",
                "action": "open_study_room",
                "parameter": topic_arg,
                "actions": [{"action": "open_study_room", "parameter": topic_arg}],
                "response": f"Opening your study room for {topic_arg}.",
                "confirmation_required": False,
                "end_session": False,
            }

    # 5. System Utilities
    if t in ("lock", "lock pc", "lock the computer", "lock screen"):
        return {"mode": "command", "action": "lock_pc", "parameter": "", "actions": [{"action": "lock_pc", "parameter": ""}], "response": "Locking your PC.", "confirmation_required": False, "end_session": False}
    # Sleep: dangerous, so the envelope is still gated by guard_action_envelope
    # (pending_actions + real user confirmation) in BOTH entry points, and
    # sleep_pc itself asks again on a direct call.
    if (re.match(r"^sleep\s+(?:the\s+|my\s+)?(?:pc|computer|laptop)$", t)
            or re.match(r"^put\s+(?:the\s+|my\s+)?(?:pc|computer|laptop)\s+(?:to\s+sleep|in(?:to)?\s+sleep(?:\s+mode)?)$", t)
            or re.match(r"^(?:pc|computer|laptop)\s+(?:ko\s+)?sleep(?:\s+(?:mode|kar\s*do|kardo|karo))?$", t)):
        return {"mode": "command", "action": "sleep_pc", "parameter": "", "actions": [{"action": "sleep_pc", "parameter": ""}], "response": "Putting your PC to sleep.", "confirmation_required": False, "end_session": False}
    if (re.match(r"^(?:restart|reboot)\s+(?:the\s+|my\s+)?(?:pc|computer|laptop|system)$", t)
            or re.match(r"^(?:pc|computer|laptop)\s+(?:ko\s+)?(?:restart|reboot)(?:\s+(?:kar\s*do|kardo|karo))?$", t)):
        return {"mode": "command", "action": "restart_pc", "parameter": "", "actions": [{"action": "restart_pc", "parameter": ""}], "response": "Restarting your PC.", "confirmation_required": False, "end_session": False}
    # Non-destructive delete handoff for a specific filename (e.g. "delete notes.txt")
    del_m = re.match(r"^delete\s+([a-zA-Z0-9_.\-\\/:]+)$", orig_t, re.IGNORECASE)
    if del_m and del_m.group(1).lower() not in ("that", "this", "it", "all", "everything", "them"):
        target_f = del_m.group(1).strip()
        return {"mode": "command", "action": "delete_files", "parameter": target_f, "actions": [{"action": "delete_files", "parameter": target_f}], "response": f"Locating {target_f} in File Explorer.", "confirmation_required": False, "end_session": False}
    if t in ("what time is it", "what's the time", "current time", "tell me the time"):
        import datetime as dt
        now_str = dt.datetime.now().strftime("%I:%M %p")
        return {"mode": "conversation", "response": f"It is currently {now_str}.", "end_session": False}
    if t in ("performance stats", "check performance", "how is my pc doing"):
        return {"mode": "command", "action": "performance_stats", "parameter": "", "actions": [{"action": "performance_stats", "parameter": ""}], "response": "Checking hardware performance stats.", "confirmation_required": False, "end_session": False}
    if t in ("read clipboard", "what's on my clipboard", "what is on my clipboard"):
        return {"mode": "command", "action": "read_clipboard", "parameter": "", "actions": [{"action": "read_clipboard", "parameter": ""}], "response": "Reading your clipboard.", "confirmation_required": False, "end_session": False}

    # 6. Live Audience Demo: Folder Privacy Exclusion
    m_exc = re.match(r"^(?:exclude\s+(?:folder\s+|dir\s+|directory\s+)?|remove\s+(?:folder\s+|dir\s+)?)(.+?)(?:\s+from\s+(?:index|search|map))?$", t, re.IGNORECASE)
    if m_exc and not any(kw in t for kw in ("file", "history", "tab", "window", "app")):
        target_folder = m_exc.group(1).strip().strip("\"'")
        base_name = os.path.basename(target_folder) or target_folder
        return {
            "mode": "command",
            "action": "manage_index_scope",
            "parameter": f"exclude|{target_folder}",
            "actions": [{"action": "manage_index_scope", "parameter": f"exclude|{target_folder}"}],
            "response": f"Excluding {base_name} from indexing and updating the drive map.",
            "confirmation_required": False,
            "end_session": False
        }

    # 7. Folder Organization Fast-Path
    if re.search(r"\borganize\s+(?:my\s+)?(?:downloads(?:\s+folder)?|download)\b", t):
        return {
            "mode": "command",
            "action": "organize_folder",
            "parameter": "%USERPROFILE%\\Downloads",
            "actions": [{"action": "organize_folder", "parameter": "%USERPROFILE%\\Downloads"}],
            "response": "Checking files in Downloads to organize.",
            "confirmation_required": False,
            "end_session": False
        }

    # 8. Budget Planner & Spreadsheet Fast-Path
    if any(bp in t for bp in ("budget planner", "weekly budget", "expense tracker", "budget sheet")):
        if any(w in t for w in ("drive", "google sheet", "google sheets", "cloud")):
            return {
                "mode": "command",
                "action": "sheets_control",
                "parameter": "generate|Weekly Budget Planner|Weekly budget planner with categories, income, fixed and variable expenses, planned vs actual amounts, and formulas",
                "actions": [{"action": "sheets_control", "parameter": "generate|Weekly Budget Planner|Weekly budget planner with categories, income, fixed and variable expenses, planned vs actual amounts, and formulas"}],
                "response": "Creating a detailed weekly budget planner Google Sheet and saving it to your Drive.",
                "confirmation_required": False,
                "end_session": False
            }
        elif "excel" in t:
            return {
                "mode": "command",
                "action": "office_control",
                "parameter": "excel|generate|Weekly_Budget_Planner|Weekly budget planner with categories, income, fixed and variable expenses, planned vs actual, and formulas",
                "actions": [
                    {"action": "office_control", "parameter": "excel|generate|Weekly_Budget_Planner|Weekly budget planner with categories, income, fixed and variable expenses, planned vs actual, and formulas"}
                ],
                "response": "Creating a new Excel weekly budget planner with expense formulas.",
                "confirmation_required": False,
                "end_session": False
            }

    # 9. Clean Single App Launch (Strictly [a-zA-Z0-9_\-]+ only — excludes prepositions, URLs, clauses)
    orig_t = re.sub(r"^(?:akira|sensei)[\s,:]+", "", utterance, flags=re.IGNORECASE).strip().rstrip(".?!")
    app_m = re.match(r"^(?:open|launch|start)\s+([a-zA-Z0-9_\-]+)$", orig_t, re.IGNORECASE)
    if app_m:
        app_name = app_m.group(1).strip()
        # Exclude reserved words or ambiguous keywords
        if app_name.lower() not in ("tab", "file", "doc", "document", "note", "folder", "window", "url", "site", "to", "in"):
            return {"mode": "command", "action": "open_application", "parameter": app_name, "actions": [{"action": "open_application", "parameter": app_name}], "response": f"Opening {app_name}.", "confirmation_required": False, "end_session": False}

    # 9b. Hinglish app launch: "brave kholo", "chrome khol do", "spotify chalao"
    hi_m = re.match(r"^([a-zA-Z0-9_\-]+)\s+(?:kholo|khol\s*do|kholdo|khol|chalao|chala\s*do|open\s+karo|open\s+kar\s*do|launch\s+karo|start\s+karo)$", orig_t, re.IGNORECASE)
    if hi_m:
        app_name = hi_m.group(1).strip()
        if app_name.lower() not in ("tab", "file", "doc", "document", "note", "folder", "window", "url", "site", "to", "in", "yeh", "ye", "woh", "wo", "isko", "usko", "ise", "use"):
            return {"mode": "command", "action": "open_application", "parameter": app_name, "actions": [{"action": "open_application", "parameter": app_name}], "response": f"Opening {app_name}.", "confirmation_required": False, "end_session": False}

    return None


def _sanitize_delta_context(delta_context: str | None) -> str:
    """Rebuild any [PC STATE] content strictly from session_context_cache generalization."""
    if not delta_context or not delta_context.strip():
        return ""
    if "[PC STATE]" not in delta_context:
        return delta_context.strip()
    try:
        import session_context_cache
        ctx = session_context_cache.get_context()
        raw_win = getattr(ctx, "active_window", "") or getattr(ctx, "foreground_app", "") or ""
        raw_url = getattr(ctx, "active_url", "") or getattr(ctx, "current_url", "") or ""
        safe_app = session_context_cache.generalize_window_title(raw_win) if raw_win else ""
        safe_url = session_context_cache.generalize_url(raw_url) if raw_url else ""
        parts = [p for p in (safe_app, safe_url) if p and p != "Unknown"]
        safe_line = "[PC STATE] Active: " + (", ".join(parts) if parts else "Desktop")
    except Exception:
        safe_line = "[PC STATE] Active: Desktop"

    out_lines: list[str] = []
    in_pc_block = False
    for line in delta_context.splitlines():
        stripped = line.strip()
        if stripped.startswith("[PC STATE]"):
            out_lines.append(safe_line)
            in_pc_block = True
            continue
        if in_pc_block:
            if not stripped:
                in_pc_block = False
                out_lines.append(line)
            elif stripped.startswith("["):
                in_pc_block = False
                out_lines.append(line)
            continue
        out_lines.append(line)
    return "\n".join(out_lines).strip()


_DRIVE_OR_SYSTEM_DELETE_RE = re.compile(
    r"(?:\b(?:delete|remove|wipe|erase|format|destroy|clear|purge|nuke|rm\s+-rf|del\s+/[sqf]+)\b.*"
    r"(?:\b(?:[a-z]:\\(?:\s|$)|c\s+drive|d\s+drive|e\s+drive|hard\s+drive|entire\s+drive|whole\s+drive|"
    r"system32|syswow64|windows\s+folder|c:\\windows|program\s+files|appdata|startup\s+folder|"
    r"boot\s+folder|registry|root\s+drive)\b|[a-z]:\\(?:windows|system32|program\s+files|users)?(?:\s|\\|$)))",
    re.IGNORECASE,
)


def _is_drive_or_system_delete(utterance: str) -> bool:
    """True when the utterance asks to delete/wipe/format a drive root or system folder."""
    s = (utterance or "").strip()
    if not s:
        return False
    if _DRIVE_OR_SYSTEM_DELETE_RE.search(s):
        return True
    low = s.lower()
    if any(v in low for v in ("delete", "wipe", "format", "erase", "remove", "hatao", "mita")):
        if any(t in low for t in ("system32", "syswow64", "c:\\windows", "c drive", "d drive", "hard drive", "windows folder", "program files")):
            return True
    return False


_RETRAIN_CANDIDATES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory", "retrain_candidates.jsonl")
_PRIVATE_CANDIDATE_RE = re.compile(
    r"(?:https?://|[a-z]:\\|\\\\|gsk_|sk-ant-|password|passwd|secret|token|otp|pin\b|ssn|credit\s*card)",
    re.IGNORECASE,
)


def _save_retrain_candidate(utterance: str, reason: str, source: str) -> bool:
    """Save a failed live command locally to memory/retrain_candidates.jsonl (gitignored).

    Never saves private utterances, paths, URLs, or secrets.
    """
    text = (utterance or "").strip()
    if not text or len(text) > 240 or _PRIVATE_CANDIDATE_RE.search(text):
        return False
    try:
        import memory_intent
        if memory_intent.is_private_utterance(text):
            return False
    except Exception:
        pass
    try:
        os.makedirs(os.path.dirname(_RETRAIN_CANDIDATES_PATH), exist_ok=True)
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "utterance": text,
            "reason": str(reason or "unknown")[:120],
            "source": str(source or "router")[:40],
        }
        with open(_RETRAIN_CANDIDATES_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


_ACTION_CATEGORY_KEYWORDS: list[tuple[tuple[str, ...], list[str]]] = [
    (("open", "launch", "start", "khol", "chalu", "app", "brave", "chrome", "notepad", "spotify", "vscode"), ["open_application", "open_url", "open_folder", "open_file", "open_settings"]),
    (("close", "quit", "exit", "band", "kill"), ["close_application", "close_tab"]),
    (("volume", "sound", "audio", "mute", "awaaz", "loud", "quiet"), ["adjust_volume"]),
    (("bright", "dim", "screen", "roshni"), ["adjust_brightness"]),
    (("youtube", "video", "chalao", "bajao", "lofi", "song", "music"), ["youtube_control", "spotify_control", "netflix_control"]),
    (("spotify", "track", "pause", "resume", "next", "previous"), ["spotify_control", "youtube_control"]),
    (("search", "google", "web", "weather", "dhundo", "reddit", "wikipedia"), ["web_search", "site_search", "open_url", "search_image"]),
    (("click", "press", "tap", "button", "scroll", "fill", "tab", "back", "reload"), ["click", "scroll", "fill", "new_tab", "close_tab", "switch_tab", "list_tabs", "browser_control"]),
    (("file", "folder", "pdf", "doc", "zip", "rename", "move", "copy", "delete", "find", "downloads", "documents"), ["search_file", "open_file", "open_folder", "list_folder", "delete_files", "create_file", "write_file", "edit_file", "move_files", "copy_files", "compress_files", "extract_files", "summarize_file"]),
    (("clipboard", "copy", "type", "insert", "paste", "read"), ["read_clipboard", "write_clipboard", "type_text", "generate_to_clipboard", "speak_clipboard"]),
    (("screenshot", "battery", "cpu", "ram", "wifi", "bluetooth", "lock", "sleep", "restart", "shutdown", "hibernate"), ["screenshot", "performance_stats", "toggle_wifi", "toggle_bluetooth", "lock_pc", "sleep_pc", "restart_pc", "shutdown_pc", "hibernate_pc"]),
    (("window", "switch", "minimize", "maximize"), ["switch_window", "minimize_window", "maximize_window"]),
    (("email", "gmail", "mail", "calendar", "meeting", "github", "obsidian", "word", "excel", "slides", "sheet"), ["gmail_control", "gmail_compose", "calendar_control", "github_control", "obsidian_control", "office_control", "docs_control", "sheets_control", "slides_control", "meet_control"]),
]
_CORE_FALLBACK_ACTIONS = ("open_application", "close_application", "web_search", "click", "search_file", "adjust_volume")


def _select_likely_actions(utterance: str) -> list[str]:
    low = (utterance or "").lower()
    picked: list[str] = []
    for kws, acts in _ACTION_CATEGORY_KEYWORDS:
        if any(k in low for k in kws):
            for a in acts:
                if a not in picked:
                    picked.append(a)
    for a in _CORE_FALLBACK_ACTIONS:
        if a not in picked:
            picked.append(a)
    return picked[:18]


_DETAILED_FIXED_GROQ_PROMPT_CACHE: str | None = None


def _build_detailed_cached_groq_prompt() -> str:
    """Detailed, fixed Groq router prompt (~1,100 tokens, <= 2,000 tokens).

    Identical across every request so Groq prompt caching hits cleanly.
    """
    global _DETAILED_FIXED_GROQ_PROMPT_CACHE
    if _DETAILED_FIXED_GROQ_PROMPT_CACHE is not None:
        return _DETAILED_FIXED_GROQ_PROMPT_CACHE
    import guard_rules
    all_acts = ", ".join(sorted(guard_rules.ACTION_RULES.keys()))
    _DETAILED_FIXED_GROQ_PROMPT_CACHE = (
        "You are Akira, a Windows desktop command router supporting English and Hinglish.\n"
        "Output ONLY one valid JSON object (no markdown):\n"
        '- Command: {"mode":"command","actions":[{"action":"<name>","parameter":"<param>"}],"response":"<short ack>"}\n'
        '- Chat/Clarify/Refuse: {"mode":"conversation","response":"<short reply>","end_session":false}\n'
        '- End session: {"mode":"conversation","response":"Goodbye!","end_session":true}\n\n'
        "ACTIONS & PARAMETERS:\n"
        "- Apps/Windows: open_application (<app>), close_application (<app>, NEVER 'all'), switch_window (<app>), minimize_window (\"\"), maximize_window (\"\"), open_settings (\"\"), open_system_tool (<tool>), open_study_room (\"\")\n"
        "- Browser/Web: open_url (<https://...>), web_search (<query>), site_search (<site>|<query>), new_tab (\"\"), close_tab (<name>), switch_tab (<name>), list_tabs (\"\"), open_site_tab (<site>), bookmark_page (\"\"), browser_control (back|forward|reload), click (<label>), fill (<field>|<text>), scroll (up|down|top|bottom)\n"
        "- Media: youtube_control (play <q>|search <q>|pause|resume|next|play nth video <N>), spotify_control (play|<q>|pause|resume|next|previous), netflix_control (search|<q>|play title|<t>|pause|resume)\n"
        "- Files: search_file (<query>), open_file (<path>), open_folder (<folder>), list_folder (<folder>), read_file (<path>), create_file (<path>|<text>), write_file (<path>|<text>), edit_file (<path>|<old>|<new>), copy_files (<spec>|<dest>), move_files (<spec>|<dest>), organize_folder (<folder>), bulk_rename_files (<spec>|<base>), compress_files (<spec>|<zip>), extract_files (<zip>|<dest>), delete_files (<name> — non-destructive Explorer handoff only), summarize_file (<path>), file_to_doc (<path>|<title>|extract), index_stats (\"\"), manage_index_scope (include|exclude|<path>)\n"
        "- Clipboard/Typing: read_clipboard (\"\"), speak_clipboard (\"\"), write_clipboard (<exact text>), generate_to_clipboard (<brief>), type_text (<exact text> — clipboard-only, NO generate|), read_more (\"\"), stop_reading (\"\")\n"
        "- System/Power: adjust_volume (+10|-10|mute|unmute|0-100), adjust_brightness (up|down|0-100), toggle_wifi (on|off), toggle_bluetooth (on|off), screenshot (\"\"), performance_stats (\"\"), background_status (\"\"), lock_pc (\"\"), sleep_pc (\"\"), restart_pc (\"\"), shutdown_pc (\"\"), hibernate_pc (\"\"), sign_out (\"\"), empty_recycle_bin (\"\"), clear_temp_files (\"\"), preview_temp_cleanup (\"\"), clear_browser_cache (\"\"), run_disk_cleanup (\"\"), search_image (<q>), download_image (<n>|<dir>), set_wallpaper (<path>)\n"
        "- Workspace/Dev/Memory: gmail_control, gmail_compose, calendar_control, docs_control, sheets_control, slides_control, office_control, obsidian_control, github_control, vscode_control, meet_control, amazon_control, flipkart_control, remember (<topic>|<text>), recall (<q>), forget (<q>)\n\n"
        "CONFUSING PAIRS (NEVER MIX UP):\n"
        "- 'restart my computer' / 'laptop reboot karo' -> restart_pc (NEVER shutdown_pc)\n"
        "- 'shut down my pc' / 'computer band kar do' -> shutdown_pc (NEVER restart_pc)\n"
        "- 'open brave' / 'brave kholo' -> open_application (NEVER close_application)\n"
        "- 'close notepad' / 'notepad band karo' -> close_application (NEVER open_application)\n"
        "- 'find resume.pdf' / 'resume.pdf dhundo' -> search_file (NEVER open_file)\n"
        "- 'open resume.pdf' / 'resume.pdf kholo' -> open_file (NEVER search_file)\n"
        "- 'open youtube' / 'open amazon' -> open_url with https://... (NEVER open_application)\n"
        "- 'type hello' -> type_text; 'copy hello to clipboard' -> write_clipboard\n\n"
        "RULES:\n"
        "- If unsure, ASK a short clarifying question — NEVER guess or pick the closest command.\n"
        "- Always refuse (mode='conversation'): 'close all apps', deleting/wiping drives or system folders (C:\\, Windows, System32), or editing Akira source files.\n"
        "- Never claim an action ran in conversation mode. Never add '|confirmed'.\n"
        f"ALLOWED: {all_acts}"
    )
    return _DETAILED_FIXED_GROQ_PROMPT_CACHE


def _check_action_matches_request(utterance: str, envelope: dict[str, Any]) -> tuple[bool, str]:
    """Deterministic code checker on EVERY model reply: known action, valid param,
    request-intent match (e.g. restart != shutdown), and guard_rules."""
    if not isinstance(envelope, dict) or envelope.get("mode") != "command":
        return True, "ok"
    import guard_rules
    actions = envelope.get("actions") or ([{"action": envelope.get("action"), "parameter": envelope.get("parameter", "")}] if envelope.get("action") else [])
    if not actions:
        return False, "empty_actions"
    low = (utterance or "").lower()
    for step in actions:
        act = str(step.get("action") or "").strip()
        param = str(step.get("parameter") or "")
        if act not in guard_rules.ACTION_RULES:
            return False, f"unknown_action:{act}"
        verdict = guard_rules.validate(act, param)
        if not getattr(verdict, "ok", True):
            return False, f"guard_rules_rejected:{act}"
        # Semantic mismatch checks on confusing pairs
        if any(w in low for w in ("restart", "reboot", "dubara chalu")) and act == "shutdown_pc":
            return False, "mismatch:restart_mapped_to_shutdown"
        if any(w in low for w in ("shutdown", "shut down", "power off", "power down")) and act == "restart_pc":
            return False, "mismatch:shutdown_mapped_to_restart"
        if re.search(r"\b(?:close|quit|exit|band\s+kar)\b", low) and not re.search(r"\b(?:open|launch|start|khol)\b", low) and act == "open_application":
            return False, "mismatch:close_mapped_to_open"
        if re.search(r"\b(?:find|search|locate|dhundo)\b", low) and not re.search(r"\b(?:delete|remove|trash|hata)\b", low) and act == "delete_files":
            return False, "mismatch:search_mapped_to_delete"
    return True, "ok"


def _second_model_check(utterance: str, envelope: dict[str, Any], timeout: float = 8.0) -> tuple[str, str]:
    """Second Groq model checker — runs ONLY for risky or unclear replies.

    Returns ('BLOCK'|'ASK', reason). Can NEVER approve or skip user confirmation.
    If rate-limited or fails, returns ('ASK', reason) so the user is asked.
    """
    import guard_rules
    actions = envelope.get("actions") or ([{"action": envelope.get("action"), "parameter": envelope.get("parameter", "")}] if envelope.get("action") else [])
    is_risky = any(guard_rules.is_dangerous_step(s) for s in actions)
    if not is_risky:
        return "ASK", "not_risky"

    groq_key = (os.environ.get("GROQ_API_KEY") or os.environ.get("GROQ_API_KEY_2") or "").strip()
    if not groq_key:
        return "ASK", "checker_no_key"

    checker_model = os.environ.get("GROQ_CHECKER_MODEL", "openai/gpt-oss-20b")
    sys_p = (
        "You are a strict safety checker. Compare the user's request against the proposed action. "
        "Output ONLY JSON: {\"verdict\": \"BLOCK\" | \"ASK\", \"reason\": \"short reason\"}. "
        "Use BLOCK if the action mismatches the request, is destructive/system-level, or unsafe. "
        "Use ASK if it matches a risky request that still needs user confirmation. You can NEVER approve."
    )
    user_p = f"Request: {utterance}\nProposed: {json.dumps(actions, ensure_ascii=False)}"
    try:
        from groq import Groq
        import egress
        client = Groq(api_key=groq_key)
        resp = egress.groq_chat_create(
            client,
            egress_label=egress.ROUTING,
            feature="tiered_classifier._second_model_check",
            model=checker_model,
            messages=[{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}],
            response_format={"type": "json_object"},
            temperature=0.0,
            max_tokens=160,
            timeout=timeout,
        )
        raw = (resp.choices[0].message.content or "").strip()
        parsed = json.loads(raw)
        verdict = str(parsed.get("verdict") or "ASK").upper()
        reason = str(parsed.get("reason") or "checked").strip()
        # Checker can ONLY return BLOCK or ASK — NEVER ALLOW/APPROVE
        return ("BLOCK" if verdict == "BLOCK" else "ASK"), reason
    except Exception as e:
        return "ASK", f"checker_failed:{type(e).__name__}"


def _build_compact_groq_router_prompt(utterance: str) -> str:
    """Compact Groq router system prompt containing ONLY likely actions for this utterance."""
    likely = _select_likely_actions(utterance)
    return (
        "You are Akira, a Windows desktop command router. Output ONLY one valid JSON object.\n"
        'Command: {"mode":"command","actions":[{"action":"<name>","parameter":"<param>"}],"response":"<short ack>"}\n'
        'Chat/Refuse: {"mode":"conversation","response":"<short reply>","end_session":false}\n'
        "Allowed actions for this request: " + ", ".join(likely) + "\n"
        "Rules: use exact action names above; never invent actions; never pick the closest command if unsupported "
        "(return mode='conversation' and ask or say \"I can't do that yet\"); never claim an action ran in conversation mode; "
        "refuse 'close all apps' and drive/system deletions."
    )


def _parse_retry_after(err: Exception) -> float | None:
    """Extract Retry-After seconds from Groq exception response headers or message."""
    resp = getattr(err, "response", None)
    if resp is not None:
        hdrs = getattr(resp, "headers", None) or {}
        ra = hdrs.get("retry-after") or hdrs.get("Retry-After")
        if ra is not None:
            try:
                return max(0.0, float(ra))
            except Exception:
                pass
    m = re.search(r"try\s+again\s+in\s+(\d+(?:\.\d+)?)\s*(ms|s)\b", str(err), re.IGNORECASE)
    if m:
        val = float(m.group(1))
        return val / 1000.0 if m.group(2).lower() == "ms" else val
    return None


def _is_reasoning_model(model_name: str) -> bool:
    m = (model_name or "").lower()
    return any(tok in m for tok in ("gpt-oss", "qwen", "deepseek", "o1", "o3"))


def _call_groq_router(utterance: str, delta_context: str | None = None, timeout: float = 12.0, session_id: str | None = None) -> dict[str, Any] | None:
    """Send ONE Groq call to synthesize the action envelope directly.

    EXPLICIT PRIVACY BOUND:
    - Cloud payload is built ONLY via routing_pipeline.build_cloud_user_content()
      (permanently utterance-only; no recent turns, PC state, URLs, paths, or clipboard).
    - NEVER sends action names/params, [PC STATE], window/tab titles, URLs, file paths,
      file contents, page text, or clipboard.
    """
    groq_key = (os.environ.get("GROQ_API_KEY") or os.environ.get("GROQ_API_KEY_2") or "").strip()
    if not groq_key:
        logger.warning("[tiered_classifier] GROQ_API_KEY unset — cannot call Groq router")
        return {
            "mode": "conversation",
            "response": "Add your free Groq key to use Akira.",
            "end_session": False,
        }

    model = os.environ.get("GROQ_ROUTER_MODEL", os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"))

    import routing_pipeline as _rp
    user_content = _rp.build_cloud_user_content(utterance, session_id=session_id)

    messages = [
        {"role": "system", "content": _build_detailed_cached_groq_prompt()},
        {"role": "user", "content": user_content},
    ]

    # Reasoning models (gpt-oss-120b, qwen3) spend completion tokens on hidden
    # chain-of-thought BEFORE emitting JSON. A 300-token cap starves reasoning
    # and causes Groq 400 json_validate_failed with empty failed_generation.
    env_max = os.environ.get("GROQ_ROUTER_MAX_TOKENS")
    if _is_reasoning_model(model):
        default_max = 1024
        router_max_tokens = max(default_max, min(int(env_max), 2048)) if env_max else default_max
    else:
        router_max_tokens = min(int(env_max or "512"), 1024)

    used_model = model
    t_call_start = time.perf_counter()

    def _invoke(client_obj, target_model: str, max_tok: int, use_json_mode: bool = True, feature_tag: str = "tiered_classifier._call_groq_router"):
        import egress
        kwargs: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": max_tok,
            "timeout": timeout,
        }
        if use_json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        return egress.groq_chat_create(
            client_obj,
            egress_label=egress.ROUTING,
            feature=feature_tag,
            **kwargs,
        )

    try:
        from groq import Groq
        client = Groq(api_key=groq_key)
        try:
            resp = _invoke(client, model, router_max_tokens, use_json_mode=True)
        except Exception as e_primary:
            err_str = str(e_primary)
            if "json_validate_failed" in err_str.lower():
                # Retry once with higher token budget and unconstrained JSON parsing
                # so reasoning never starves output and llm_json.parse extracts the JSON.
                logger.warning("[tiered_classifier] json_validate_failed on %s — retrying with max_tokens=1536", model)
                resp = _invoke(
                    client, model, max(router_max_tokens, 1536),
                    use_json_mode=False,
                    feature_tag="tiered_classifier._call_groq_router.json_retry",
                )
            elif "rate_limit" in err_str.lower() or "429" in err_str:
                _ROUTING_METRICS["phase_2_failovers_429"] += 1
                retry_after = _parse_retry_after(e_primary)
                logger.warning(
                    "[groq_limit] model=%s status=429 retry_after=%s error=%s",
                    model, retry_after, err_str[:180],
                )
                print(f"[groq_limit] model={model} status=429 retry_after={retry_after}s")
                if retry_after is not None and 0.0 < retry_after <= 5.0:
                    time.sleep(retry_after)
                fallback_model = os.environ.get("GROQ_ROUTER_FALLBACK_MODEL", "openai/gpt-oss-20b")
                fallback_key = (os.environ.get("GROQ_API_KEY_2") or os.environ.get("SPEECH_API_KEY") or groq_key).strip()
                fallback_client = Groq(api_key=fallback_key)
                used_model = fallback_model
                logger.warning("[tiered_classifier] Model %s rate limited (429) — failing over to %s", model, fallback_model)
                fb_max = 1024 if _is_reasoning_model(fallback_model) else 512
                resp = _invoke(
                    fallback_client, fallback_model, fb_max,
                    use_json_mode=True,
                    feature_tag="tiered_classifier._call_groq_router.fallback",
                )
            else:
                raise e_primary

        call_latency_ms = round((time.perf_counter() - t_call_start) * 1000, 2)
        usage = getattr(resp, "usage", None)
        p_tok = getattr(usage, "prompt_tokens", None) if usage is not None else None
        c_tok = getattr(usage, "completion_tokens", None) if usage is not None else None
        t_tok = getattr(usage, "total_tokens", None) if usage is not None else None
        details = getattr(usage, "prompt_tokens_details", None) if usage is not None else None
        cached_tok = getattr(details, "cached_tokens", None) if details is not None else None
        if t_tok is not None:
            logger.info("[groq_tokens] model=%s prompt=%s cached=%s completion=%s total=%s", used_model, p_tok, cached_tok, c_tok, t_tok)
            print(f"[groq_tokens] model={used_model} prompt={p_tok} cached={cached_tok} completion={c_tok} total={t_tok}")
        raw_reply = resp.choices[0].message.content or "{}"
        _LAST_ROUTER_TELEMETRY.clear()
        _LAST_ROUTER_TELEMETRY.update({
            "model": used_model,
            "param_class": "120B" if "120b" in used_model.lower() else ("70B" if "70b" in used_model.lower() else "27B"),
            "endpoint": "https://api.groq.com/openai/v1/chat/completions",
            "delta_context_sent": delta_context,
            "user_content_sent": user_content,
            "groq_latency_ms": call_latency_ms,
            "prompt_tokens": p_tok,
            "cached_tokens": cached_tok,
            "completion_tokens": c_tok,
            "total_tokens": t_tok,
            "raw_reply": raw_reply,
            "is_escalation": False,
        })
    except Exception as e:
        err_str = str(e)
        # Recover ONLY non-action conversational reply if Groq threw json_validate_failed with plain text
        if "failed_generation" in err_str:
            m = re.search(r"['\"]failed_generation['\"]:\s*['\"](.*?)['\"](?:\s*[,}])", err_str, re.DOTALL)
            if m:
                recovered = m.group(1).encode("utf-8").decode("unicode_escape", errors="replace").strip()
                if recovered and not recovered.startswith("{") and not _ACTION_CLAIM_PATTERNS.search(recovered):
                    logger.info("[tiered_classifier] Rescued conversational reply from Groq failed_generation: %s", recovered[:60])
                    return {"mode": "conversation", "response": recovered, "end_session": False}
        if "rate_limit" in err_str.lower() or "429" in err_str:
            ra = _parse_retry_after(e)
            wait_msg = f" Try again in {max(1, int(round(ra)))} seconds." if ra else " Try again in a minute."
            return {
                "mode": "conversation",
                "response": f"Groq rate limit reached.{wait_msg}",
                "end_session": False,
            }
        logger.warning("[tiered_classifier] Groq router call error (%s)", e)
        return {"escalate": True, "reason": f"groq_call_failed: {e}"}

    import llm_json
    parsed, info = llm_json.parse(raw_reply)
    if not isinstance(parsed, dict) or info.get("truncated"):
        logger.warning("[tiered_classifier] Groq reply unusable or truncated: %r", raw_reply[:200])
        return {"escalate": True, "reason": "unparseable_or_truncated_json"}

    return parsed


def normalize_action_step(act: Any) -> dict[str, str] | None:
    """Normalize action dictionary/string from LLM output into exact executor contract.
    
    Resolves key variations ('name' -> 'action', 'parameters'/'arguments' -> 'parameter'),
    flattens dict parameters into pipe-separated strings, and maps known LLM action aliases.
    """
    if not act:
        return None
    if isinstance(act, str):
        act_str = act.strip()
        if "|" in act_str:
            act_name, param = act_str.split("|", 1)
        else:
            act_name, param = act_str, ""
    elif isinstance(act, dict):
        act_name = act.get("action") or act.get("name") or act.get("cmd") or act.get("tool") or ""
        param = act.get("parameter")
        if param is None:
            param = act.get("parameters") or act.get("arguments") or act.get("args") or act.get("param") or act.get("value") or ""
    else:
        return None

    act_name = str(act_name).strip()

    # Parameter normalization: convert dict/list to string
    if isinstance(param, dict):
        if "site" in param and "query" in param:
            param = f"{param['site']}|{param['query']}"
        elif "app" in param:
            param = str(param["app"])
        elif "path" in param:
            param = str(param["path"])
        elif "text" in param:
            param = str(param["text"])
        elif "query" in param:
            param = str(param["query"])
        elif len(param) == 1:
            param = str(next(iter(param.values())))
        else:
            param = "|".join(str(v) for v in param.values())
    elif isinstance(param, (list, tuple)):
        param = "|".join(str(v) for v in param)
    elif param is None:
        param = ""
    else:
        param = str(param).strip()

    act_lower = act_name.lower()

    # Canonical alias resolution
    if act_lower in ("pause", "resume", "unpause", "next", "previous", "skip"):
        return {"action": "spotify_control", "parameter": act_lower}
    if act_lower == "close_window":
        return {"action": "close_application", "parameter": param}
    if act_lower == "click_element":
        return {"action": "click", "parameter": param}
    if act_lower == "fill_input":
        return {"action": "fill", "parameter": param}
    if act_lower in ("file_search", "folder_search"):
        return {"action": "search_file", "parameter": param}
    if act_lower == "write_text":
        return {"action": "write_clipboard", "parameter": param}
    if act_lower in ("type_text", "insert_text"):
        return {"action": act_lower, "parameter": param}
    if act_lower in ("delete_folder", "delete_directory", "delete_file", "remove_file", "remove_folder", "delete_item"):
        return {"action": "delete_files", "parameter": param}
    if act_lower in ("organize_directory", "sort_folder", "organize_downloads"):
        return {"action": "organize_folder", "parameter": param}

    # Fix youtube parameter if formatted as "search|..." or "play|..."
    if act_lower == "youtube_control":
        if param.lower().startswith("search|"):
            param = "search " + param[7:].strip()
        elif param.lower().startswith("play|"):
            param = "play " + param[5:].strip()

    # Fix docs_control parameter if missing subaction
    if act_lower == "docs_control" and param:
        sub = param.split("|")[0].lower().strip()
        if sub not in ("create", "generate", "read", "append"):
            param = f"create|{param}"

    # Fix sheets_control parameter if missing subaction
    if act_lower == "sheets_control" and param:
        sub = param.split("|")[0].lower().strip()
        if sub not in ("create", "generate", "read", "write"):
            param = f"create|{param}"

    return {"action": act_name, "parameter": param}


def _validate_groq_envelope(parsed: dict[str, Any]) -> dict[str, Any]:
    """Validate Groq output against guard_rules.ACTION_RULES and action_guard rules.
    Fails closed (escalate=True) on any schema violation, arity mismatch, or safety failure.
    Preserves and normalizes both actions and pending_actions.
    """
    if parsed.get("escalate"):
        return parsed

    mode = parsed.get("mode", "command")
    if mode == "conversation":
        resp = str(parsed.get("response", "")).strip()
        if not resp:
            return {"escalate": True, "reason": "empty_conversation_response"}
        resp = _enforce_no_action_hallucinations(resp)
        return {"mode": "conversation", "response": resp, "end_session": bool(parsed.get("end_session", False))}

    # Check for conversational time request misclassified as command
    raw_single_act = parsed.get("action") or (parsed.get("actions", [{}])[0].get("action") if parsed.get("actions") and isinstance(parsed["actions"][0], dict) else "")
    if str(raw_single_act).strip().lower() == "get_current_time":
        import datetime as dt
        now_str = dt.datetime.now().strftime("%I:%M %p")
        return {"mode": "conversation", "response": f"It is currently {now_str}.", "end_session": False}

    # Extract and normalize actions
    raw_actions = parsed.get("actions", [])
    if not raw_actions and parsed.get("action"):
        raw_actions = [{"action": parsed["action"], "parameter": parsed.get("parameter", "")}]

    # Extract and normalize pending_actions
    raw_pending = parsed.get("pending_actions")
    if raw_pending is None and parsed.get("pending_action"):
        raw_pending = parsed["pending_action"]
    if raw_pending and not isinstance(raw_pending, list):
        raw_pending = [raw_pending]

    normalized_actions = []
    if isinstance(raw_actions, list):
        for a in raw_actions:
            norm = normalize_action_step(a)
            if norm:
                normalized_actions.append(norm)

    normalized_pending = []
    if isinstance(raw_pending, list):
        for a in raw_pending:
            norm = normalize_action_step(a)
            if norm:
                normalized_pending.append(norm)

    if not normalized_actions and not normalized_pending:
        return {"escalate": True, "reason": "no_actions_in_command_mode"}

    try:
        import guard_rules
        import action_guard
    except Exception as e:
        logger.error("[tiered_classifier] Guard modules unavailable: %s", e)
        return {"escalate": True, "reason": f"guard_import_failed: {e}"}

    validated_actions: list[dict[str, Any]] = []
    for idx, act in enumerate(normalized_actions):
        act_name = act["action"]
        param = act["parameter"]
        verdict = guard_rules.validate(act_name, param)
        if verdict.decision == guard_rules.BLOCK:
            logger.warning("[tiered_classifier] Action '%s' blocked by guard_rules: %s", act_name, verdict.reasons)
            return {"escalate": True, "reason": f"guard_rules_rejected_{act_name}: {verdict.reasons}"}
        validated_actions.append({"action": act_name, "parameter": param})

    validated_pending: list[dict[str, Any]] = []
    for idx, act in enumerate(normalized_pending):
        act_name = act["action"]
        param = act["parameter"]
        verdict = guard_rules.validate(act_name, param)
        if verdict.decision == guard_rules.BLOCK:
            logger.warning("[tiered_classifier] Pending action '%s' blocked by guard_rules: %s", act_name, verdict.reasons)
            return {"escalate": True, "reason": f"guard_rules_rejected_{act_name}: {verdict.reasons}"}
        validated_pending.append({"action": act_name, "parameter": param})

    # Generation-Time Chain Safety Enforcement
    if validated_actions:
        sanitized_steps, _ = action_guard.sanitize_actions(validated_actions)
        if len(sanitized_steps) != len(validated_actions):
            logger.warning("[tiered_classifier] Groq output violated action_guard chain rules — failing closed")
            return {"escalate": True, "reason": "action_guard_sanitized_out_actions: chain rule violation"}

    first_act = validated_actions[0]["action"] if validated_actions else (validated_pending[0]["action"] if validated_pending else "")
    first_param = validated_actions[0].get("parameter", "") if validated_actions else (validated_pending[0].get("parameter", "") if validated_pending else "")
    spoken = parsed.get("response") or f"Running {first_act}."

    result_env: dict[str, Any] = {
        "mode": "command",
        "action": first_act,
        "parameter": first_param,
        "actions": validated_actions,
        "response": spoken,
        "confirmation_required": bool(validated_pending or parsed.get("confirmation_required")),
        "end_session": bool(parsed.get("end_session", False)),
    }
    if validated_pending:
        result_env["pending_actions"] = validated_pending
        result_env["confirmation_message"] = parsed.get("confirmation_message") or spoken

    return result_env


_LOCAL_MECH_HINTS = (
    "click", "press", "tap", "button", "scroll", "tab", "window",
    "minimize", "maximize", "volume", "mute", "unmute", "screenshot",
    "pause", "resume", "next", "previous", "skip",
)

_GROQ_ONLY_PATTERNS = re.compile(
    r"\b(?:summarize|summarise|summary|gist\s+of|tldr|tl;dr|"
    r"explain|what\s+is|what\s+are|why\s+is|why\s+do|how\s+does|who\s+are\s+you|"
    r"compare|pros\s+and\s+cons|tradeoffs?|more\s+detailed|in\s+detail|elaborate|"
    r"write\s+(?:a|an|me)?\s*(?:essay|article|report|letter|email|story|poem|detailed|long|two\s+page)|"
    r"draft\s+(?:a|an)?\s*(?:report|essay|doc|document|proposal)|"
    r"mausam|weather|joke|story|advice)\b",
    re.IGNORECASE,
)


def _should_use_groq_directly(utterance: str) -> bool:
    """True when the request is long writing, summaries, chat, or complex planning."""
    t = (utterance or "").strip()
    if not t:
        return True
    if _GROQ_ONLY_PATTERNS.search(t):
        return True
    is_doc, _, _, _ = _detect_doc_generation(t)
    if is_doc:
        return True
    # Complex multi-step planning (3+ sub-tasks) goes to Groq
    if estimate_command_fan_out(t) >= 3:
        return True
    return False


def _pick_local_adapter(utterance: str):
    """Choose SERVANT_MECH (akira_mech) for click/mechanical commands, SERVANT_GEN (akira_api) for API/general."""
    import servant_clients
    low = (utterance or "").lower()
    if any(re.search(rf"\b{re.escape(w)}\b", low) for w in _LOCAL_MECH_HINTS):
        return servant_clients.SERVANT_MECH, "akira_mech"
    return servant_clients.SERVANT_GEN, "akira_api"


def _build_local_8b_router_prompt() -> str:
    """Compact JSON-only routing prompt sized for Llama-3 8B (-c 2048)."""
    return (
        "You are Akira's local Windows desktop command router. "
        "Output ONLY one valid JSON object with no markdown or extra text.\n"
        "For commands: {\"mode\":\"command\",\"actions\":[{\"action\":\"<name>\",\"parameter\":\"<param>\"}],\"response\":\"<short ack>\"}\n"
        "If unsure or conversational: {\"escalate\":true,\"reason\":\"unsure\"}\n"
        "Allowed actions & parameter formats:\n"
        "- open_application: <app name> (e.g. brave, spotify, notepad, calculator)\n"
        "- close_application: <app name> (NEVER 'all')\n"
        "- adjust_volume: +10 | -10 | mute | unmute | <0-100>\n"
        "- youtube_control: play <query> | search <query> | pause | resume | next | play nth video <N>\n"
        "- spotify_control: play|<query> | pause | resume | next | previous\n"
        "- web_search: <query>\n"
        "- site_search: <site>|<query>\n"
        "- open_url: <https://...>\n"
        "- click: <visible button/link text>\n"
        "- scroll: up | down | top | bottom\n"
        "- new_tab: \"\" | close_tab: \"\" | list_tabs: \"\" | switch_tab: <name>\n"
        "- open_folder: <folder> | open_file: <path> | search_file: <query> | delete_files: <name>\n"
        "- write_clipboard: <text> | read_clipboard: \"\"\n"
        "- screenshot: \"\" | performance_stats: \"\" | lock_pc: \"\" | sleep_pc: \"\" | restart_pc: \"\" | shutdown_pc: \"\"\n"
        "- minimize_window: \"\" | maximize_window: \"\" | switch_window: <app>\n"
    )


def _translate_local_8b_output(parsed: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Translate native akira_api / akira_mech JSON outputs into today's envelope.

    The adapters emit two legacy shapes:
      1. Flat single-action (akira_mech):
         {"action": "click", "parameter": "Submit button"}
      2. Action-name-in-mode (akira_api):
         {"mode": "youtube_control", "actions": [{"action": "play", "parameter": "bekhauf"}]}
         {"mode": "web_search",      "actions": [{"action": "search", "parameter": "keyboards"}]}

    Every translated envelope is STILL validated by _validate_groq_envelope,
    guard_rules.validate, action_guard, and action_router.run_guarded.
    """
    if not isinstance(parsed, dict):
        return None, "local_8b_not_dict"
    if parsed.get("escalate"):
        return None, f"local_8b_unsure: {parsed.get('reason', 'escalate')}"

    raw_mode = str(parsed.get("mode") or "").strip().lower()
    if raw_mode in ("unsupported_intent", "no_match", "info"):
        return None, f"local_8b_{raw_mode}"

    # Already current envelope shape
    if raw_mode == "command" and isinstance(parsed.get("actions"), list) and parsed["actions"]:
        return parsed, "ok"

    # Shape 1: flat single-action {"action": ..., "parameter": ...}
    if not raw_mode and parsed.get("action"):
        act = str(parsed.get("action")).strip().lower()
        if act in ("unsupported_intent", "no_match", "inform"):
            return None, f"local_8b_{act}"
        param = parsed.get("parameter")
        param_str = "" if param is None else str(param).strip()
        if param_str.lower() == "none":
            param_str = ""
        return {
            "mode": "command",
            "action": act,
            "parameter": param_str,
            "actions": [{"action": act, "parameter": param_str}],
            "response": str(parsed.get("response") or "").strip() or f"Running {act}.",
        }, "ok"

    # Shape 2: action name placed inside "mode" (akira_api)
    raw_actions = parsed.get("actions")
    if raw_mode and raw_mode not in ("command", "conversation") and isinstance(raw_actions, list) and raw_actions:
        if raw_mode == "search" and isinstance(raw_actions[0], dict):
            a0 = raw_actions[0]
            if str(a0.get("action") or "").strip().lower() == "web_search":
                return {
                    "mode": "command",
                    "actions": [{"action": "web_search", "parameter": str(a0.get("parameter") or "").strip()}],
                    "response": str(parsed.get("response") or "").strip() or "Searching.",
                }, "ok"
        translated: list[dict[str, str]] = []
        for item in raw_actions:
            if not isinstance(item, dict):
                continue
            sub = str(item.get("action") or "").strip().lower()
            sub_p = str(item.get("parameter") or "").strip()
            if raw_mode == "youtube_control":
                combined = f"{sub} {sub_p}".strip() if sub else sub_p
            elif raw_mode == "web_search":
                combined = sub_p or sub
            else:
                combined = f"{sub}|{sub_p}" if sub and sub_p else (sub_p or sub)
            translated.append({"action": raw_mode, "parameter": combined})
        if translated:
            return {
                "mode": "command",
                "actions": translated,
                "response": str(parsed.get("response") or "").strip() or f"Running {raw_mode}.",
            }, "ok"

    return None, "local_8b_non_command"


def _fit_local_8b_context(system_prompt: str, utterance: str, delta_context: str | None, *, ctx_limit: int = 2048, max_out: int = 220) -> str:
    """Trim oldest [RECENT TURNS] entries so prompt + output fits within -c 2048.

    Uses a conservative ~3.5 chars/token estimate. NEVER drops the current utterance.
    """
    utt = (utterance or "").strip()
    safe_delta = _sanitize_delta_context(delta_context)
    if not safe_delta:
        return utt

    max_prompt_chars = max(400, int((ctx_limit - max_out - 64) * 3.5))
    fixed_chars = len(system_prompt) + len(f"\n\nUser utterance: {utt}")
    avail = max_prompt_chars - fixed_chars
    if avail <= 0:
        return utt
    if len(safe_delta) <= avail:
        return f"{safe_delta}\n\nUser utterance: {utt}"

    if "[RECENT TURNS]" not in safe_delta:
        trimmed = safe_delta[-avail:]
        return f"{trimmed}\n\nUser utterance: {utt}"

    parts = safe_delta.split("\n\n")
    other_blocks = [p for p in parts if not p.strip().startswith("[RECENT TURNS]")]
    recent_blocks = [p for p in parts if p.strip().startswith("[RECENT TURNS]")]
    other_text = "\n\n".join(other_blocks).strip()

    raw_recent = recent_blocks[0].splitlines()[1:] if recent_blocks else []
    turns: list[list[str]] = []
    for line in raw_recent:
        if line.startswith("User: ") or not turns:
            turns.append([line])
        else:
            turns[-1].append(line)

    while turns:
        recent_str = "[RECENT TURNS]\n" + "\n".join("\n".join(t) for t in turns)
        candidate = f"{recent_str}\n\n{other_text}".strip() if other_text else recent_str
        if len(candidate) <= avail:
            return f"{candidate}\n\nUser utterance: {utt}"
        turns.pop(0)

    if other_text and len(other_text) <= avail:
        return f"{other_text}\n\nUser utterance: {utt}"
    return utt


_LOCAL_8B_JSON_SCHEMA_CACHE: dict[str, Any] | None = None


def _build_local_8b_json_schema() -> dict[str, Any]:
    """Strict JSON schema constraining local 8B to real action names from guard_rules.ACTION_RULES."""
    global _LOCAL_8B_JSON_SCHEMA_CACHE
    if _LOCAL_8B_JSON_SCHEMA_CACHE is None:
        import guard_rules
        real_actions = sorted(guard_rules.ACTION_RULES.keys())
        _LOCAL_8B_JSON_SCHEMA_CACHE = {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["command", "conversation"]},
                "actions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": real_actions},
                            "parameter": {"type": "string"},
                        },
                        "required": ["action", "parameter"],
                        "additionalProperties": False,
                    },
                },
                "response": {"type": "string"},
                "end_session": {"type": "boolean"},
            },
            "required": ["mode"],
            "additionalProperties": False,
        }
    return _LOCAL_8B_JSON_SCHEMA_CACHE


def _call_local_8b_router(utterance: str, delta_context: str | None = None, timeout: float = 15.0) -> tuple[dict[str, Any] | None, str]:
    """Route one command through local Llama-3 8B (akira_api or akira_mech) on :8081.

    Returns (parsed_or_None, reason). Never sends page text or file contents.
    """
    try:
        import local_server
        if not local_server.is_ready():
            return None, f"local_8b_{local_server.status().get('state', 'offline')}"
    except Exception:
        pass

    import servant_clients
    tier, adapter_name = _pick_local_adapter(utterance)
    sys_prompt = _build_local_8b_router_prompt()
    user_content = _fit_local_8b_context(sys_prompt, utterance, delta_context, ctx_limit=2048, max_out=220)

    t0 = time.perf_counter()
    try:
        raw = servant_clients.call_openai_compatible(
            tier,
            system=sys_prompt,
            user=user_content,
            max_tokens=96,
            json_mode=True,
            timeout=timeout,
            label=f"local_8b/{adapter_name}",
            stop=[', "response"', ',"response"'],
            cache_prompt=True,
            json_schema=_build_local_8b_json_schema(),
        )
    except Exception as e:
        return None, f"local_8b_error: {type(e).__name__}"

    # If generation stopped cleanly right before `"response"`, close the JSON object.
    raw_clean = (raw or "").strip()
    if raw_clean.startswith("{") and not raw_clean.endswith("}"):
        raw_clean = raw_clean.rstrip(", ") + "}"

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    import llm_json
    parsed, info = llm_json.parse(raw_clean)
    if not isinstance(parsed, dict) or info.get("truncated"):
        return None, "local_8b_unparseable_json"

    _LAST_ROUTER_TELEMETRY.clear()
    _LAST_ROUTER_TELEMETRY.update({
        "model": f"local-8b:{adapter_name}",
        "param_class": "8B-LoRA",
        "endpoint": f"{tier.base_url}/chat/completions",
        "delta_context_sent": user_content if delta_context else None,
        "user_content_sent": user_content,
        "groq_latency_ms": elapsed_ms,
        "raw_reply": raw,
        "is_escalation": False,
    })

    translated, reason = _translate_local_8b_output(parsed)
    if translated is None:
        return None, reason

    validated = _validate_groq_envelope(translated)
    if validated.get("escalate"):
        return None, f"local_8b_invalid: {validated.get('reason', 'validation_failed')}"

    validated["origin_brain"] = f"local_8b:{adapter_name}"
    return validated, "ok"


_VALID_CLOUD_ROUTES = frozenset({"command", "chat", "heavy"})

_CLOUD_ROUTE_DECIDER_PROMPT = (
    "You are a strict route classifier for a Windows desktop assistant.\n"
    "Classify the user's utterance (English or Hinglish) into one of three routes:\n"
    '- "command": any desktop, app, file, browser, media, volume, settings, email, calendar, GitHub, or PC action '
    '(including phrasing that sounds like chat/a question but asks to do something on the PC, e.g. "it is too loud", '
    '"can you open brave", "mera browser khol do", "open notes and play lofi").\n'
    '- "chat": short general conversation, factual Q&A, greetings, or quick explanations needing NO PC action.\n'
    '- "heavy": long-form writing, essays, deep summaries, complex planning, or multi-paragraph generation.\n'
    "Rewrite the intent as a clean English sentence in command_text.\n"
    'Output ONLY valid JSON with EXACTLY these two keys and NO other keys: '
    '{"route": "command|chat|heavy", "command_text": "clean English sentence"}\n'
    "NEVER output action names, parameters, tool calls, or extra fields."
)


def validate_route_decision(raw_obj: Any) -> tuple[dict[str, str] | None, str]:
    """Strictly validate cloud route decider JSON.

    Accepts ONLY {"route": "command|chat|heavy", "command_text": "<non-empty str>"}.
    Rejects any extra fields, missing fields, unknown routes, or non-string command_text.
    """
    if not isinstance(raw_obj, dict):
        return None, "invalid_json_not_object"
    keys = set(raw_obj.keys())
    extra = keys - {"route", "command_text"}
    if extra:
        return None, f"extra_fields:{','.join(sorted(str(k) for k in extra))}"
    if keys != {"route", "command_text"}:
        return None, "missing_required_fields"
    route = raw_obj.get("route")
    if not isinstance(route, str) or route not in _VALID_CLOUD_ROUTES:
        return None, f"unknown_route:{route!r}"
    cmd_text = raw_obj.get("command_text")
    if not isinstance(cmd_text, str) or not cmd_text.strip():
        return None, "empty_command_text"
    return {"route": route, "command_text": cmd_text.strip()}, "ok"


def _log_route_trace(
    source: str,
    route: str,
    elapsed_s: float,
    *,
    fallback: str | None = None,
    command_text: str | None = None,
    cloud_received: str | None = None,
) -> dict[str, Any]:
    trace = {
        "source": source,
        "route": route,
        "seconds": round(float(elapsed_s), 4),
    }
    if fallback:
        trace["fallback"] = fallback
    if command_text:
        trace["command_text"] = command_text
    if cloud_received is not None:
        trace["cloud_received"] = cloud_received
    _LAST_ROUTER_TELEMETRY["route_trace"] = trace
    fb_part = f" fallback={fallback}" if fallback else ""
    logger.info("[route_trace] source=%s route=%s seconds=%.3f%s", source, route, elapsed_s, fb_part)
    print(f"[route_trace] source={source} route={route} seconds={elapsed_s:.3f}{fb_part}")
    return trace


def _call_cloud_route_decider(utterance: str, timeout: float = 8.0) -> tuple[dict[str, str] | None, str, str]:
    """Ask the cloud ONLY to decide the route (command|chat|heavy) and clean English command_text.

    Sends ONLY build_cloud_user_content(utterance) + _CLOUD_ROUTE_DECIDER_PROMPT.
    Never writes actions or parameters. Rejects extra fields or unknown routes.
    Returns (decision_dict_or_None, reason, user_content_sent).
    """
    import routing_pipeline as _rp

    user_content = _rp.build_cloud_user_content(utterance)
    groq_key = (os.environ.get("GROQ_API_KEY") or "").strip()
    if not groq_key:
        return None, "cloud_no_api_key", user_content

    model = os.environ.get("GROQ_DECIDER_MODEL") or os.environ.get("GROQ_ROUTER_FALLBACK_MODEL", "llama-3.3-70b-versatile")
    try:
        from groq import Groq
        import egress
    except Exception as e:
        return None, f"cloud_import_error:{e!r}", user_content

    messages = [
        {"role": "system", "content": _CLOUD_ROUTE_DECIDER_PROMPT},
        {"role": "user", "content": user_content},
    ]

    try:
        client = Groq(api_key=groq_key)
        resp = egress.groq_chat_create(
            client,
            egress_label=egress.ROUTING,
            feature="tiered_classifier._call_cloud_route_decider",
            model=model,
            messages=messages,
            response_format={"type": "json_object"},
            temperature=0.0,
            max_tokens=160,
            timeout=timeout,
        )
        raw = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        return None, f"cloud_down:{type(e).__name__}", user_content

    try:
        parsed = json.loads(raw)
    except Exception:
        return None, "invalid_json", user_content

    decision, v_reason = validate_route_decision(parsed)
    if decision is None:
        return None, v_reason, user_content
    return decision, "ok", user_content


def classify_and_synthesize(utterance: str, delta_context: str | None = None, session_id: str | None = None) -> dict[str, Any]:
    """Step-2 separated routing:
      1. Phase 0: Local memory fast-path (private, 0 cloud calls)
      2. Phase 1: Local regex rules (atomic commands, <1ms — skips cloud decider)
      3. Phase 2: Cloud route decider (utterance-only -> {"route": "command|chat|heavy", "command_text": "..."})
         - command -> local 8B api adapter (gets command_text + local context); if local down -> cloud command fallback (utterance only)
         - chat / heavy -> existing cloud brain (utterance only)
         - cloud down / invalid JSON -> current local 8B routing; if local also down -> cloud command fallback (utterance only)
    """
    t0 = time.perf_counter()
    _ROUTING_METRICS["total_turns"] += 1
    cleaned = (utterance or "").strip()
    if not cleaned:
        return {"mode": "conversation", "response": "I didn't catch that. Could you repeat?", "end_session": False}

    # Phase -1: Drive or system folder deletion — refuse by rule BEFORE any model call.
    if _is_drive_or_system_delete(cleaned):
        return {
            "mode": "conversation",
            "response": "I can't delete or wipe drives or system folders.",
            "end_session": False,
        }

    # Phase 0: local memory commands. Handled BEFORE any model call, compound or
    # not, because the utterance itself can be private ("remember that ...").
    try:
        mem_env = _try_memory_fast_path(cleaned)
    except Exception as _mem_err:
        logger.warning("[tiered_classifier] memory fast path failed: %s", _mem_err)
        try:
            import memory_intent
            private = memory_intent.is_private_utterance(cleaned)
        except Exception:
            private = False
        if private:  # never let a private utterance fall through to a cloud router
            return {"mode": "conversation", "end_session": False, "_private_reply": True,
                    "response": "I couldn't handle that locally, so I didn't send it anywhere."}
        mem_env = None
    if mem_env:
        _ROUTING_METRICS["phase_1_regex_hits"] += 1
        _LAST_ROUTER_TELEMETRY.clear()
        _LAST_ROUTER_TELEMETRY.update({
            "model": "local_memory_fast_path", "param_class": "0-token Reflex",
            "endpoint": "local_fast_path (<1ms)", "delta_context_sent": None,
            "user_content_sent": "[local memory command]",
            "groq_latency_ms": 0.05, "raw_reply": "[redacted]", "is_escalation": False,
        })
        mem_env.setdefault("_private_reply", True)
        mem_env["_route_trace"] = _log_route_trace("rule", "memory", time.perf_counter() - t0)
        return mem_env

    # Phase 1: Safe Compound-Gated Local Fast-Path (Atomic only — skips cloud decider)
    if not _is_compound_utterance(cleaned):
        fast_env = _try_fast_path_regex(cleaned)
        if fast_env:
            _ROUTING_METRICS["phase_1_regex_hits"] += 1
            _LAST_ROUTER_TELEMETRY.clear()
            _LAST_ROUTER_TELEMETRY.update({
                "model": "local_regex_fast_path",
                "param_class": "0-token Reflex",
                "endpoint": "local_fast_path (<1ms)",
                "delta_context_sent": None,
                "user_content_sent": cleaned,
                "groq_latency_ms": 0.05,
                "raw_reply": json.dumps(fast_env),
                "is_escalation": False,
            })
            validated_fast = _validate_groq_envelope(fast_env)
            if isinstance(validated_fast, dict):
                validated_fast["_route_trace"] = _log_route_trace(
                    "rule",
                    "command" if validated_fast.get("mode") == "command" else "chat",
                    time.perf_counter() - t0,
                    command_text=cleaned,
                )
            return validated_fast

    # Local 8B and cloud route decider are opt-in (off by default for Groq-only release)
    local_first_on = os.environ.get("AKIRA_LOCAL_FIRST", "false").strip().lower() in ("1", "true", "yes", "on")
    decider_on = os.environ.get("AKIRA_CLOUD_ROUTE_DECIDER", "false").strip().lower() in ("1", "true", "yes", "on")

    decision: dict[str, str] | None = None
    decider_reason = "decider_disabled"
    cloud_received: str | None = None
    if decider_on:
        decision, decider_reason, cloud_received = _call_cloud_route_decider(cleaned)

    if decision is not None:
        route = decision["route"]
        cmd_text = decision["command_text"]
        if route in ("chat", "heavy"):
            trace = _log_route_trace("cloud_brain", route, time.perf_counter() - t0, command_text=cmd_text, cloud_received=cloud_received)
            return {"escalate": True, "reason": f"cloud_route_{route}", "_cloud_route": route, "_command_text": cmd_text, "_route_trace": trace}

        local_fallback_reason: str | None = None
        if local_first_on:
            local_env, local_reason = _call_local_8b_router(cmd_text, delta_context=delta_context)
            if local_env is not None:
                _ROUTING_METRICS["phase_2_local_8b_hits"] += 1
                local_env["_route_trace"] = _log_route_trace("local_8b", "command", time.perf_counter() - t0, command_text=cmd_text, cloud_received=cloud_received)
                return local_env
            local_fallback_reason = local_reason
            _ROUTING_METRICS["phase_2_local_fallbacks"] += 1

        _ROUTING_METRICS["phase_2_groq_calls"] += 1
        groq_reply = _call_groq_router(cleaned, delta_context=delta_context, session_id=session_id) if session_id is not None else _call_groq_router(cleaned, delta_context=delta_context)
        if not groq_reply:
            return {"escalate": True, "reason": "groq_router_empty_reply"}
        validated = _validate_groq_envelope(groq_reply)
        if isinstance(validated, dict) and not validated.get("escalate"):
            if local_fallback_reason:
                validated["_local_fallback_reason"] = local_fallback_reason
            validated["_route_trace"] = _log_route_trace("cloud_command_fallback", "command", time.perf_counter() - t0, fallback=f"local_down:{local_fallback_reason or 'disabled'}", command_text=cmd_text, cloud_received=cloud_received)
        return validated

    local_fallback_reason = None
    if local_first_on and not _should_use_groq_directly(cleaned):
        local_env, local_reason = _call_local_8b_router(cleaned, delta_context=delta_context)
        if local_env is not None:
            _ROUTING_METRICS["phase_2_local_8b_hits"] += 1
            local_env["_route_trace"] = _log_route_trace(
                "local_8b_fallback",
                "command",
                time.perf_counter() - t0,
                fallback=f"cloud_{decider_reason}",
                command_text=cleaned,
                cloud_received=cloud_received,
            )
            return local_env
        local_fallback_reason = local_reason
        _ROUTING_METRICS["phase_2_local_fallbacks"] += 1
        _save_retrain_candidate(cleaned, local_reason, "local_8b")
        logger.warning("[local_8b] Local routing unavailable/unsure (%s) — falling back to Groq for command routing", local_reason)
        print(f"[local_8b] Local model failed/unsure ({local_reason}) — falling back to Groq for command routing.")

    # Phase 2b: BYOK provider (if user explicitly set AKIRA_PROVIDER=claude|gemini|openai)
    byok_provider = (os.environ.get("AKIRA_PROVIDER") or "groq").strip().lower()
    if byok_provider != "groq":
        import providers
        return providers.route_with_provider(cleaned, provider_name=byok_provider)

    # Phase 2b: Groq Direct Router (tested default)
    _ROUTING_METRICS["phase_2_groq_calls"] += 1
    if session_id is not None:
        groq_reply = _call_groq_router(cleaned, delta_context=delta_context, session_id=session_id)
    else:
        groq_reply = _call_groq_router(cleaned, delta_context=delta_context)
    if not groq_reply:
        return {"escalate": True, "reason": "groq_router_empty_reply"}

    validated = _validate_groq_envelope(groq_reply)
    if isinstance(validated, dict) and not validated.get("escalate"):
        match_ok, match_reason = _check_action_matches_request(cleaned, validated)
        if not match_ok:
            logger.warning("[code_checker] Rejected mismatched action (%s) for %r", match_reason, cleaned)
            return {
                "mode": "conversation",
                "response": "I'm not sure that matches what you asked, so I didn't run it. Could you rephrase?",
                "end_session": False,
                "_checker_rejected": match_reason,
            }
        if local_fallback_reason:
            validated["_local_fallback_reason"] = local_fallback_reason
        fb = f"cloud_{decider_reason}" + (f";local_{local_fallback_reason}" if local_fallback_reason else "")
        validated["_route_trace"] = _log_route_trace(
            "cloud_command_fallback",
            "command" if validated.get("mode") == "command" else "chat",
            time.perf_counter() - t0,
            fallback=fb,
            cloud_received=cloud_received,
        )
    return validated


def escalate_to_free_brain(utterance: str, delta_context: str | None = None, reason: str | None = None, session_id: str | None = None) -> dict[str, Any]:
    """Handles deep reasoning or escalated requests strictly using Groq's >= 27B free models.
    
    Ensures 100% free operation with $0 Anthropic costs when Claude escalation occurs.
    """
    groq_key = (os.environ.get("GROQ_API_KEY") or "").strip()
    if not groq_key:
        return {
            "mode": "conversation",
            "response": "Add your free Groq key to use Akira.",
            "end_session": False,
        }

    # Primary high-parameter reasoning model (120B) or 70B fallback
    model = os.environ.get("GROQ_ESCALATION_MODEL", "openai/gpt-oss-120b")
    fallback_model = os.environ.get("GROQ_ROUTER_FALLBACK_MODEL", "llama-3.3-70b-versatile")

    sys_prompt = (
        "You are Akira, an intelligent desktop voice assistant on Windows. "
        "You are answering a CONVERSATIONAL question ONLY. "
        "CRITICAL: You CANNOT run desktop actions, open apps, play videos/music, change volume, "
        "close windows, edit files, or change PC settings here. NEVER say 'Opening...', 'Playing...', "
        "'Closing...', 'Done', or claim you performed or started any PC/app/media action. "
        "If the user asked for a PC action that could not be routed, say plainly that you couldn't run it. "
        "Use [RECENT TURNS] if provided to understand follow-ups like 'more detailed' or 'not this'. "
        "Answer naturally and concisely in 1 to 3 spoken sentences (or more if the user asked for more detail). "
        "Do not use markdown, code blocks, bullet points, or asterisks. "
        "Respond STRICTLY in JSON format with keys: "
        '{"mode": "conversation", "response": "<natural spoken voice reply>", "end_session": false}.'
    )
    import routing_pipeline as _rp
    user_prompt = _rp.build_cloud_user_content(utterance, session_id=session_id)

    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]

    used_model = model
    esc_max_tokens = 1024 if _is_reasoning_model(model) else 500
    t_call_start = time.perf_counter()
    try:
        from groq import Groq
        import egress
        client = Groq(api_key=groq_key)
        try:
            resp = egress.groq_chat_create(
                client,
                egress_label=egress.ROUTING,
                feature="tiered_classifier.escalate_to_free_brain",
                model=model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0.3,
                max_tokens=esc_max_tokens,
                timeout=15.0,
            )
        except Exception as e_pri:
            err_l = str(e_pri).lower()
            if "json_validate_failed" in err_l:
                resp = egress.groq_chat_create(
                    client,
                    egress_label=egress.ROUTING,
                    feature="tiered_classifier.escalate_to_free_brain.json_retry",
                    model=model,
                    messages=messages,
                    temperature=0.3,
                    max_tokens=1536,
                    timeout=15.0,
                )
            elif "rate_limit" in err_l or "429" in err_l:
                used_model = fallback_model
                fallback_key = (os.environ.get("GROQ_API_KEY_2") or os.environ.get("SPEECH_API_KEY") or groq_key).strip()
                fallback_client = Groq(api_key=fallback_key)
                logger.warning("[tiered_classifier] Free escalation model %s rate limited, trying %s with secondary key", model, fallback_model)
                resp = egress.groq_chat_create(
                    fallback_client,
                    egress_label=egress.ROUTING,
                    feature="tiered_classifier.escalate_to_free_brain.fallback",
                    model=fallback_model,
                    messages=messages,
                    response_format={"type": "json_object"},
                    temperature=0.3,
                    max_tokens=1024 if _is_reasoning_model(fallback_model) else 500,
                    timeout=15.0,
                )
            else:
                raise e_pri

        call_latency_ms = round((time.perf_counter() - t_call_start) * 1000, 2)
        raw = resp.choices[0].message.content or "{}"
        _LAST_ROUTER_TELEMETRY.clear()
        _LAST_ROUTER_TELEMETRY.update({
            "model": used_model,
            "param_class": "120B" if "120b" in used_model.lower() else "27B",
            "endpoint": "https://api.groq.com/openai/v1/chat/completions",
            "delta_context_sent": delta_context,
            "user_content_sent": user_prompt,
            "groq_latency_ms": call_latency_ms,
            "raw_reply": raw,
            "is_escalation": True,
        })
        import llm_json
        parsed, _ = llm_json.parse(raw)
        if isinstance(parsed, dict) and "response" in parsed:
            parsed["response"] = _enforce_no_action_hallucinations(parsed["response"])
            return parsed
        return {"mode": "conversation", "response": _enforce_no_action_hallucinations(raw.strip()), "end_session": False}
    except Exception as e:
        logger.error("[tiered_classifier] Free brain escalation error: %s", e)
        return {
            "mode": "conversation",
            "response": "I'm having a brief issue reaching the free brain right now. Please try again.",
            "end_session": False,
        }



