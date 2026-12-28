"""Mocked tests for github_auth.py (GitHub App device flow, keyring, policy, CLI, .env.example)."""

from __future__ import annotations

import json
import pathlib
from unittest.mock import MagicMock, patch

import github_auth
import guard_rules


class _FakeKeyring:
    def __init__(self):
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, account: str):
        return self.store.get((service, account))

    def set_password(self, service: str, account: str, value: str):
        self.store[(service, account)] = value

    def delete_password(self, service: str, account: str):
        if (service, account) not in self.store:
            raise KeyError("not found")
        del self.store[(service, account)]


def _resp(status_code: int, payload: dict):
    r = MagicMock()
    r.status_code = status_code
    r.content = json.dumps(payload).encode("utf-8")
    r.json.return_value = payload
    return r


def test_device_flow_no_client_secret_and_handles_pending_slow_down(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "Iv1.testclientid")
    monkeypatch.setenv("GITHUB_APP_SLUG", "akira-test-app")
    kr = _FakeKeyring()
    post_calls = []

    responses = [
        _resp(200, {
            "device_code": "dev-123",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://github.com/login/device",
            "expires_in": 60,
            "interval": 1,
        }),
        _resp(200, {"error": "authorization_pending"}),
        _resp(200, {"error": "slow_down", "interval": 2}),
        _resp(200, {
            "access_token": "ghu_secret_access_tok",
            "refresh_token": "ghr_secret_refresh_tok",
            "expires_in": 3600,
            "refresh_token_expires_in": 86400,
            "token_type": "bearer",
        }),
    ]

    def fake_post(url, headers=None, data=None, timeout=15):
        post_calls.append((url, dict(data or {})))
        return responses.pop(0)

    def fake_get(url, headers=None, timeout=10):
        return _resp(200, {"login": "octocat"})

    sleeps = []
    now = [1000.0]

    def fake_clock():
        now[0] += 1.0
        return now[0]

    with patch.object(github_auth, "_get_keyring", return_value=kr):
        res = github_auth.connect_github(
            open_browser=False,
            http_post=fake_post,
            http_get=fake_get,
            sleep_fn=sleeps.append,
            clock_fn=fake_clock,
            now_fn=lambda: 1000.0,
        )

    assert res["success"] is True
    assert res["login"] == "octocat"
    assert "ghu_secret_access_tok" not in json.dumps(res)
    assert "ghr_secret_refresh_tok" not in json.dumps(res)
    assert sleeps == [1, 1, 2]

    # Confirm no client_secret was ever sent
    for _url, data in post_calls:
        assert "client_secret" not in data
        assert data.get("client_id") == "Iv1.testclientid"

    # Confirm raw tokens are never printed
    out = capsys.readouterr().out
    assert "ghu_secret_access_tok" not in out
    assert "ghr_secret_refresh_tok" not in out
    assert "akira-test-app" in out

    # Confirm stored in keyring
    stored = json.loads(kr.get_password(github_auth.KEYRING_SERVICE, github_auth.KEYRING_ACCOUNT))
    assert stored["access_token"] == "ghu_secret_access_tok"
    assert stored["login"] == "octocat"


def test_device_flow_missing_client_id(monkeypatch):
    monkeypatch.delenv("GITHUB_APP_CLIENT_ID", raising=False)
    with patch.object(github_auth.config, "GITHUB_APP_CLIENT_ID", ""):
        res = github_auth.request_device_code()
    assert res["success"] is False
    assert "GITHUB_APP_CLIENT_ID" in res["message"]


def test_device_flow_denied_and_expired(monkeypatch):
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "Iv1.testclientid")
    for err_code, expected in [
        ("access_denied", "denied"),
        ("expired_token", "expired"),
    ]:
        res = github_auth.poll_for_token(
            "dev-1",
            interval=1,
            expires_in=30,
            http_post=lambda *a, e=err_code, **kw: _resp(200, {"error": e}),
            sleep_fn=lambda _: None,
            clock_fn=iter([0.0, 1.0, 2.0]).__next__,
        )
        assert res["success"] is False
        assert expected in res["message"].lower()


def test_get_token_prefers_keyring_and_refreshes_when_expiring(monkeypatch):
    monkeypatch.setenv("GITHUB_APP_CLIENT_ID", "Iv1.testclientid")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_dev_fallback_tok")
    kr = _FakeKeyring()
    kr.set_password(
        github_auth.KEYRING_SERVICE,
        github_auth.KEYRING_ACCOUNT,
        json.dumps({
            "access_token": "ghu_old_tok",
            "refresh_token": "ghr_refresh_tok",
            "expires_at": 1030.0,  # within 60s skew of now=1000
            "refresh_token_expires_at": 9000.0,
            "login": "octocat",
        }),
    )

    seen_data = []

    def fake_post(url, headers=None, data=None, timeout=15):
        seen_data.append(dict(data or {}))
        return _resp(200, {
            "access_token": "ghu_new_tok",
            "refresh_token": "ghr_new_refresh",
            "expires_in": 3600,
            "refresh_token_expires_in": 86400,
        })

    with patch.object(github_auth, "_get_keyring", return_value=kr):
        tok, src = github_auth.get_token(now_fn=lambda: 1000.0, http_post=fake_post)

    assert tok == "ghu_new_tok"
    assert src == "app_oauth"
    assert len(seen_data) == 1
    assert "client_secret" not in seen_data[0]
    assert seen_data[0]["grant_type"] == "refresh_token"
    assert seen_data[0]["refresh_token"] == "ghr_refresh_tok"


def test_get_token_dev_fallback_only_when_keyring_empty(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_dev_fallback_tok")
    kr = _FakeKeyring()
    with patch.object(github_auth, "_get_keyring", return_value=kr):
        tok, src = github_auth.get_token()
    assert tok == "ghp_dev_fallback_tok"
    assert src == "dev_fallback"


def test_disconnect_and_status_no_secrets(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_dev_fallback_tok")
    kr = _FakeKeyring()
    kr.set_password(
        github_auth.KEYRING_SERVICE,
        github_auth.KEYRING_ACCOUNT,
        json.dumps({"access_token": "ghu_secret", "login": "octocat", "expires_at": 9999.0}),
    )
    with patch.object(github_auth, "_get_keyring", return_value=kr):
        st = github_auth.status()
        assert st["connected"] is True
        assert st["source"] == "app_oauth"
        assert st["login"] == "octocat"
        assert "ghu_secret" not in json.dumps(st)

        res = github_auth.disconnect_github()
        assert res["success"] is True
        assert res["removed"] is True
        assert res["dev_fallback_set"] is True
        assert "ghu_secret" not in json.dumps(res)
        assert kr.get_password(github_auth.KEYRING_SERVICE, github_auth.KEYRING_ACCOUNT) is None


def test_github_policy_and_guard_rules():
    # Reads allowed without confirmation
    for act in ("search repos", "open repo", "view file", "view issues", "view pull requests", "read readme"):
        allowed, confirm, _ = github_auth.check_operation(act, "owner/repo")
        assert allowed is True and confirm is False
        assert guard_rules.is_dangerous_step({"action": "github_control", "parameter": f"{act}|owner/repo"}) is False

    # Allowed writes require confirmation
    for act, param in [
        ("create branch", "feature-x"),
        ("commit", "feature-x|README.md"),
        ("commit file", "feat/login|src/app.py"),
        ("create issue", "bug title|details"),
        ("close issue", "12"),
        ("create pull request", "feature-x|My PR"),
        ("close pull request", "7"),
    ]:
        allowed, confirm, _ = github_auth.check_operation(act, param)
        assert allowed is True and confirm is True, f"{act}|{param}"
        assert guard_rules.is_dangerous_step({"action": "github_control", "parameter": f"{act}|{param}"}) is True

    # Commits to main/master/default/blank branch MUST be blocked
    for bad in ("main|a.py", "master|a.py", "", "release|a.py"):
        allowed, _, _ = github_auth.check_operation("commit", bad, default_branch="release")
        assert allowed is False, f"commit|{bad} should be blocked"
    assert guard_rules.validate("github_control", "commit|main|a.py").decision == guard_rules.BLOCK
    assert guard_rules.validate("github_control", "commit|master|a.py").decision == guard_rules.BLOCK

    # Disallowed actions blocked (fail-closed)
    for blocked in (
        "merge pull request", "delete branch", "delete repo", "delete repository",
        "push", "force push", "star repo", "unstar repo", "fork repo", "unknown_op",
    ):
        allowed, _, _ = github_auth.check_operation(blocked, "x")
        assert allowed is False, f"{blocked} should be blocked"
        v = guard_rules.validate("github_control", f"{blocked}|x")
        assert v.decision == guard_rules.BLOCK, f"guard_rules must block {blocked}"


def test_cli_connect_disconnect_status(capsys):
    kr = _FakeKeyring()
    with patch.object(github_auth, "_get_keyring", return_value=kr), \
         patch.object(github_auth, "connect_github", return_value={"success": True, "message": "Connected to GitHub as octocat."}) as mock_connect:
        assert github_auth._main(["github_auth", "connect"]) == 0
        mock_connect.assert_called_once()
        assert "Connected" in capsys.readouterr().out

        assert github_auth._main(["github_auth", "status"]) == 0
        st = json.loads(capsys.readouterr().out)
        assert "connected" in st and "source" in st

        assert github_auth._main(["github_auth", "disconnect"]) == 0
        assert "No stored" in capsys.readouterr().out


def test_env_example_lists_secrets_blank():
    env_ex = pathlib.Path(".env.example").read_text(encoding="utf-8")
    entries = {}
    for line in env_ex.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        entries[k.strip()] = v.strip()

    expected = {
        "GROQ_API_KEY", "GROQ_API_KEY_2", "SPEECH_API_KEY",
        "GEMINI_API_KEY", "CEREBRAS_API_KEY", "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY", "OPENROUTER_API_KEY",
        "AKIRA_JWT_SECRET", "AKIRA_LOCAL_API_KEY", "OBSIDIAN_API_KEY",
        "TEACHING_SECRET_KEY", "TEACH_LOCAL_KEY",
        "GITHUB_TOKEN",
        "SPOTIFY_CLIENT_ID", "SPOTIFY_CLIENT_SECRET",
        "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
        "UNSPLASH_ACCESS_KEY", "PINTEREST_ACCESS_TOKEN",
    }
    assert expected.issubset(entries.keys())
    for k, v in entries.items():
        assert v == "", f".env.example key {k} must be blank, got non-empty value"
