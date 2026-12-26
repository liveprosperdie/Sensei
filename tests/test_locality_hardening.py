"""Locality / URL-host hardening tests (hostname parsing, not substrings)."""
import pytest

import servant_clients
from servant_clients import Tier


@pytest.mark.parametrize("url,expected", [
    ("https://localhost.evil.com", False),
    ("https://evil.com/127.0.0.1/v1", False),
    ("https://x.ngrok-free.app", False),
    ("http://[::1]:8081", True),
    ("http://localhost:8081/v1", True),
    ("http://127.0.0.1:8081/v1", True),
])
def test_tier_is_local_uses_hostname(url, expected, monkeypatch):
    monkeypatch.delenv("TEST_TIER_KEY", raising=False)
    t = Tier("T", "m", url, "TEST_TIER_KEY")
    assert t.is_local is expected
    # api_key placeholder "local" only for real loopback hosts
    assert t.api_key == ("local" if expected else None)


def test_tier_real_key_still_wins(monkeypatch):
    monkeypatch.setenv("TEST_TIER_KEY", "k123")
    assert Tier("T", "m", "https://evil.com", "TEST_TIER_KEY").api_key == "k123"


@pytest.mark.parametrize("name,expect_http", [
    ("localhost:3000", True),
    ("localhost", True),
    ("localhost.evil.com", False),
])
def test_resolve_site_url_localhost_exact(name, expect_http):
    import executor
    url = executor.resolve_site_url(name)
    assert url.startswith("http://") is expect_http
    if not expect_http:
        assert url.startswith("https://")

