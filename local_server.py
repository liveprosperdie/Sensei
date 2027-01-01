"""local_server.py — Background lifecycle manager for local Llama-3 8B multi-LoRA server.

Launches llama-server.exe with -ngl 20 on 127.0.0.1:8081 in the background,
tracks loading / ready / failed status, and cleanly terminates the process on
Python exit (atexit). Never kills an externally-started server.
"""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import threading
import time
from typing import Any

import requests

_ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = int(os.environ.get("AKIRA_LOCAL_PORT", "8081"))
DEFAULT_NGL = int(os.environ.get("AKIRA_LOCAL_NGL", "20"))
DEFAULT_CTX = int(os.environ.get("AKIRA_LOCAL_CTX", "2048"))
IDLE_UNLOAD_SECONDS = 300.0  # Unload llama-server after 5 idle minutes

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_owned: bool = False
_state: str = "stopped"   # stopped | loading | ready | failed
_last_error: str | None = None
_started_at: float | None = None
_last_used_at: float | None = None
_idle_timer: threading.Timer | None = None
_ready_event = threading.Event()
_atexit_registered: bool = False


def touch_activity(idle_seconds: float = IDLE_UNLOAD_SECONDS) -> None:
    """Record click usage and reset the 5-minute idle unload timer."""
    global _last_used_at, _idle_timer
    with _lock:
        _last_used_at = time.time()
        if _idle_timer is not None:
            _idle_timer.cancel()
        if idle_seconds > 0:
            _idle_timer = threading.Timer(idle_seconds, _idle_unload_check)
            _idle_timer.daemon = True
            _idle_timer.start()


def _idle_unload_check() -> None:
    with _lock:
        last = _last_used_at or 0.0
        idle_for = time.time() - last
    if idle_for >= IDLE_UNLOAD_SECONDS - 1.0:
        print(f"[local_8b] Idle for {idle_for:.0f}s — unloading llama-server.")
        stop()


def ensure_running_for_click(
    *,
    port: int = DEFAULT_PORT,
    ngl: int = DEFAULT_NGL,
    ctx: int = DEFAULT_CTX,
    timeout: float = 90.0,
) -> bool:
    """Load llama-server on demand ONLY when a click needs it; auto-unloads after 5 idle minutes."""
    if is_ready(port=port):
        touch_activity()
        return True
    prev = os.environ.get("AKIRA_LOCAL_FIRST")
    os.environ["AKIRA_LOCAL_FIRST"] = "true"
    try:
        start_background(port=port, ngl=ngl, ctx=ctx, ready_timeout=timeout)
        ok = wait_until_ready(timeout=timeout)
        if ok:
            touch_activity()
        return ok
    finally:
        if prev is None:
            os.environ.pop("AKIRA_LOCAL_FIRST", None)
        else:
            os.environ["AKIRA_LOCAL_FIRST"] = prev


def _base_url(port: int = DEFAULT_PORT) -> str:
    return f"http://127.0.0.1:{port}"


def find_llama_binary() -> str | None:
    found = shutil.which("llama-server.exe") or shutil.which("llama-server")
    if found:
        return found
    for rel in (
        os.path.join("llama_cpp", "llama-server.exe"),
        os.path.join("Akira", "llama-server.exe"),
        "llama-server.exe",
    ):
        cand = os.path.join(_ROOT, rel)
        if os.path.isfile(cand):
            return cand
    return None


def find_model_and_loras() -> tuple[str | None, list[str]]:
    model_path = None
    for rel in (
        os.path.join("Akira", "Llama-3-8B-Instruct.Q4_K_M.gguf"),
        "Llama-3-8B-Instruct.Q4_K_M.gguf",
    ):
        cand = os.path.join(_ROOT, rel)
        if os.path.isfile(cand):
            model_path = cand
            break
    if not model_path:
        return None, []
    mdir = os.path.dirname(model_path)
    # Order MUST match servant_clients.py LoRA indices: 0=guard, 1=api, 2=mech
    loras = []
    for fname in ("akira_guard.gguf", "akira_api.gguf", "akira_mech.gguf"):
        p = os.path.join(mdir, fname)
        if os.path.isfile(p):
            loras.append(p)
    return model_path, loras


def build_command(
    *,
    port: int = DEFAULT_PORT,
    ngl: int = DEFAULT_NGL,
    ctx: int = DEFAULT_CTX,
) -> tuple[list[str] | None, str | None]:
    binary = find_llama_binary()
    if not binary:
        return None, "llama-server.exe not found on PATH or in Akira/ or llama_cpp/"
    model_path, loras = find_model_and_loras()
    if not model_path:
        return None, "Llama-3-8B-Instruct.Q4_K_M.gguf not found in Akira/ or repo root"
    cmd = [binary, "--model", model_path]
    for lp in loras:
        cmd.extend(["--lora", lp])
    if loras:
        cmd.append("--lora-init-without-apply")
    cmd.extend([
        "--no-repack",
        "-ngl", str(ngl),
        "-c", str(ctx),
        "-np", "1",
        "--host", "127.0.0.1",
        "--port", str(port),
    ])
    return cmd, None


def _probe_health(port: int = DEFAULT_PORT, timeout: float = 1.5) -> bool:
    base = _base_url(port)
    for ep in ("/health", "/v1/models"):
        try:
            r = requests.get(f"{base}{ep}", timeout=timeout)
            if r.status_code == 200:
                if ep == "/health":
                    try:
                        body = r.json()
                        if body.get("status") == "loading model":
                            return False
                    except Exception:
                        pass
                return True
        except Exception:
            pass
    return False


def status() -> dict[str, Any]:
    with _lock:
        pid = _proc.pid if _proc is not None and _proc.poll() is None else None
        return {
            "state": _state,
            "owned": _owned,
            "pid": pid,
            "port": DEFAULT_PORT,
            "ngl": DEFAULT_NGL,
            "error": _last_error,
        }


def is_ready(port: int = DEFAULT_PORT) -> bool:
    global _state
    with _lock:
        if _state == "ready":
            if _proc is None or _proc.poll() is None:
                return True
    if _probe_health(port=port, timeout=0.6):
        with _lock:
            _state = "ready"
            _ready_event.set()
        return True
    return False


def start_background(
    *,
    port: int = DEFAULT_PORT,
    ngl: int = DEFAULT_NGL,
    ctx: int = DEFAULT_CTX,
    ready_timeout: float = 90.0,
) -> dict[str, Any]:
    """Start llama-server in the background with -ngl 20 (only when AKIRA_LOCAL_FIRST=true).

    Disabled by default for the Groq-only release so llama-server is never started.
    """
    global _proc, _owned, _state, _last_error, _started_at, _atexit_registered

    if os.environ.get("AKIRA_LOCAL_FIRST", "false").strip().lower() not in ("1", "true", "yes", "on"):
        with _lock:
            _state = "disabled"
            _last_error = "local LLM disabled (AKIRA_LOCAL_FIRST=false)"
        return status()

    if _probe_health(port=port, timeout=0.8):
        with _lock:
            _state = "ready"
            _last_error = None
            _ready_event.set()
        print(f"[local_8b] status=ready (already running on 127.0.0.1:{port})")
        return status()

    with _lock:
        if _state == "loading" and _proc is not None and _proc.poll() is None:
            return status()
        cmd, err = build_command(port=port, ngl=ngl, ctx=ctx)
        if err or not cmd:
            _state = "failed"
            _last_error = err or "cannot build llama-server command"
            _ready_event.set()
            print(f"[local_8b] status=failed ({_last_error})")
            return status()

        _state = "loading"
        _last_error = None
        _started_at = time.monotonic()
        _ready_event.clear()
        print(f"[local_8b] status=loading (-ngl {ngl}, port {port})...")
        try:
            _proc = subprocess.Popen(
                cmd,
                cwd=_ROOT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
            )
            _owned = True
        except Exception as e:
            _proc = None
            _owned = False
            _state = "failed"
            _last_error = f"spawn failed: {e}"
            _ready_event.set()
            print(f"[local_8b] status=failed ({_last_error})")
            return status()

        if not _atexit_registered:
            atexit.register(stop)
            _atexit_registered = True

    def _watcher():
        global _state, _last_error
        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            with _lock:
                p = _proc
            if p is None:
                return
            rc = p.poll()
            if rc is not None:
                with _lock:
                    _state = "failed"
                    _last_error = f"llama-server exited early (code {rc})"
                    _ready_event.set()
                print(f"[local_8b] status=failed ({_last_error})")
                return
            if _probe_health(port=port, timeout=1.0):
                elapsed = round(time.monotonic() - (_started_at or time.monotonic()), 1)
                with _lock:
                    _state = "ready"
                    _last_error = None
                    _ready_event.set()
                print(f"[local_8b] status=ready ({elapsed}s, port {port}, -ngl {ngl})")
                return
            time.sleep(0.5)
        with _lock:
            if _state == "loading":
                _state = "failed"
                _last_error = f"timed out waiting for 127.0.0.1:{port}/health after {ready_timeout:.0f}s"
                _ready_event.set()
                print(f"[local_8b] status=failed ({_last_error})")

    threading.Thread(target=_watcher, name="local_8b_watcher", daemon=True).start()
    return status()


def wait_until_ready(timeout: float = 90.0) -> bool:
    """Wait until the background startup reaches ready or failed. Returns True if ready."""
    _ready_event.wait(timeout=timeout)
    with _lock:
        return _state == "ready"


def stop() -> None:
    """Terminate the llama-server process if we spawned it."""
    global _proc, _owned, _state
    with _lock:
        p = _proc
        owned = _owned
        _proc = None
        _owned = False
        if owned:
            _state = "stopped"
            _ready_event.clear()
    if p is not None and owned and p.poll() is None:
        try:
            p.terminate()
            p.wait(timeout=3.0)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        print("[local_8b] status=stopped (closed llama-server)")
