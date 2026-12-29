"""github_auth.py — GitHub App device flow, keyring token storage, and action policy.

No client secret or private key is ever used or stored.
Uses GITHUB_APP_CLIENT_ID and GITHUB_APP_SLUG from config.py (env-overridable).
Stores and refreshes user-to-server tokens in the OS keyring.
GITHUB_TOKEN env var is supported ONLY as a developer fallback when no keyring
session exists.

Never logs, prints, or returns raw tokens in errors or status output.

Terminal CLI:
    python -m github_auth connect
    python -m github_auth disconnect
    python -m github_auth status
"""

from __future__ import annotations

import json
import os
import sys
import time
import webbrowser
from typing import Any, Callable

import requests

import config

KEYRING_SERVICE = "akira.github"
KEYRING_ACCOUNT = "oauth_bundle"

DEVICE_CODE_URL = "https://github.com/login/device/code"
TOKEN_URL = "https://github.com/login/oauth/access_token"
API_BASE = "https://api.github.com"

# Refresh access token this many seconds before expiry.
REFRESH_SKEW_SECONDS = 60.0

# ── Operation Policy ─────────────────────────────────────────────────────────
# Allow only: read, branches, commits to non-main branches, issues, and PRs.
# Block everything else (fail-closed) and require confirmation for every write.

READ_ACTIONS = frozenset({
    "search repos", "search repo", "search",
    "open repo", "open repository", "open result",
    "view file", "view issues", "view pull requests", "view prs",
    "read readme", "summarize repo", "summarise repo",
    "repo notes", "generate notes", "architecture notes",
    "write notes", "document repo",
    "clone repo",
    "list branches", "view branches",
    "status", "get repo",
})

WRITE_ACTIONS = frozenset({
    "create branch",
    "commit", "commit file", "update file", "create file",
    "create issue", "comment issue", "close issue",
    "create pull request", "update pull request", "close pull request",
})

COMMIT_ACTIONS = frozenset({"commit", "commit file", "update file", "create file"})

PROTECTED_BRANCHES = frozenset({"main", "master"})

BLOCKED_ACTIONS = frozenset({
    "merge pull request",
    "delete branch",
    "delete repo", "delete repository",
    "push", "force push",
    "star repo", "unstar repo",
    "fork repo",
})


def _normalize_action(action: str | None) -> str:
    return (action or "").strip().lower().replace("_", " ")


def _extract_target_branch(parameter: str | None) -> str:
    """Extract target branch for commit actions (expected: 'branch|path|...' or 'branch')."""
    if not parameter:
        return ""
    return parameter.split("|")[0].strip().lower()


def check_operation(
    action: str | None,
    parameter: str | None = None,
    *,
    default_branch: str | None = None,
) -> tuple[bool, bool, str]:
    """Check whether a GitHub operation is allowed under Akira's policy.

    Returns (allowed, needs_confirmation, reason).
    - Reads: allowed=True, needs_confirmation=False
    - Allowed writes (branches, non-main commits, issues, PRs):
      allowed=True, needs_confirmation=True
    - Commits to main/master/default branch, blocked actions, or unknown actions:
      allowed=False, needs_confirmation=False
    """
    act = _normalize_action(action)
    if act in READ_ACTIONS:
        return True, False, "read operation allowed"

    if act in BLOCKED_ACTIONS:
        return False, False, (
            f"GitHub action '{act}' is blocked by policy. "
            f"Instead, I can read repos, create branches, commit to non-main branches, or open issues and pull requests."
        )

    if act in COMMIT_ACTIONS:
        branch = _extract_target_branch(parameter)
        if not branch:
            return False, False, "Commit blocked: specify a non-main target branch (e.g. 'feature-x')."
        protected = set(PROTECTED_BRANCHES)
        if default_branch:
            protected.add(default_branch.strip().lower())
        if branch in protected:
            return False, False, (
                f"Commit blocked: direct commits to '{branch}' are not allowed. "
                f"Instead, I can create a feature branch, commit there, and open a pull request."
            )
        return True, True, f"commit to branch '{branch}' requires confirmation"

    if act in WRITE_ACTIONS:
        return True, True, f"GitHub write '{act}' requires confirmation"

    return False, False, (
        f"GitHub action '{act or 'unknown'}' is not allowed by policy. "
        f"Instead, I can read repos, create branches, commit to non-main branches, or open issues and pull requests."
    )


def is_write_action(action: str | None) -> bool:
    """True if the action is an allowed write that requires confirmation."""
    return _normalize_action(action) in WRITE_ACTIONS


# ── Config Helpers (read live env with config defaults) ──────────────────────

def get_client_id() -> str:
    return config.get_str("GITHUB_APP_CLIENT_ID", config.GITHUB_APP_CLIENT_ID)


def get_app_slug() -> str:
    return config.get_str("GITHUB_APP_SLUG", config.GITHUB_APP_SLUG)


# ── Keyring Storage ──────────────────────────────────────────────────────────

def _get_keyring():
    import keyring
    return keyring


def _load_bundle() -> dict[str, Any] | None:
    try:
        kr = _get_keyring()
        raw = kr.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _save_bundle(bundle: dict[str, Any]) -> bool:
    try:
        kr = _get_keyring()
        kr.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, json.dumps(bundle))
        return True
    except Exception as e:
        print(f"[github_auth] Failed to store credentials in OS keyring: {type(e).__name__}")
        return False


def _delete_bundle() -> bool:
    try:
        kr = _get_keyring()
        existing = kr.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        if existing is None:
            return False
        kr.delete_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        return True
    except Exception:
        return False


def _build_bundle(token_data: dict[str, Any], login: str | None = None, now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else now
    expires_in = token_data.get("expires_in")
    refresh_expires_in = token_data.get("refresh_token_expires_in")
    return {
        "access_token": token_data.get("access_token", ""),
        "refresh_token": token_data.get("refresh_token", ""),
        "token_type": token_data.get("token_type", "bearer"),
        "expires_at": (ts + float(expires_in)) if expires_in else None,
        "refresh_token_expires_at": (ts + float(refresh_expires_in)) if refresh_expires_in else None,
        "login": login,
    }


def _fetch_login(access_token: str, http_get: Callable | None = None) -> str | None:
    getter = http_get or requests.get
    try:
        resp = getter(
            f"{API_BASE}/user",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {access_token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=10,
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("login"):
                return str(data["login"])
    except Exception:
        pass
    return None


# ── Device Flow & Token Refresh ──────────────────────────────────────────────

def request_device_code(
    client_id: str | None = None,
    *,
    http_post: Callable | None = None,
) -> dict[str, Any]:
    """Step 1 of GitHub App device flow (no client secret)."""
    cid = (client_id if client_id is not None else get_client_id()).strip()
    if not cid:
        return {
            "success": False,
            "message": "GITHUB_APP_CLIENT_ID is not set. Configure it in config.py or environment.",
        }
    poster = http_post or requests.post
    try:
        resp = poster(
            DEVICE_CODE_URL,
            headers={"Accept": "application/json"},
            data={"client_id": cid},
            timeout=15,
        )
    except Exception as e:
        return {"success": False, "message": f"Failed to reach GitHub device flow endpoint: {type(e).__name__}"}

    if resp.status_code != 200:
        return {"success": False, "message": f"GitHub device code request failed (HTTP {resp.status_code})."}

    data = resp.json() if resp.content else {}
    if not isinstance(data, dict) or not data.get("device_code") or not data.get("user_code"):
        return {"success": False, "message": "GitHub returned an incomplete device code response."}

    return {"success": True, **data}


def poll_for_token(
    device_code: str,
    interval: int = 5,
    expires_in: int = 900,
    client_id: str | None = None,
    *,
    http_post: Callable | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Step 2 of GitHub App device flow: poll until authorized, denied, or expired."""
    cid = (client_id if client_id is not None else get_client_id()).strip()
    if not cid:
        return {"success": False, "message": "GITHUB_APP_CLIENT_ID is not set."}

    poster = http_post or requests.post
    poll_interval = max(1, int(interval or 5))
    deadline = clock_fn() + max(1, int(expires_in or 900))

    while clock_fn() < deadline:
        sleep_fn(poll_interval)
        try:
            resp = poster(
                TOKEN_URL,
                headers={"Accept": "application/json"},
                data={
                    "client_id": cid,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                timeout=15,
            )
        except Exception as e:
            return {"success": False, "message": f"GitHub token polling failed: {type(e).__name__}"}

        if resp.status_code != 200:
            return {"success": False, "message": f"GitHub token endpoint returned HTTP {resp.status_code}."}

        data = resp.json() if resp.content else {}
        if data.get("access_token"):
            return {"success": True, "token_data": data}

        err = data.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            new_interval = data.get("interval")
            poll_interval = int(new_interval) if new_interval else poll_interval + 5
            continue
        if err == "expired_token":
            return {"success": False, "message": "Device code expired before authorization completed."}
        if err == "access_denied":
            return {"success": False, "message": "GitHub authorization was denied."}
        return {"success": False, "message": f"GitHub authorization error: {err or 'unknown'}."}

    return {"success": False, "message": "Timed out waiting for GitHub authorization."}


def connect_github(
    *,
    open_browser: bool = True,
    http_post: Callable | None = None,
    http_get: Callable | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Run the full GitHub App device flow and store tokens in OS keyring."""
    dev = request_device_code(http_post=http_post)
    if not dev.get("success"):
        return dev

    uri = dev.get("verification_uri", "https://github.com/login/device")
    user_code = dev["user_code"]
    slug = get_app_slug()

    print(f"[github_auth] Open: {uri}")
    print(f"[github_auth] Enter code: {user_code}")
    if slug:
        print(f"[github_auth] App install URL (if needed): https://github.com/apps/{slug}/installations/new")
    if open_browser:
        try:
            webbrowser.open(uri)
        except Exception:
            pass

    polled = poll_for_token(
        device_code=dev["device_code"],
        interval=int(dev.get("interval", 5)),
        expires_in=int(dev.get("expires_in", 900)),
        http_post=http_post,
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
    )
    if not polled.get("success"):
        return polled

    token_data = polled["token_data"]
    login = _fetch_login(token_data["access_token"], http_get=http_get)
    bundle = _build_bundle(token_data, login=login, now=now_fn())
    if not _save_bundle(bundle):
        return {"success": False, "message": "Authorized with GitHub, but failed to save tokens to OS keyring."}

    who = f" as {login}" if login else ""
    return {"success": True, "login": login, "message": f"Connected to GitHub{who}."}


def refresh_access_token(
    bundle: dict[str, Any] | None = None,
    *,
    http_post: Callable | None = None,
    now_fn: Callable[[], float] = time.time,
) -> str | None:
    """Refresh an expired GitHub App user token using refresh_token (no client secret)."""
    cur = bundle if bundle is not None else _load_bundle()
    if not cur:
        return None
    refresh_token = (cur.get("refresh_token") or "").strip()
    cid = get_client_id().strip()
    if not refresh_token or not cid:
        return None

    now = now_fn()
    rt_exp = cur.get("refresh_token_expires_at")
    if rt_exp is not None and now >= float(rt_exp):
        print("[github_auth] Refresh token expired — run `python -m github_auth connect`.")
        return None

    poster = http_post or requests.post
    try:
        resp = poster(
            TOKEN_URL,
            headers={"Accept": "application/json"},
            data={
                "client_id": cid,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=15,
        )
    except Exception as e:
        print(f"[github_auth] Token refresh request failed: {type(e).__name__}")
        return None

    if resp.status_code != 200:
        print(f"[github_auth] Token refresh failed (HTTP {resp.status_code}) — reconnect required.")
        return None

    data = resp.json() if resp.content else {}
    new_access = (data.get("access_token") or "").strip()
    if not new_access:
        err = data.get("error", "unknown")
        print(f"[github_auth] Token refresh rejected ({err}) — reconnect required.")
        return None

    updated = _build_bundle(data, login=cur.get("login"), now=now)
    if not updated.get("refresh_token"):
        updated["refresh_token"] = refresh_token
    if not _save_bundle(updated):
        return None
    return new_access


def get_token(*, now_fn: Callable[[], float] = time.time, http_post: Callable | None = None) -> tuple[str | None, str | None]:
    """Return (token, source) where source is 'app_oauth', 'dev_fallback', or None.

    Prefers the OS keyring GitHub App OAuth session (refreshing automatically if
    expiring). Falls back to GITHUB_TOKEN env var ONLY as a developer fallback.
    """
    bundle = _load_bundle()
    if bundle:
        access_token = (bundle.get("access_token") or "").strip()
        expires_at = bundle.get("expires_at")
        now = now_fn()
        needs_refresh = expires_at is not None and now >= (float(expires_at) - REFRESH_SKEW_SECONDS)
        if access_token and not needs_refresh:
            return access_token, "app_oauth"
        refreshed = refresh_access_token(bundle, http_post=http_post, now_fn=now_fn)
        if refreshed:
            return refreshed, "app_oauth"

    dev_tok = (os.environ.get("GITHUB_TOKEN") or "").strip()
    if dev_tok:
        return dev_tok, "dev_fallback"
    return None, None


def token_source() -> str | None:
    _, source = get_token()
    return source


def disconnect_github() -> dict[str, Any]:
    """Remove stored GitHub App tokens from the OS keyring."""
    removed = _delete_bundle()
    dev_set = bool((os.environ.get("GITHUB_TOKEN") or "").strip())
    if removed:
        msg = "Disconnected GitHub and removed stored tokens from keyring."
    else:
        msg = "No stored GitHub App session found in keyring."
    if dev_set:
        msg += " Note: GITHUB_TOKEN developer fallback is still set in environment."
    return {"success": True, "removed": removed, "dev_fallback_set": dev_set, "message": msg}


def status() -> dict[str, Any]:
    """Return non-secret connection status."""
    bundle = _load_bundle()
    tok_src: str | None = None
    login: str | None = None
    expires_at: float | None = None
    if bundle and bundle.get("access_token"):
        tok_src = "app_oauth"
        login = bundle.get("login")
        expires_at = bundle.get("expires_at")
    elif (os.environ.get("GITHUB_TOKEN") or "").strip():
        tok_src = "dev_fallback"
    return {
        "connected": tok_src is not None,
        "source": tok_src,
        "login": login,
        "expires_at": expires_at,
        "app_slug": get_app_slug(),
        "client_id_configured": bool(get_client_id()),
    }


def _main(argv: list[str]) -> int:
    cmd = (argv[1] if len(argv) > 1 else "status").strip().lower()
    if cmd == "connect":
        res = connect_github(open_browser=True)
        print(res.get("message", ""))
        return 0 if res.get("success") else 1
    if cmd == "disconnect":
        res = disconnect_github()
        print(res.get("message", ""))
        return 0
    if cmd == "status":
        st = status()
        print(json.dumps(st, indent=2))
        return 0
    print("Usage: python -m github_auth <connect|disconnect|status>")
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
