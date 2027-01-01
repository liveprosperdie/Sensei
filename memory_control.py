import os
import datetime
import glob
import re
import json

MEMORY_DIR = os.path.join(os.path.dirname(__file__), "memory")
LOGS_DIR = os.path.join(MEMORY_DIR, "logs")

# Kept as path constant for legacy compatibility/tests; never written to by Akira.
SECURE_VAULT_MEMORY_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
    "Akira", "secure_vault", "memory"
)
SECURE_LOGS_DIR = os.path.join(SECURE_VAULT_MEMORY_DIR, "logs")

def _ensure_dirs():
    os.makedirs(MEMORY_DIR, exist_ok=True)

def _today_log_path() -> str:
    _ensure_dirs()
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    return os.path.join(LOGS_DIR, f"{today}.md")

PRIVATE_LOG_STUB = "[private memory turn]"
_MEMORY_ACTIONS = frozenset({"remember", "recall", "forget"})


def _is_private_turn(actions: list | None) -> bool:
    for a in actions or []:
        name = a.get("action") if isinstance(a, dict) else a
        if name in _MEMORY_ACTIONS:
            return True
    return False


def log_turn(user_text: str, assistant_response: str, actions: list | None = None,
             private: bool = False) -> None:
    """Record current turn in RAM short-term memory only (redacted, cleared on exit).

    Writes NO plain-text daily logs and NO %LOCALAPPDATA% copy.
    """
    if private or _is_private_turn(actions):
        user_text, assistant_response = PRIVATE_LOG_STUB, ""
    if not (user_text or "").strip() and not (assistant_response or "").strip():
        return
    try:
        import secure_memory as sm
        sm.get_short_term().add(user_text or "", assistant_response or "")
    except Exception as e:
        print(f"[memory_control] failed to record short-term turn: {e}")


def log_action(text: str, private: bool = False) -> None:
    """Record action in RAM short-term memory only (no plain-text disk log)."""
    if private:
        text = PRIVATE_LOG_STUB
    try:
        import secure_memory as sm
        sm.get_short_term().add("", text or "")
    except Exception as e:
        print(f"[memory_control] failed to record short-term action: {e}")


def save_memory(parameter) -> dict:
    """Saves stated memory encrypted inside memory/secure_memory.enc (no plain-text or %LOCALAPPDATA% copy)."""
    if not parameter:
        return {"success": False, "message": "Nothing to remember."}
    try:
        if isinstance(parameter, str):
            try:
                data = json.loads(parameter)
            except json.JSONDecodeError:
                data = {"type": "preference", "content": parameter}
        else:
            data = parameter

        mem_type = str(data.get("type", "preference"))
        content = str(data.get("content", str(data)))
        import secure_memory as sm
        ok, msg = sm.SecureMemoryStore().remember_preference(content, category=mem_type)
        return {"success": ok, "speak": False, "message": msg}
    except Exception as e:
        return {"success": False, "message": f"Failed to save memory: {e}"}

def search_memory(query: str) -> dict:
    """Searches past daily logs for the query."""
    if not query:
        return {"success": False, "message": "You must provide a search query."}
    
    _ensure_dirs()
    log_files = sorted(glob.glob(os.path.join(LOGS_DIR, "*.md")), reverse=True)
    
    hits = []
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    
    for file_path in log_files:
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                content = f.read()
                if pattern.search(content):
                    date_str = os.path.basename(file_path).replace(".md", "")
                    hits.append(f"--- LOG: {date_str} ---\n{content.strip()}")
        except Exception:
            continue
            
    if not hits:
        return {"success": True, "speak": True, "message": f"I couldn't find anything matching '{query}' in your past memory logs."}
    
    # Return the last 3 days of hits to avoid blowing up the context window
    combined = "\n\n".join(hits[:3])
    msg = f"I found some matches in your memory logs:\n\n{combined}"
    return {"success": True, "speak": True, "message": msg}

def _open_in_explorer(path: str, select_file: bool = False) -> None:
    if os.environ.get("AKIRA_HEADLESS_TEST") == "1":
        return
    try:
        import subprocess
        norm = os.path.normpath(path)
        if os.name == "nt":
            if select_file:
                subprocess.Popen(["explorer.exe", f"/select,{norm}"])
            else:
                subprocess.Popen(["explorer.exe", norm])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(norm) if select_file else norm])
    except Exception as e:
        print(f"[memory_control] Explorer handoff error: {e}")


def forget_today() -> dict:
    """Non-destructive handoff: locates today's log file and opens it in Explorer."""
    path = _today_log_path()
    if os.path.exists(path):
        _open_in_explorer(path, select_file=True)
        return {
            "success": True,
            "speak": True,
            "handoff": True,
            "targets": [path],
            "message": (
                f"I don't delete memory logs directly — I've opened File Explorer and selected "
                f"{os.path.basename(path)}. Press Delete if you want it gone (you can delete it yourself)."
            ),
        }
    return {
        "success": True,
        "speak": True,
        "message": "There are no memory logs saved for today. I can open your memory folder if you'd like to review older logs.",
    }


def wipe_all_memory() -> dict:
    """Non-destructive handoff: opens the memory directory in File Explorer instead of deleting."""
    os.makedirs(MEMORY_DIR, exist_ok=True)
    _open_in_explorer(MEMORY_DIR, select_file=False)
    return {
        "success": True,
        "speak": True,
        "handoff": True,
        "targets": [MEMORY_DIR],
        "message": (
            f"I don't wipe memory history directly — I've opened your memory folder ({MEMORY_DIR}) "
            f"in File Explorer. Press Delete if you want it gone (you can delete it yourself)."
        ),
    }
