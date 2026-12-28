"""tests/test_free_tier.py — Direct Groq Head & Load Mode Safety Tests.

Verifies:
1. Head model routes directly via Groq without requiring the gateway server.
2. Load mode keeps strict safety settings (guard_parallel=False, reliability_gate=True) in BOTH LIGHT and HEAVY modes.
3. Gateway server endpoint POST /v1/route explicitly rejects any Free-tier token with HTTP 403.
4. AKIRA_DEV_DIRECT_KEYS=true emits loud warning and falls back to raw keys locally.
"""

from __future__ import annotations

import io
import os
import unittest
from unittest.mock import patch

os.environ["AKIRA_JWT_SECRET"] = "super-secret-test-jwt-key-32-chars-minimum!!"
os.environ["AKIRA_ENV"] = "test"

try:
    from fastapi.testclient import TestClient
    from gateway_server.main import app
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False
    TestClient = None
    app = None

try:
    from gateway_server import auth
    HAS_AUTH = True
except ImportError:
    HAS_AUTH = False
    auth = None

import claude_handler
import gateway_client
import load_mode


class TestFreeTier(unittest.TestCase):

    def setUp(self):
        if HAS_FASTAPI and app is not None and HAS_AUTH:
            self.client = TestClient(app)
        else:
            self.client = None

    def test_head_dispatch_is_direct_groq(self):
        """Head dispatch resolves directly to Groq by default, never gateway."""
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-mock-groq-key"}, clear=False):
            os.environ.pop("AKIRA_HEAD_PROVIDER", None)
            provider, payload = claude_handler._head_dispatch()
            self.assertEqual(provider, "groq", "Head dispatch must resolve to direct 'groq'")
            self.assertIsNone(payload)

    @patch("gemini_head._try_fast_pattern_route")
    @patch("gemini_head._route_via_groq")
    @patch("gateway_client.call_route")
    def test_direct_routing_never_calls_gateway(self, mock_gw, mock_groq, mock_fast):
        """Executing a routing call with direct Groq head must NEVER call the gateway server."""
        with patch.dict(os.environ, {"GROQ_API_KEY": "test-mock-groq-key"}, clear=False):
            os.environ.pop("AKIRA_HEAD_PROVIDER", None)
            mock_fast.return_value = None
            fake_reply = claude_handler._RefusalReply(
                [claude_handler._TextBlockShim('{"mode": "conversation", "response": "Hello"}')]
            )
            mock_groq.return_value = fake_reply

            messages = [{"role": "user", "content": "hello"}]
            reply = claude_handler._routing_call(messages, "2026-09-06")

            self.assertIsNotNone(reply)
            mock_groq.assert_called_once()
            mock_gw.assert_not_called()

    def test_load_mode_enforces_strict_safety_in_both_modes(self):
        """Both LIGHT and HEAVY modes keep strict serial guard and reliability gate."""
        for mode_name in ("light", "heavy"):
            with patch.dict(os.environ, {"AKIRA_LOAD_MODE": mode_name}, clear=False):
                os.environ.pop("AKIRA_GUARD_PARALLEL", None)
                os.environ.pop("AKIRA_RELIABILITY_GATE", None)
                self.assertFalse(
                    load_mode.guard_parallel_enabled(),
                    f"guard_parallel_enabled() must default False in {mode_name}",
                )
                self.assertTrue(
                    load_mode.reliability_gate_enabled(),
                    f"reliability_gate_enabled() must default True in {mode_name}",
                )

    @unittest.skipUnless(HAS_FASTAPI and HAS_AUTH, "fastapi and jwt required for server gateway test")
    def test_server_v1_route_rejects_free_tier_with_403(self):
        """Server gateway must return HTTP 403 Forbidden if a Free-tier token hits /v1/route."""
        free_token = auth.issue_jwt("free_user_123", "free")
        headers = {"Authorization": f"Bearer {free_token}"}
        payload = {"messages": [{"role": "user", "content": "hi"}]}

        resp = self.client.post("/v1/route", json=payload, headers=headers)
        self.assertEqual(resp.status_code, 403)
        data = resp.json()
        self.assertIn("Free tier does not use the server gateway", data["detail"])
        self.assertIn("100% locally and uncapped", data["detail"])

    def test_dev_direct_keys_warning(self):
        """AKIRA_DEV_DIRECT_KEYS=true must print a loud startup warning."""
        saved = os.environ.get("AKIRA_DEV_DIRECT_KEYS")
        try:
            os.environ["AKIRA_DEV_DIRECT_KEYS"] = "true"
            gateway_client._dev_warning_shown = False

            with patch("sys.stdout", new=io.StringIO()) as fake_out:
                is_dev = gateway_client.is_dev_direct_keys()
                self.assertTrue(is_dev)
                output = fake_out.getvalue()
                self.assertIn("[DEV MODE] Using local API keys directly", output)
                self.assertIn("must be disabled before any real distribution", output)
        finally:
            if saved is None:
                os.environ.pop("AKIRA_DEV_DIRECT_KEYS", None)
            else:
                os.environ["AKIRA_DEV_DIRECT_KEYS"] = saved


if __name__ == "__main__":
    unittest.main()
