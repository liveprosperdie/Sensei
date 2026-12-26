"""memory_intent.py — local-only phrase understanding for the memory commands.

Pure regex, no model, no I/O. Used by tiered_classifier (Tier 0) and akira to
decide, BEFORE any cloud call, whether an utterance is a remember / recall /
forget command or contains sensitive content that must never leave the device.
"""

import re

_LEAD_RE = re.compile(
    r"^(?:(?:hey|ok|okay)[\s,]+)?(?:(?:akira|sensei)[\s,:]+)?"
    r"(?:(?:please|can\s+you|could\s+you|would\s+you|will\s+you)[\s,]+)*", re.I)

# "save this file" / "store this document" must NOT be read as a memory command.
_NOT_MEMORY_OBJECT = (r"(?!(?:file|document|doc|page|image|picture|photo|tab|workbook|sheet|"
                      r"presentation|project|as|to\s+(?:desktop|downloads|documents|drive))\b)")

_FLAGS = re.I | re.S

REMEMBER = tuple(re.compile(p, _FLAGS) for p in (
    r"remember\s+(?:that\s+|this[:,]?\s+)?(.+)",
    r"note\s+down\s+(?:that\s+|this[:,]?\s+)?(.+)",
    r"note\s+that\s+(.+)",
    r"(?:take|make)\s+a\s+(?:quick\s+)?note(?:\s+(?:that|of)|[:,])?\s+(.+)",
    r"jot\s+down\s+(?:that\s+|this[:,]?\s+)?(.+)",
    r"(?:save|store)\s+(?:this|that|it)\s+(?:to|in)\s+(?:my\s+|your\s+)?memory[:,]?\s*(?:that\s+)?(.+)",
    r"(?:save|store)\s+(?:to|in)\s+(?:my\s+|your\s+)?memory[:,]?\s*(?:that\s+)?(.+)",
    r"(?:save|store)\s+(?:this|that)[:,]\s*(.+)",
    r"(?:save|store)\s+(?:this|that)\s+" + _NOT_MEMORY_OBJECT + r"(.+)",
    r"(?:don'?t|do\s+not)\s+forget\s+(?:that\s+)?(.+)",
    r"keep\s+in\s+mind\s+(?:that\s+)?(.+)",
    r"bear\s+in\s+mind\s+(?:that\s+)?(.+)",
    r"memori[sz]e\s+(?:this[:,]?\s+|that\s+)?(.+)",
    r"(?:make\s+)?a\s+mental\s+note\s+(?:that\s+|of\s+|to\s+)?(.+)",
    r"for\s+future\s+reference[,:]?\s+(.+)",
))

_ABOUT = r"(?:\s+(?:about|on|regarding)\s+(.+))?"
RECALL = tuple(re.compile(p, _FLAGS) for p in (
    r"what\s+did\s+i\s+(?:tell|say\s+to|ask)\s+you\s+(?:about|regarding)\s+(.+)",
    r"what\s+do\s+you\s+know\s+about\s+(?:me|myself)" + _ABOUT,
    r"what\s+do\s+you\s+know\s+about\s+my\s+(.+)",
    r"what(?:'s|\s+is|\s+do\s+you\s+have)\s+(?:in|saved\s+in|stored\s+in)\s+(?:your|my)\s+memory" + _ABOUT,
    r"(?:show|read)\s+(?:me\s+)?(?:my|your)\s+(?:saved\s+)?(?:notes|memory)" + _ABOUT,
    r"what\s+(?:do|did|can)\s+you\s+remember" + _ABOUT,
    r"what\s+have\s+you\s+(?:remembered|saved|noted)" + _ABOUT,
    r"do\s+you\s+remember\s+(?:anything\s+)?(?:about\s+)?(.+)",
    r"recall(?:\s+my)?(?:\s+notes?)?(?:\s+(?:about|on|regarding))?\s*(.*)",
))

FORGET = tuple(re.compile(p, _FLAGS) for p in (
    r"forget\s+(?:about\s+|that\s+)?(.+)",
    r"erase\s+(?:from\s+)?(?:my\s+|your\s+)?memory[:,]?\s*(?:about\s+|of\s+)?(.+)",
    r"erase\s+(?:what\s+you\s+(?:know|remember)\s+about\s+|my\s+notes?\s+(?:about|on)\s+)(.+)",
    r"remove\s+(?:this\s+|that\s+|it\s+)?from\s+(?:my\s+|your\s+)?memory[:,]?\s*(.+)",
    r"remove\s+(.+?)\s+from\s+(?:my\s+|your\s+)?memory",
    r"delete\s+(?:my|the)\s+notes?\s+(?:about|on|regarding)\s+(.+)",
))

# ── sensitive content ────────────────────────────────────────────────────────
_CRED_NOUNS = (
    r"pass(?:word|code|phrase)s?|pin(?:\s+(?:code|number))?|otp|"
    r"one[- ]time\s+(?:password|code)|cvv|cvc|card\s+number|"
    r"(?:credit|debit)\s+card(?:\s+number)?|api[\s_-]?keys?|secrets?|"
    r"secret\s+key|private\s+key|ssh\s+key|seed\s+phrase|mnemonic|"
    r"ssn|social\s+security(?:\s+number)?|bank\s+account(?:\s+number)?|"
    r"account\s+number|(?:2fa|mfa|verification)\s+code|"
    r"(?:auth(?:entication)?|access|bearer)\s+token"
)
_SENSITIVE_RE = re.compile(
    r"(?:"
    r"\b(?:" + _CRED_NOUNS + r")\s*(?:is|are|=|:)\s*\S+|"
    r"\b(?:pin|otp|cvv|cvc)\s+\d{3,}\b|"
    r"\bpassword\s+(?!(?:manager|reset|recovery|policy|rules?|strength|help)\b)[A-Za-z0-9!@#$%^&*_\-]{4,}|"
    r"\b(?:remember|memori[sz]e|save|store|note|jot)\b[^.?!]{0,40}\b(?:" + _CRED_NOUNS + r")\b|"
    r"\b(?:sk|gsk|ghp|xox[bap]|AIza|AKIA)[-_A-Za-z0-9]{10,}\b"
    r")",
    re.I,
)
_LONG_DIGITS_RE = re.compile(r"\b\d{6,}\b|\b(?:\d[ -]?){13,19}\b")
_TOKEN_RE = re.compile(r"\b(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{20,}\b")
_NOT_SENSITIVE_RE = re.compile(
    r"\b(?:password\s+manager|1password|authenticator(?:\s+app)?|"
    r"forgot(?:ten)?\s+(?:my\s+)?password|secret\s+santa|card\s+game|"
    r"(?:set\s+up|configure|create|generate|get|how\s+to\s+\w+|reset|change|update|manage)\s+"
    r"(?:my\s+|an?\s+|the\s+)?(?:api[\s_-]?key|password|pin|passcode|ssh[\s_-]?key)s?\s*$)\b",
    re.I,
)
_INTENT_WORD_RE = re.compile(
    r"\b(?:remember|memori[sz]e|note|save|store|jot|keep\s+in\s+mind|bear\s+in\s+mind|"
    r"don'?t\s+forget|do\s+not\s+forget|write\s+(?:it\s+)?down|keep\s+track)\b", re.I)

_BOUNDARY_RE = re.compile(r"\s*,?\s*\b(?:and\s+then|and\s+also|and|then|also)\b[\s,]*", re.I)

SENSITIVE_REPLY = ("That looks sensitive, so I kept it on this device. "
                   "Say 'remember that ...' if you want me to save it.")


def clean(text: str) -> str:
    t = (text or "").strip()
    t = _LEAD_RE.sub("", t, count=1).strip()
    return re.sub(r"[.?!\s]+$", "", t).strip()


def parse_memory_clause(text: str):
    """("remember"|"recall"|"forget", argument) when the WHOLE clause is a
    memory command, else None. recall's argument may be ""."""
    t = clean(text)
    if not t:
        return None
    for rx in REMEMBER:
        m = rx.fullmatch(t)
        if m and (m.group(1) or "").strip():
            return "remember", m.group(1).strip()
    for rx in RECALL:
        m = rx.fullmatch(t)
        if m:
            return "recall", (m.group(1) or "").strip() if m.lastindex else ""
    for rx in FORGET:
        m = rx.fullmatch(t)
        if m and (m.group(1) or "").strip():
            return "forget", m.group(1).strip()
    return None


_STARTS_MEMORY_RE = re.compile(
    r"^(?:remember|note\s+down|note\s+that|(?:take|make)\s+a\s+(?:quick\s+)?note|jot\s+down|"
    r"(?:save|store)\s+(?:this|that)(?::|\s+" + _NOT_MEMORY_OBJECT + r")|"
    r"(?:save|store)\s+(?:to|in)\s+(?:my\s+|your\s+)?memory|"
    r"(?:don'?t|do\s+not)\s+forget|keep\s+in\s+mind|bear\s+in\s+mind|"
    r"memori[sz]e|(?:make\s+)?a\s+mental\s+note|for\s+future\s+reference)\b",
    re.I,
)


def split_compound_utterance(text: str):
    """(head_clause_or_None, intent, argument) or None.

    If the utterance STARTS with a memory command (remember/note down/save this/...),
    the whole utterance is treated as the memory text and NEVER split or sent to
    the cloud. Only splits when the memory clause is a trailing clause after a
    non-memory task clause.
    """
    t = clean(text)
    whole = parse_memory_clause(t)
    if whole:
        return None, whole[0], whole[1]
    if _STARTS_MEMORY_RE.match(t):
        return None, "remember", t
    for m in _BOUNDARY_RE.finditer(t):
        head, tail = t[:m.start()].strip(), t[m.end():].strip()
        if not head:
            continue
        if parse_memory_clause(head) or _STARTS_MEMORY_RE.match(head):
            return None
        parsed = parse_memory_clause(tail)
        if parsed:
            return head, parsed[0], parsed[1]
    return None


split_for_memory = split_compound_utterance


def is_sensitive(text: str) -> bool:
    t = text or ""
    if _NOT_SENSITIVE_RE.search(t):
        return False
    return bool(_SENSITIVE_RE.search(t) or _LONG_DIGITS_RE.search(t) or _TOKEN_RE.search(t))


def has_intent_word(text: str) -> bool:
    return bool(_INTENT_WORD_RE.search(text or ""))


def is_private_utterance(text: str) -> bool:
    """True when the utterance is a memory command or contains sensitive content;
    callers use this to keep it away from every cloud path and from the observer."""
    try:
        return split_for_memory(text) is not None or is_sensitive(text)
    except Exception:
        return True

