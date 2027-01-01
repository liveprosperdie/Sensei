"""Anthropic Claude BYOK provider (experimental, not tested with a live key).

Uses Anthropic Messages API (POST /v1/messages) with current flagship model IDs
(default: claude-sonnet-5-6, override via CLAUDE_MODEL).
"""

from __future__ import annotations

import json
import os
from typing import Any

import requests

from providers.base import BaseProvider, ProviderConfig, ProviderError, classify_http_error
from providers.prompts import build_detailed_akira_prompt


class ClaudeProvider(BaseProvider):
    config = ProviderConfig(
        name="claude",
        model=os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-6"),
        key_env="ANTHROPIC_API_KEY",
        experimental=True,
        max_tokens=1024,
        timeout=20.0,
        limits_note="Paid API; requires Anthropic credit balance. Experimental, not tested with a live key.",
    )

    def is_configured(self) -> bool:
        return bool((os.environ.get(self.config.key_env) or "").strip())

    def build_system_prompt(self, utterance: str) -> str:
        _ = utterance
        return build_detailed_akira_prompt()

    def route(self, utterance: str) -> dict[str, Any]:
        api_key = (os.environ.get(self.config.key_env) or "").strip()
        if not api_key:
            raise ProviderError("bad_key", "claude", "ANTHROPIC_API_KEY is not set.")

        model = os.environ.get("CLAUDE_MODEL", self.config.model)
        url = "https://api.anthropic.com/v1/messages"
        user_content = self.build_user_content(utterance)
        payload = {
            "model": model,
            "max_tokens": self.config.max_tokens,
            "temperature": 0.0,
            "system": self.build_system_prompt(utterance),
            "messages": [{"role": "user", "content": user_content}],
        }

        import egress
        egress.check(
            url=url,
            label=egress.ROUTING,
            payload=payload,
            feature="providers.claude.route",
            provider="Anthropic",
        )

        try:
            resp = requests.post(
                url,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json=payload,
                timeout=self.config.timeout,
            )
        except requests.Timeout as e:
            raise ProviderError("timeout", "claude", f"Claude request timed out: {e}") from e
        except Exception as e:
            raise ProviderError("unavailable", "claude", f"Claude request failed: {e}") from e

        if resp.status_code != 200:
            raise classify_http_error("claude", resp.status_code, resp.text, dict(resp.headers))

        data = resp.json()
        blocks = data.get("content") or []
        raw = "".join(b.get("text", "") for b in blocks if isinstance(b, dict)).strip()
        import llm_json
        parsed, _ = llm_json.parse(raw)
        if not isinstance(parsed, dict):
            raise ProviderError("unavailable", "claude", f"Claude returned non-JSON: {raw[:120]}")
        return parsed
