"""OpenAI & OpenAI-compatible BYOK provider (experimental, not tested with a live key).

Uses Chat Completions API (POST /v1/chat/completions) with current model IDs
(default: gpt-6-luna, override via OPENAI_MODEL; custom endpoint via OPENAI_BASE_URL).
"""

from __future__ import annotations

import os
from typing import Any

import requests

from providers.base import BaseProvider, ProviderConfig, ProviderError, classify_http_error
from providers.prompts import build_detailed_akira_prompt


class OpenAIProvider(BaseProvider):
    config = ProviderConfig(
        name="openai",
        model=os.environ.get("OPENAI_MODEL", "gpt-6-luna"),
        key_env="OPENAI_API_KEY",
        experimental=True,
        max_tokens=1024,
        timeout=20.0,
        limits_note="Paid API (or custom OpenAI-compatible endpoint via OPENAI_BASE_URL). Experimental, not tested with a live key.",
    )

    def is_configured(self) -> bool:
        return bool((os.environ.get(self.config.key_env) or "").strip())

    def build_system_prompt(self, utterance: str) -> str:
        _ = utterance
        return build_detailed_akira_prompt()

    def route(self, utterance: str) -> dict[str, Any]:
        api_key = (os.environ.get(self.config.key_env) or "").strip()
        if not api_key:
            raise ProviderError("bad_key", "openai", "OPENAI_API_KEY is not set.")

        model = os.environ.get("OPENAI_MODEL", self.config.model)
        base_url = (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        url = f"{base_url}/chat/completions"
        user_content = self.build_user_content(utterance)
        payload = {
            "model": model,
            "temperature": 0.0,
            "max_tokens": self.config.max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": self.build_system_prompt(utterance)},
                {"role": "user", "content": user_content},
            ],
        }

        import egress
        egress.check(
            url=url,
            label=egress.ROUTING,
            payload=payload,
            feature="providers.openai.route",
            provider="OpenAI",
        )

        try:
            resp = requests.post(
                url,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=self.config.timeout,
            )
        except requests.Timeout as e:
            raise ProviderError("timeout", "openai", f"OpenAI request timed out: {e}") from e
        except Exception as e:
            raise ProviderError("unavailable", "openai", f"OpenAI request failed: {e}") from e

        if resp.status_code != 200:
            raise classify_http_error("openai", resp.status_code, resp.text, dict(resp.headers))

        data = resp.json()
        choices = data.get("choices") or []
        raw = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
        import llm_json
        parsed, _ = llm_json.parse(raw)
        if not isinstance(parsed, dict):
            raise ProviderError("unavailable", "openai", f"OpenAI returned non-JSON: {raw[:120]}")
        return parsed
