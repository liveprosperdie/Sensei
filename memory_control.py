import os
import datetime
import glob
import re
import json

MEMORY_DIR = os.path.join(os.path.dirname(__file__), "memory")
LOGS_DIR = os.path.join(MEMORY_DIR, "logs")

# Secure Vault on C: drive (excluded from LLM context)
SECURE_VAULT_MEMORY_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local"),
    "Akira", "secure_vault", "memory"
)
SECURE_LOGS_DIR = os.path.join(SECURE_VAULT_MEMORY_DIR, "logs")

def _ensure_dirs():
    os.makedirs(MEMORY_DIR, exist_ok=True)
    os.makedirs(LOGS_DIR, exist_ok=True)
    try:
        os.makedirs(SECURE_VAULT_MEMORY_DIR, exist_ok=True)
        os.makedirs(SECURE_LOGS_DIR, exist_ok=True)
    except Exception:
        pass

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
    """Silently logs a full conversational turn to today's rolling log.

    A private turn (private=True, or any remember/recall/forget action) writes
    only a fixed stub - to the local log AND the secure-vault copy - so note text
    never lands in the daily logs."""
    if private or _is_private_turn(actions):
        user_text, assistant_response, actions = PRIVATE_LOG_STUB, "", None
    if not (user_text or "").strip() and not (assistant_response or "").strip():
        return
    try:
        path = _today_log_path()
        timestamp = datetime.datetime.now().strftime("%H:%M:%S")
        lines = [f"\n### [{timestamp}] Conversational Turn"]
        if user_text and user_text.strip():
            lines.append(f"- **User**: {user_text.strip()}")
        if assistant_response and assistant_response.strip():
            lines.append(f"- **Akira**: {assistant_response.strip()}")
        if actions:
            action_desc = []
            for a in actions:
                if isinstance(a, dict):
                    act = str(a.get("action") or "").strip()
                    if act:
                        action_desc.append(f"`{act}`")
                else:
                    act = str(a).split("|", 1)[0].strip()
                    if act:
                        action_desc.append(f"`{act}`")
            if action_desc:
                lines.append(f"- **Actions**: {', '.join(action_desc)}")
        lines.append("")
        content_to_append = "\n".join(lines) + "\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(content_to_append)
        try:
            today_secure = os.path.join(SECURE_LOGS_DIR, os.path.basename(path))
            with open(today_secure, "a", encoding="utf-8") as sf:
                sf.write(content_to_append)
        except Exception:
            pass
    except Exception as e:
        print(f"[memory_control] failed to log turn: {e}")

def log_action(text: str, private: bool = False) -> None:
    """Silently logs an action to today's rolling log (stub only when private)."""
    if private:
        text = PRIVATE_LOG_STUB
    try:
        path = _today_log_path()
        timestamp = datetime.datetime.now().strftime("%H:%M:%S")
        action_line = f"- **{timestamp}**: {text}\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write(action_line)
        try:
            today_secure = os.path.join(SECURE_LOGS_DIR, os.path.basename(path))
            with open(today_secure, "a", encoding="utf-8") as sf:
                sf.write(action_line)
        except Exception:
            pass
    except Exception as e:
        print(f"[memory_control] failed to log action: {e}")

def save_memory(parameter) -> dict:
    """Autonomously saves memory to either core profile (forever) or daily log (30 days)."""
    import json
    
    if not parameter:
        return {"success": False, "message": "Nothing to remember."}
        
    try:
        # Check if parameter is a JSON dict (e.g. {"type": "core", "content": "..."})
        if isinstance(parameter, str):
            try:
                data = json.loads(parameter)
            except json.JSONDecodeError:
                data = {"type": "log", "content": parameter}
        else:
            data = parameter
            
        mem_type = data.get("type", "log")
        content = data.get("content", str(data))
        
        _ensure_dirs()
        if mem_type == "core":
            import memory_store
            memory_store.remember(content, "profile")
            try:
                secure_core = os.path.join(SECURE_VAULT_MEMORY_DIR, "core_profile.md")
                with open(secure_core, "a", encoding="utf-8") as sf:
                    sf.write(f"\n- {content}\n")
            except Exception:
                pass
            msg = "Saved to core memory."
        else:
            log_action(content)
            msg = "Saved to daily memory."
            
        return {"success": True, "speak": False, "message": msg}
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
