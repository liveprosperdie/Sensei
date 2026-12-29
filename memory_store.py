"""memory_store.py — private, local-only memory in memory/notes/*.md.

One small markdown file per topic (profile.md, projects.md, preferences.md, ...).
Everything here is plain local file I/O with NO model call: recall is a
deterministic keyword/section match. Nothing in this module may ever be sent to
a non-local model; callers that build prompts must not read these files.

Layout (base dir = <repo>/memory, override with AKIRA_MEMORY_DIR for tests):
    memory/notes/<topic>.md      the notes (the ONLY place forget() may delete)
    memory/backup/               one-time backup of migrated legacy files
Legacy files memory/core_profile.md and memory/user_memory.md are COPIED into
notes/ on first use (backup kept, originals never modified or overwritten).
"""

import os
import re
import shutil
import threading
import time

# Fixed, content-free hint for cloud routing prompts. Never add memory content.
MEMORY_HINT = ("Local memory is ON: private notes stored on this device, never "
               "shared with you. Do not ask for or guess them. For 'remember X' "
               "or 'what do you remember', use the remember/recall actions.")

# Appended by local code to any reply built from recall().
PRIVATE_SUFFIX = "(from my private local memory)"

DEFAULT_TOPIC = "profile"
MAX_NOTE_CHARS = 500
_MAX_TOPIC_CHARS = 40

_lock = threading.RLock()

_STOPWORDS = frozenset((
    "a an the and or of to in on at for about is are was were be been am do does did "
    "you your i me my mine we our it its that this these those what whats which who "
    "remember recall know knew tell say said please akira sensei any anything thing "
    "things with from as by if so then than there their them they he she his her "
    "have has had can could would should will just"
).split())


# ── paths (always confined to memory/notes) ──────────────────────────────────

def _base_dir() -> str:
    return os.environ.get("AKIRA_MEMORY_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "memory")


def notes_dir() -> str:
    d = os.path.join(_base_dir(), "notes")
    os.makedirs(d, exist_ok=True)
    return d


def _sanitize_topic(topic: str | None) -> str:
    t = re.sub(r"[^a-z0-9_-]+", "-", (topic or "").strip().lower()).strip("-_")
    return t[:_MAX_TOPIC_CHARS] or DEFAULT_TOPIC


def _topic_path(topic: str) -> str:
    """Absolute path of a topic file; raises if it would leave memory/notes."""
    root = os.path.realpath(notes_dir())
    path = os.path.realpath(os.path.join(root, _sanitize_topic(topic) + ".md"))
    if os.path.commonpath([root, path]) != root or os.path.dirname(path) != root:
        raise ValueError("memory path escapes memory/notes")
    return path


# ── legacy migration (copy, never overwrite) ─────────────────────────────────

def _read_lines(path: str) -> list[str]:
    with open(path, "r", encoding="utf-8") as f:
        return f.read().splitlines()


def _backup(path: str) -> None:
    bdir = os.path.join(_base_dir(), "backup")
    os.makedirs(bdir, exist_ok=True)
    dest = os.path.join(bdir, os.path.basename(path) + ".bak")
    if os.path.exists(dest):
        dest = f"{dest}.{int(time.time())}"
    shutil.copy2(path, dest)


def migrate_legacy() -> list[str]:
    """Copy memory/core_profile.md -> notes/profile.md and user_memory.md ->
    notes/user_memory.md once. Existing note files are only appended to with
    lines they don't already contain. Returns the topics touched."""
    touched: list[str] = []
    nd = notes_dir()
    marker = os.path.join(nd, ".migrated")
    if os.path.exists(marker):
        return touched
    with _lock:
        for legacy, topic in (("core_profile.md", "profile"),
                              ("user_memory.md", "user_memory")):
            src = os.path.join(_base_dir(), legacy)
            if not os.path.isfile(src):
                continue
            try:
                _backup(src)
                lines = [ln for _, _, ln in _scan_lines(_read_lines(src))]
                dest = _topic_path(topic)
                have = set(t for _, _, t in _scan_file(dest)) if os.path.exists(dest) else set()
                new = [ln for ln in lines if ln not in have]
                if new:
                    _append_entries(dest, topic, new)
                    touched.append(topic)
            except Exception as e:  # never break startup over a migration
                print(f"[memory_store] migration of {legacy} skipped: {e!r}")
        try:
            with open(marker, "w", encoding="utf-8") as f:
                f.write("migrated\n")
        except OSError:
            pass
    return touched


# ── parsing ───────────────────────────────────────────────────────────────────

def _scan_lines(lines: list[str]):
    """Yield (line_index, heading, entry_text) for each memory entry line."""
    heading = ""
    for i, raw in enumerate(lines):
        s = raw.strip()
        if not s or s == "---":
            continue
        if s.startswith("## "):
            heading = s[3:].strip()
            continue
        if s.startswith("#"):
            continue
        if s.startswith("*") and s.endswith("*") and not s.startswith("* "):
            continue  # italic status lines such as "*Memory wiped.*"
        s = re.sub(r"^[-*]\s+", "", s).strip()
        if s:
            yield i, heading, s


def _scan_file(path: str):
    try:
        lines = _read_lines(path)
    except OSError:
        return []
    return list(_scan_lines(lines))


def _append_entries(path: str, topic: str, entries: list[str]) -> None:
    new_file = not os.path.exists(path)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        if new_file:
            f.write(f"# {topic.replace('-', ' ').title()}\n\n")
        for e in entries:
            f.write(f"- {e}\n")


def _tokens(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9']+", (text or "").lower()):
        w = w.strip("'")
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w and w not in _STOPWORDS:
            out.append(w)
    return out


def _topics_on_disk() -> list[str]:
    nd = notes_dir()
    return sorted(f[:-3] for f in os.listdir(nd)
                  if f.endswith(".md") and os.path.isfile(os.path.join(nd, f)))


# ── public API ────────────────────────────────────────────────────────────────

def list_topics() -> list[str]:
    migrate_legacy()
    return _topics_on_disk()


def count() -> int:
    migrate_legacy()
    return sum(len(_scan_file(_topic_path(t))) for t in _topics_on_disk())


def remember(text: str, topic: str = DEFAULT_TOPIC) -> dict:
    """Append one note to memory/notes/<topic>.md. Returns
    {"topic", "text", "duplicate"}. Raises ValueError on empty text."""
    clean = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f]", " ", text or "")).strip()
    clean = clean[:MAX_NOTE_CHARS]
    if not clean:
        raise ValueError("nothing to remember")
    migrate_legacy()
    t = _sanitize_topic(topic)
    with _lock:
        path = _topic_path(t)
        existing = {e.lower() for _, _, e in _scan_file(path)} if os.path.exists(path) else set()
        if clean.lower() in existing:
            return {"topic": t, "text": clean, "duplicate": True}
        _append_entries(path, t, [clean])
    return {"topic": t, "text": clean, "duplicate": False}


def _match(query: str):
    """All (score, topic, line_index, text) hits for a query, best first."""
    migrate_legacy()
    q = _tokens(query)
    hits = []
    order = 0
    for t in _topics_on_disk():
        path = _topic_path(t)
        try:
            lines = _read_lines(path)
        except OSError:
            continue
        for i, heading, text in _scan_lines(lines):
            order += 1
            if not q:
                hits.append((0, order, t, i, text))
                continue
            body = set(_tokens(text))
            meta = set(_tokens(heading)) | set(_tokens(t.replace("-", " ")))
            score = sum(2 if w in body else (1 if w in meta else 0) for w in set(q))
            if score:
                hits.append((score, order, t, i, text))
    if q:
        hits.sort(key=lambda h: (-h[0], h[1]))
    return hits


def recall(query: str = "", limit: int = 5) -> list[str]:
    """Deterministic keyword/section match. Returns up to `limit` snippets
    formatted "topic: text". An empty query returns the most recent notes."""
    hits = _match(query)
    if not _tokens(query):
        hits = hits[-limit:]
    return [f"{t}: {text}" for _, _, t, _, text in hits[:limit]]


def _match_all(query: str):
    """Hits where EVERY query keyword appears (topic/section names count).
    Deletion uses this stricter AND rule so "forget my locker code" cannot also
    delete an unrelated note that merely contains "code"."""
    q = set(_tokens(query))
    if not q:
        return []
    out = []
    for t in _topics_on_disk():
        try:
            lines = _read_lines(_topic_path(t))
        except OSError:
            continue
        for i, heading, text in _scan_lines(lines):
            have = set(_tokens(text)) | set(_tokens(heading)) | set(_tokens(t.replace("-", " ")))
            if q <= have:
                out.append((t, i, text))
    return out


def _scrub_targets() -> list[str]:
    """Other local files that can hold a copy of a remembered fact: today's and
    older daily logs, the secure-vault copies, and the legacy core_profile.md /
    user_memory.md that were migrated into notes/. memory/backup is NEVER listed."""
    base = _base_dir()
    files = [os.path.join(base, "core_profile.md"), os.path.join(base, "user_memory.md")]
    log_dirs = [os.path.join(base, "logs")]
    try:
        import memory_control
        files.append(os.path.join(memory_control.SECURE_VAULT_MEMORY_DIR, "core_profile.md"))
        log_dirs.append(memory_control.SECURE_LOGS_DIR)
    except Exception:
        pass
    for d in log_dirs:
        if os.path.isdir(d):
            files += [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith(".md")]
    return [f for f in files if os.path.isfile(f)]


def _scrub_lines(path: str, q: set, apply: bool) -> int:
    try:
        lines = _read_lines(path)
    except OSError:
        return 0
    drop = {i for i, _, text in _scan_lines(lines) if q <= set(_tokens(text))}
    if drop and apply:
        kept = [ln for i, ln in enumerate(lines) if i not in drop]
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(kept) + ("\n" if kept else ""))
    return len(drop)


def count_matches(query: str) -> int:
    """How many saved lines forget(query) would remove across notes, logs and
    mirrors (0 if the query has no usable keywords)."""
    q = set(_tokens(query))
    if not q:
        return 0
    migrate_legacy()
    return len(_match_all(query)) + sum(_scrub_lines(p, q, False) for p in _scrub_targets())


def forget(query: str) -> int:
    """Delete every saved line that contains all the query keywords: in
    memory/notes, in today's and older daily logs, in the secure-vault copies and
    in the legacy core_profile.md/user_memory.md. Never touches memory/backup. A
    query with no usable keywords deletes nothing. Returns the lines removed."""
    q = set(_tokens(query))
    if not q:
        return 0
    migrate_legacy()
    removed = 0
    with _lock:
        by_topic: dict[str, set[int]] = {}
        for t, i, _ in _match_all(query):
            by_topic.setdefault(t, set()).add(i)
        for t, idxs in by_topic.items():
            path = _topic_path(t)
            lines = _read_lines(path)
            kept = [ln for i, ln in enumerate(lines) if i not in idxs]
            removed += len(lines) - len(kept)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(kept) + ("\n" if kept else ""))
        for p in _scrub_targets():
            removed += _scrub_lines(p, q, True)
    return removed


def clear_all() -> int:
    """Remove every note file in memory/notes (used by 'wipe all memory')."""
    n = 0
    with _lock:
        for t in _topics_on_disk():
            os.remove(_topic_path(t))
            n += 1
    return n


def hint_if_enabled() -> str:
    """The fixed cloud-prompt hint, or "" when memory is off and empty."""
    try:
        import feature_flags
        if feature_flags.local_memory_enabled() or count() > 0:
            return MEMORY_HINT
    except Exception:
        pass
    return ""


# ── deterministic topic choice for "remember that ..." ───────────────────────

_PREF_RE = re.compile(r"\b(prefer|favou?rite|like|love|hate|dislike|enjoy|always|never)\b", re.I)
_PROJ_RE = re.compile(r"\b(project|working on|building|deadline|repo|app|startup|assignment)\b", re.I)


def infer_topic(text: str) -> str:
    if _PROJ_RE.search(text or ""):
        return "projects"
    if _PREF_RE.search(text or ""):
        return "preferences"
    return DEFAULT_TOPIC


# ── action handlers (called from executor._ACTION_MAP) ───────────────────────
# Results carry a "detail" stub: claude_handler.record_action_results prefers
# "detail" over "message", so the cloud history only ever sees the stub, never
# the note text. "private": True makes akira speak the reply with local TTS only
# and keep it out of the cached last-assistant-response.

def action_remember(parameter) -> dict:
    p = (parameter or "").strip() if isinstance(parameter, str) else ""
    topic, text = None, p
    if "|" in p:
        head, rest = p.split("|", 1)
        if len(head.split()) <= 3:
            topic, text = head, rest
    if not text.strip():
        return {"success": False, "message": "What should I remember?"}
    topic = _sanitize_topic(topic) if topic and topic.strip() else infer_topic(text)
    try:
        res = remember(text, topic)
    except Exception as e:
        return {"success": False, "message": f"I couldn't save that: {e}"}
    msg = "I already have that noted." if res["duplicate"] else "Got it, I'll remember that."
    return {"success": True, "speak": True, "message": msg, "private": True,
            "detail": f"remember: saved to local memory ({res['topic']})"}


def action_recall(parameter) -> dict:
    q = (parameter or "").strip() if isinstance(parameter, str) else ""
    try:
        snippets = recall(q)
    except Exception as e:
        return {"success": False, "message": f"I couldn't read my notes: {e}"}
    if snippets:
        spoken = "; ".join(s.split(": ", 1)[-1] for s in snippets)
        msg = f"Here's what I remember: {spoken}. {PRIVATE_SUFFIX}"
    else:
        msg = f"I don't have anything saved about that. {PRIVATE_SUFFIX}"
    n = len(snippets)
    return {"success": True, "speak": True, "message": msg, "private": True,
            "detail": f"recall: {n} note{'s' if n != 1 else ''} found"}


def action_forget(parameter) -> dict:
    """Non-destructive handoff for forget: locates matching note file(s) and opens
    File Explorer so the user can edit or delete them. Never deletes."""
    q = (parameter or "").strip() if isinstance(parameter, str) else ""
    if not _tokens(q):
        return {"success": False, "private": True,
                "message": "Tell me which saved note you want to locate — I can open its file in File Explorer for you."}
    migrate_legacy()
    matching_files: list[str] = []
    with _lock:
        seen_topics: list[str] = []
        for t, _idx, _text in _match_all(q):
            if t not in seen_topics:
                seen_topics.append(t)
        matching_files = [_topic_path(t) for t in seen_topics]
    if not matching_files:
        return {
            "success": True, "speak": True, "private": True,
            "message": "I didn't find any matching notes. Ask 'what do you remember' to check your saved notes.",
            "detail": "forget: 0 matches",
        }
    if len(matching_files) > 1:
        names = ", ".join(os.path.basename(p) for p in matching_files[:6])
        return {
            "success": False, "speak": True, "private": True, "ambiguous": True,
            "matches": matching_files[:6],
            "message": f"That matched {len(matching_files)} note files: {names}. Which one should I open in File Explorer?",
            "detail": f"forget: {len(matching_files)} files matched",
        }
    target = os.path.normpath(matching_files[0])
    if os.environ.get("AKIRA_HEADLESS_TEST") != "1":
        try:
            import subprocess
            if os.name == "nt":
                subprocess.Popen(["explorer.exe", f"/select,{target}"])
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(target)])
        except Exception:
            pass
    return {
        "success": True, "speak": True, "handoff": True, "private": True,
        "targets": [target],
        "message": (
            f"I don't delete saved notes directly — I've opened File Explorer and selected "
            f"{os.path.basename(target)}. Press Delete if you want it gone (you can delete it yourself)."
        ),
        "detail": "forget: handoff opened",
    }

