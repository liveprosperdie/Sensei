# Bring Your Own Key (BYOK)

**Free Groq** is the tested default in Akira. You can optionally use your own API key for Claude, Gemini, OpenAI, or any OpenAI-compatible endpoint.

> **Important:** All non-Groq providers (Claude, Gemini, OpenAI, custom endpoints) are **experimental, not tested with a live key**. If a non-Groq provider fails (bad key, no credit, rate limit, or timeout), Akira says so plainly and automatically falls back to Groq.

## Providers & Environment Variables

Add these to your `.env` file (never commit `.env`):

| Provider | `AKIRA_PROVIDER` | API Key Variable | Default Model (Override Var) | Status |
|---|---|---|---|---|
| **Groq** | `groq` *(default)* | `GROQ_API_KEY` | `openai/gpt-oss-120b` (`GROQ_ROUTER_MODEL`) | **Tested default** (free key has per-minute & daily limits) |
| **Claude** | `claude` | `ANTHROPIC_API_KEY` | `claude-sonnet-5-6` (`CLAUDE_MODEL`) | Experimental, not tested with a live key |
| **Gemini** | `gemini` | `GEMINI_API_KEY` | `gemini-4-hydrogen` (`GEMINI_MODEL`) | Experimental, not tested with a live key |
| **OpenAI / Custom** | `openai` | `OPENAI_API_KEY` | `gpt-6-luna` (`OPENAI_MODEL`, optional `OPENAI_BASE_URL`) | Experimental, not tested with a live key |

## Privacy & Safety
- Only your **spoken request** (plus, when relevant, **1–3 matching preferences or learned habits**) is sent to the cloud router. Files, screen text, clipboard, passwords, OTPs, PINs, and full memory are never sent without your explicit permission.
- Every provider passes through the **exact same validator, `guard_rules`, and confirmation prompts**. No model and no learned habit can ever approve or skip a confirmation for a risky action.
