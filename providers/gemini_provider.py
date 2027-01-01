"""Google Gemini BYOK provider (experimental, not tested with a live key).

Uses Google Gemini REST generateContent API (v1beta) with current model IDs
(default: gemini-4-hydrogen, override via GEMINI_MODEL).
"""

from __future__ import annotations

import os
from typing import Any

import requests

from providers.base import BaseProvider, ProviderConfig, ProviderError, classify_http_error
from providers.prompts import build_detailed_akira_prompt


class GeminiProvider(BaseProvider):
    config = ProviderConfig(
        name="gemini",
        model=os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen"),
        key_env="GEMINI_API_KEY",
        experimental=True,
        max_tokens=1024,
        timeout=20.0,
        limits_note="Requires Gemini API key (free/paid quotas apply). Experimental, not tested with a live key.",
    )

    def is_configured(self) -> bool:
        return bool((os.environ.get(self.config.key_env) or "").strip())

    def build_system_prompt(self, utterance: str) -> str:
        _ = utterance
        return build_detailed_akira_prompt()

    def route(self, utterance: str) -> dict[str, Any]:
        api_key = (os.environ.get(self.config.key_env) or "").strip()
        if not api_key:
            raise ProviderError("bad_key", "gemini", "GEMINI_API_KEY is not set.")

        model = os.environ.get("GEMINI_MODEL", self.config.model)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        user_content = self.build_user_content(utterance)
        payload = {
            "systemInstruction": {"parts": [{"text": self.build_system_prompt(utterance)}]},
            "contents": [{"role": "user", "parts": [{"text": user_content}]}],
            "generationConfig": {
                "temperature": 0.0,
                "maxOutputTokens": self.config.max_tokens,
                "responseMimeType": "application/json",
            },
        }

        import egress
        egress.check(
            url=url,
            label=egress.ROUTING,
            payload=payload,
            feature="providers.gemini.route",
            provider="Gemini",
        )

        try:
            resp = requests.post(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=payload,
                timeout=self.config.timeout,
            )
        except requests.Timeout as e:
            raise ProviderError("timeout", "gemini", f"Gemini request timed out: {e}") from e
        except Exception as e:
            raise ProviderError("unavailable", "gemini", f"Gemini request failed: {e}") from e

        if resp.status_code != 200:
            raise classify_http_error("gemini", resp.status_code, resp.text, dict(resp.headers))

        data = resp.json()
        cands = data.get("candidates") or []
        parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
        raw = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        import llm_json
        parsed, _ = llm_json.parse(raw)
        if not isinstance(parsed, dict):
            raise ProviderError("unavailable", "gemini", f"Gemini returned non-JSON: {raw[:120]}")
        return parsed
