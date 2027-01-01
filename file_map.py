"""Lightweight incremental user-folder file map -> memory/file_map.md.

- Stores ONLY file names and paths from the user's standard folders
  (Desktop, Documents, Downloads, Pictures, Music, Videos).
- Skips system, hidden, and dependency folders (.git, node_modules, __pycache__,
  venv, sensei_env, AppData, Windows, Program Files, etc.).
- Updates ONLY when files change, in a low-priority background thread.
- Gitignored (under memory/) and NEVER sent to any cloud model.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Iterable

DEFAULT_MAP_PATH = Path(__file__).resolve().parent / "memory" / "file_map.md"

SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".idea", ".vscode", ".cache", ".pytest_cache", ".mypy_cache",
    "node_modules", "__pycache__", "venv", ".venv", "env", "sensei_env", "site-packages",
    "dist", "build", "target", "bin", "obj", "$recycle.bin", "system volume information",
    "appdata", "windows", "program files", "program files (x86)", "programdata",
})

_DEFAULT_USER_SUBFOLDERS = ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos")
_last_snapshot: dict[str, tuple[float, int]] = {}
_lock = threading.Lock()
_bg_thread: threading.Thread | None = None
_stop_event = threading.Event()


def default_user_roots() -> list[Path]:
    home = Path.home()
    return [home / name for name in _DEFAULT_USER_SUBFOLDERS if (home / name).is_dir()]


def _should_skip_dir(name: str) -> bool:
    low = name.strip().lower()
    return not low or low.startswith(".") or low in SKIP_DIRS


def scan_user_files(roots: Iterable[Path] | None = None, *, max_files: int = 10000) -> dict[str, tuple[float, int]]:
    """Return {full_path: (mtime, size)} for files in user folders, skipping hidden/system/dep dirs."""
    scan_roots = list(roots) if roots is not None else default_user_roots()
    found: dict[str, tuple[float, int]] = {}
    for root in scan_roots:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not _should_skip_dir(d)]
            for fn in filenames:
                if fn.startswith("."):
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                    found[full] = (st.st_mtime, st.st_size)
                except OSError:
                    continue
                if len(found) >= max_files:
                    return found
            time.sleep(0)  # yield CPU for low-priority background scanning
    return found


def update_file_map(
    roots: Iterable[Path] | None = None,
    out_path: Path | str | None = None,
    *,
    force: bool = False,
) -> tuple[bool, int]:
    """Incrementally update memory/file_map.md ONLY when files changed.

    Returns (written: bool, file_count: int).
    """
    global _last_snapshot
    target = Path(out_path) if out_path else DEFAULT_MAP_PATH
    current = scan_user_files(roots)
    with _lock:
        if not force and current == _last_snapshot and target.exists():
            return False, len(current)
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# Akira Local File Map (names & paths only — never sent to cloud)",
            f"# Total files: {len(current)}",
            "",
        ]
        for full_path in sorted(current.keys()):
            lines.append(f"- {os.path.basename(full_path)} | {full_path}")
        tmp = target.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, target)
        _last_snapshot = current
        return True, len(current)


def start_background_updater(interval_s: float = 120.0, roots: Iterable[Path] | None = None, out_path: Path | str | None = None) -> None:
    """Start low-priority background thread that incrementally refreshes memory/file_map.md."""
    global _bg_thread
    if _bg_thread is not None and _bg_thread.is_alive():
        return
    _stop_event.clear()

    def _loop() -> None:
        while not _stop_event.is_set():
            try:
                update_file_map(roots=roots, out_path=out_path)
            except Exception:
                pass
            _stop_event.wait(interval_s)

    _bg_thread = threading.Thread(target=_loop, name="akira-file-map", daemon=True)
    _bg_thread.start()


def stop_background_updater() -> None:
    _stop_event.set()
