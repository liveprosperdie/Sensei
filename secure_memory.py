"""Encrypted short-term and long-term memory for Akira (secure-memory branch).

- Short-term: current session context in RAM, cleared on exit (atexit).
- Long-term: preferences (stated directly) and habits (learned ONLY after repeating >= 3x):
  favourite apps, sites, volume, language, routines.
- Encrypted at rest with AES-256-GCM; 256-bit key protected by OS keyring with
  Windows DPAPI fallback (never stored as plaintext).
- Never saves passwords, OTPs, PINs, card/ID numbers, API keys, or page/file contents;
  also provides redact_sensitive_for_log() for logs.
- Commands: "what do you remember", "forget X", "forget everything", "stop learning".
- Relevant-only cloud slice (max 3 items); habits NEVER skip confirmations.
"""

from __future__ import annotations

import atexit
import base64
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_MAGIC = b"AKSM"  # 4-byte file magic + 12-byte nonce + ciphertext
_KEYRING_SERVICE = "akira-secure-memory"
_KEYRING_USER = "master-key-v1"
HABIT_REPEAT_THRESHOLD = 3

# ── Sensitive data blocker & log redactor ────────────────────────────────────
_SENSITIVE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("password", re.compile(r"\b(?:password|passwd|passcode|pwd)\b", re.IGNORECASE)),
    ("otp_pin", re.compile(r"\b(?:otp|one[- ]time[- ]pass(?:code|word)|pin(?:\s+code|\s+number)?|cvv|cvc)\b", re.IGNORECASE)),
    ("secret_key", re.compile(r"\b(?:gsk_[A-Za-z0-9]{8,}|sk-[A-Za-z0-9\-]{8,}|AIza[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{10,}|bearer\s+[A-Za-z0-9._\-]{12,})", re.IGNORECASE)),
    ("card_number", re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
    ("ssn_id", re.compile(r"\b(?:\d{3}-\d{2}-\d{4}|\d{4}\s\d{4}\s\d{4}|[A-Z]{5}\d{4}[A-Z])\b")),
    ("id_keyword", re.compile(r"\b(?:aadhaar|aadhar|pan\s+number|passport\s+number|ssn|social\s+security|credit\s+card|debit\s+card|bank\s+account)\b", re.IGNORECASE)),
    ("untrusted_content", re.compile(r"<untrusted_external_context>|BEGIN\s+(?:RSA|OPENSSH|PRIVATE)\s+KEY", re.IGNORECASE)),
]


def contains_sensitive_data(text: str) -> tuple[bool, str | None]:
    """Return (True, reason) if text contains secrets, credentials, IDs, or pasted file/page dumps."""
    s = (text or "").strip()
    if not s:
        return False, None
    if len(s) > 240 or s.count("\n") >= 4:
        return True, "page_or_file_content"
    for label, pat in _SENSITIVE_PATTERNS:
        if pat.search(s):
            return True, label
    return False, None


def redact_sensitive_for_log(text: str) -> str:
    """Redact passwords, OTPs, PINs, card/ID numbers, API keys, and untrusted blocks from logs."""
    if not text:
        return ""
    out = re.sub(r"<untrusted_external_context>.*?</untrusted_external_context>", "[REDACTED_CONTENT]", text, flags=re.IGNORECASE | re.DOTALL)
    out = re.sub(r"\b(?:gsk_[A-Za-z0-9]+|sk-[A-Za-z0-9\-]+|AIza[A-Za-z0-9_\-]+|ghp_[A-Za-z0-9]+)\b", "[REDACTED_KEY]", out)
    out = re.sub(r"(?i)\b(password|passwd|passcode|otp|pin|cvv|ssn|aadhaar|aadhar|passport)\s*(?:is|=|:)?\s*\S+", r"\1=[REDACTED]", out)
    out = re.sub(r"\b(?:\d[ -]*?){13,19}\b", "[REDACTED_CARD]", out)
    out = re.sub(r"\b(?:\d{3}-\d{2}-\d{4}|\d{4}\s\d{4}\s\d{4}|[A-Z]{5}\d{4}[A-Z])\b", "[REDACTED_ID]", out)
    return out


# ── Key protection: OS keyring with Windows DPAPI fallback ───────────────────
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(raw: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("DPAPI only available on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DATA_BLOB(len(raw), in_buf)
    out_blob = _DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "akira-memory", None, None, None, 0, ctypes.byref(out_blob)):
        raise RuntimeError("CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(enc: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("DPAPI only available on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_buf = ctypes.create_string_buffer(enc, len(enc))
    in_blob = _DATA_BLOB(len(enc), in_buf)
    out_blob = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise RuntimeError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _load_or_create_key(dpapi_path: Path) -> bytes:
    """Retrieve or generate a 256-bit AES-GCM key protected by keyring or Windows DPAPI."""
    try:
        import keyring
        stored = keyring.get_password(_KEYRING_SERVICE, _KEYRING_USER)
        if stored:
            raw = base64.b64decode(stored)
            if len(raw) == 32:
                return raw
        new_key = os.urandom(32)
        keyring.set_password(_KEYRING_SERVICE, _KEYRING_USER, base64.b64encode(new_key).decode("ascii"))
        return new_key
    except Exception:
        pass

    # Fallback: Windows DPAPI-protected blob on disk (never plaintext)
    dpapi_path.parent.mkdir(parents=True, exist_ok=True)
    if dpapi_path.exists():
        return _dpapi_unprotect(dpapi_path.read_bytes())
    new_key = os.urandom(32)
    dpapi_path.write_bytes(_dpapi_protect(new_key))
    return new_key


# ── Short-term memory (RAM only, cleared on exit) ────────────────────────────
class ShortTermMemory:
    def __init__(self, max_turns: int = 8) -> None:
        self._lock = threading.Lock()
        self._max_turns = max_turns
        self._turns: list[dict[str, str]] = []

    def add(self, user_text: str, assistant_text: str) -> None:
        with self._lock:
            self._turns.append({
                "user": redact_sensitive_for_log(user_text),
                "assistant": redact_sensitive_for_log(assistant_text),
            })
            if len(self._turns) > self._max_turns:
                self._turns = self._turns[-self._max_turns:]

    def snapshot(self) -> list[dict[str, str]]:
        with self._lock:
            return list(self._turns)

    def clear(self) -> None:
        with self._lock:
            self._turns.clear()


_SHORT_TERM = ShortTermMemory()
atexit.register(_SHORT_TERM.clear)


def get_short_term() -> ShortTermMemory:
    return _SHORT_TERM


# ── Long-term encrypted memory (preferences + repeated habits) ───────────────
class SecureMemoryStore:
    def __init__(
        self,
        store_path: str | Path | None = None,
        *,
        key_bytes: bytes | None = None,
    ) -> None:
        base = Path(__file__).resolve().parent / "memory"
        self.store_path = Path(store_path) if store_path else (base / "secure_memory.enc")
        self.dpapi_key_path = self.store_path.with_suffix(".dpapi")
        self._key = key_bytes or _load_or_create_key(self.dpapi_key_path)
        self._lock = threading.Lock()
        self._data: dict[str, Any] = self._load()

    def _empty_state(self) -> dict[str, Any]:
        return {
            "version": 1,
            "learning_enabled": True,
            "first_run_notice_shown": False,
            "preferences": [],       # [{"category": str, "text": str, "ts": str}]
            "habits": {},            # {"app:brave": {"category": "app", "value": "brave", "count": 3, "learned": True}}
            "migrated_legacy": False,
        }

    def _load(self) -> dict[str, Any]:
        if not self.store_path.exists():
            return self._empty_state()
        blob = self.store_path.read_bytes()
        if len(blob) < 16 or blob[:4] != _MAGIC:
            raise ValueError("Corrupted encrypted memory file")
        nonce, ct = blob[4:16], blob[16:]
        pt = AESGCM(self._key).decrypt(nonce, ct, None)
        data = json.loads(pt.decode("utf-8"))
        base = self._empty_state()
        base.update(data)
        return base

    def _save(self) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        pt = json.dumps(self._data, ensure_ascii=False).encode("utf-8")
        nonce = os.urandom(12)
        ct = AESGCM(self._key).encrypt(nonce, pt, None)
        tmp = self.store_path.with_suffix(".tmp")
        tmp.write_bytes(_MAGIC + nonce + ct)
        os.replace(tmp, self.store_path)

    def first_run_notice(self) -> str | None:
        with self._lock:
            if self._data.get("first_run_notice_shown"):
                return None
            self._data["first_run_notice_shown"] = True
            self._save()
            return (
                "Note: Akira can remember preferences you state and learn repeated habits "
                "(encrypted locally on your PC). Say 'stop learning' or 'forget everything' anytime."
            )

    def set_learning(self, enabled: bool) -> str:
        with self._lock:
            self._data["learning_enabled"] = bool(enabled)
            self._save()
        return "Okay, I've stopped learning new habits." if not enabled else "Okay, habit learning is back on."

    def remember_preference(self, text: str, category: str = "preference") -> tuple[bool, str]:
        """Save a stated preference directly (refuses sensitive data)."""
        clean = (text or "").strip()
        is_sens, reason = contains_sensitive_data(clean)
        if is_sens:
            return False, f"I won't save sensitive information ({reason})."
        if not clean:
            return False, "Tell me what preference to remember."
        with self._lock:
            existing = [p["text"].lower() for p in self._data["preferences"]]
            if clean.lower() not in existing:
                self._data["preferences"].append({
                    "category": category,
                    "text": clean,
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                })
                self._save()
        return True, f"Got it, I'll remember: {clean}."

    def observe_habit(self, category: str, value: str) -> bool:
        """Record a usage signal; promote to a learned habit ONLY after repeating >= HABIT_REPEAT_THRESHOLD."""
        clean_val = (value or "").strip()
        if not clean_val or contains_sensitive_data(clean_val)[0]:
            return False
        with self._lock:
            if not self._data.get("learning_enabled", True):
                return False
            key = f"{category.strip().lower()}:{clean_val.lower()}"
            rec = self._data["habits"].get(key) or {
                "category": category.strip().lower(),
                "value": clean_val,
                "count": 0,
                "learned": False,
            }
            rec["count"] = int(rec["count"]) + 1
            if rec["count"] >= HABIT_REPEAT_THRESHOLD:
                rec["learned"] = True
            self._data["habits"][key] = rec
            self._save()
            return bool(rec["learned"])

    def what_do_you_remember(self) -> str:
        with self._lock:
            prefs = [p["text"] for p in self._data["preferences"]]
            learned = [
                f"{h['category']}: {h['value']}"
                for h in self._data["habits"].values()
                if h.get("learned")
            ]
        if not prefs and not learned:
            return "I don't have any saved preferences or learned habits yet."
        parts = []
        if prefs:
            parts.append("Preferences: " + "; ".join(prefs[:10]))
        if learned:
            parts.append("Learned habits: " + "; ".join(learned[:10]))
        return " ".join(parts)

    def open_readable_view(self) -> str:
        """Decrypt memory in RAM and return a readable view, leaving NO plain-text file on disk."""
        with self._lock:
            prefs = list(self._data["preferences"])
            habits = [h for h in self._data["habits"].values() if h.get("learned")]
            learning_on = bool(self._data.get("learning_enabled", True))
        lines = [
            "=== Akira Encrypted Memory (in-RAM view; no plain-text file written) ===",
            f"Habit learning: {'ON' if learning_on else 'OFF'}",
            f"Preferences ({len(prefs)}):",
        ]
        if prefs:
            for p in prefs:
                lines.append(f"  - [{p.get('category', 'pref')}] {p.get('text', '')}")
        else:
            lines.append("  (none)")
        lines.append(f"Learned habits ({len(habits)}):")
        if habits:
            for h in habits:
                lines.append(f"  - {h.get('category')}: {h.get('value')} (seen {h.get('count')}x)")
        else:
            lines.append("  (none)")
        return "\n".join(lines)

    def forget(self, query: str) -> tuple[int, str]:
        q = (query or "").strip().lower()
        if not q:
            return 0, "Tell me what you want me to forget."
        removed = 0
        with self._lock:
            before_p = len(self._data["preferences"])
            self._data["preferences"] = [
                p for p in self._data["preferences"] if q not in p["text"].lower() and q not in p["category"].lower()
            ]
            removed += before_p - len(self._data["preferences"])
            for k in list(self._data["habits"].keys()):
                h = self._data["habits"][k]
                if q in k or q in str(h.get("value", "")).lower():
                    del self._data["habits"][k]
                    removed += 1
            if removed:
                self._save()
        if removed:
            return removed, f"Forgot {removed} item(s) matching '{query}'."
        return 0, f"I didn't find anything saved matching '{query}'."

    def forget_everything(self) -> str:
        with self._lock:
            self._data["preferences"] = []
            self._data["habits"] = {}
            self._save()
        _SHORT_TERM.clear()
        return "Done — I've forgotten all saved preferences, habits, and session context."

    def relevant_for_request(self, utterance: str, max_items: int = 3) -> list[str]:
        """Return ONLY the 1-3 items relevant to this request (never the full store)."""
        q_toks = set(re.findall(r"[a-z0-9]+", (utterance or "").lower()))
        if not q_toks:
            return []
        scored: list[tuple[int, str]] = []
        with self._lock:
            for p in self._data["preferences"]:
                p_toks = set(re.findall(r"[a-z0-9]+", f"{p['category']} {p['text']}".lower()))
                overlap = len(q_toks & p_toks)
                if overlap > 0:
                    scored.append((overlap, p["text"]))
            for h in self._data["habits"].values():
                if not h.get("learned"):
                    continue
                label = f"favourite {h['category']}: {h['value']}"
                h_toks = set(re.findall(r"[a-z0-9]+", f"{h['category']} {h['value']}".lower()))
                overlap = len(q_toks & h_toks)
                if overlap > 0:
                    scored.append((overlap, label))
        scored.sort(key=lambda x: -x[0])
        return [item for _, item in scored[:max_items]]

    def migrate_plaintext_dir(self, legacy_dir: str | Path) -> int:
        """Safely migrate non-sensitive bullet entries from legacy plaintext memory/*.md files."""
        src = Path(legacy_dir)
        imported = 0
        candidates: list[Path] = []
        if (src / "core_profile.md").exists():
            candidates.append(src / "core_profile.md")
        notes = src / "notes"
        if notes.is_dir():
            candidates.extend(sorted(notes.glob("*.md")))

        for md_file in candidates:
            for ln in md_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                st = ln.strip().lstrip("-* ").strip()
                if not st or st.startswith("#"):
                    continue
                ok, _ = self.remember_preference(st, category=md_file.stem)
                if ok:
                    imported += 1
        with self._lock:
            self._data["migrated_legacy"] = True
            self._save()
        return imported
