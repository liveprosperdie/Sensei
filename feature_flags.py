"""feature_flags.py — env switches for features that are cut by default.

Flags are read at CALL time (not import time) so tests and a restarted .env can
flip them. Nothing here imports another Akira module.

AKIRA_ENABLE_OBSIDIAN   default "0"  — Obsidian vault integration (obsidian_control,
                                       focus mode, note context). Code stays in the
                                       repo; only the wiring is switched off.
AKIRA_LOCAL_MEMORY      default "1"  — local private memory (memory_store.py).
"""

import os

OBSIDIAN_DISABLED_MESSAGE = ("Obsidian is disabled in this build. "
                             "Set AKIRA_ENABLE_OBSIDIAN=1 to turn it back on.")

_TRUE = ("1", "true", "yes", "on")


def _flag(name: str, default: str) -> bool:
    return (os.environ.get(name, default) or default).strip().lower() in _TRUE


def obsidian_enabled() -> bool:
    return _flag("AKIRA_ENABLE_OBSIDIAN", "0")


def local_memory_enabled() -> bool:
    return _flag("AKIRA_LOCAL_MEMORY", "1")


def strip_obsidian_lines(text: str) -> str:
    """Drop every line that mentions Obsidian from a line-oriented prompt.

    No-op when Obsidian is enabled. Used for prompts built from one-line string
    fragments (gemini_head's routing prompt), where each fragment is a line.
    """
    if obsidian_enabled():
        return text
    return "\n".join(ln for ln in text.split("\n") if "obsidian" not in ln.lower())

