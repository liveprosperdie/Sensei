# Phase 2 Egress Choke Point Design

## 1. Overview
All model and gateway outbound calls in the root repository copy route through `egress.py` before leaving the process. Every outbound call carries a classification label (`ROUTING` or `PRIVATE_CONTENT`; unlabeled calls default to `PRIVATE_CONTENT`) and is evaluated against its destination locality.

## 2. Locality Classification
Locality is determined by `servant_clients.is_local_url(url)` (`urllib.parse.urlparse(url).hostname` in `{"127.0.0.1", "::1", "localhost"}`) **except** `gateway_client.GATEWAY_URL`, which is ALWAYS classified as `CLOUD` even when configured on a loopback address because the gateway proxies requests to upstream cloud models.

## 3. Policy Matrix
| Destination | Label | Behavior |
|---|---|---|
| `LOCAL` | Any | Allow + log metadata |
| `CLOUD` | `ROUTING` | Allow + log metadata |
| `CLOUD` | `PRIVATE_CONTENT` (or unlabeled) | Require explicit per-request user consent |
| `CLOUD` | `PRIVATE_CONTENT` (`feature="stt"`) | Allowed with logged consent `"disclosed_default"` (hobby/demo default; local fallback via `AKIRA_STT_CLOUD=0`) |

- **Consent prompt**: `"Send the first {n} characters of {name} to {provider}? Yes or no"` (only the stated truncated slice is sent).
- **Fail-closed defaults**: No consent channel, background thread, timeout, empty/negative response, or test environment without explicit test consent channel -> `NO` -> raise `EgressDenied` (in `AKIRA_EGRESS_MODE=enforce`, the default). No "always allow" or persisted consent.
- **Spoken denial message**: `"I kept that on this device."`
- **Enforce vs log mode**: `AKIRA_EGRESS_MODE` defaults to `enforce`. Setting `AKIRA_EGRESS_MODE=log` logs would-be denials without blocking.
- **STT Disclosed Default**: Feature `"stt"` uses Groq Whisper Large v3 by default with consent logged as `"disclosed_default"`. Setting `AKIRA_STT_CLOUD=0` disables cloud transcription and runs local `openai-whisper` (`base.en`). If Groq fails, transcription falls back to local Whisper.

## 4. Audit Log (`memory/egress_log.jsonl`)
Metadata only (content/prompts are never written to the log):
- `time`: ISO-8601 UTC timestamp
- `label`: `"ROUTING"`, `"PRIVATE_CONTENT"`, or `"UNLABELED"`
- `destination`: parsed host (`urlparse(url).netloc` / hostname)
- `byte_count`: UTF-8 byte length of outbound payload
- `feature`: caller feature identifier
- `consent`: `"local_allowed"`, `"routing_allowed"`, `"granted"`, `"denied"`, `"log_only_denied"`, `"blocked_error"`, or `"disclosed_default"` (STT only)

## 5. Outbound Call Site Inventory

| File & Line(s) | Function / Transport | Proposed Label | Notes / Phase |
|---|---|---|---|
| `servant_clients.py:196` | `call_openai_compatible` (`requests.post`) | Caller-supplied (`ROUTING` or `PRIVATE_CONTENT`; default `UNLABELED` -> `PRIVATE_CONTENT`) | Low-level choke point |
| `model_pool.py:651` | `ModelPoolManager.call_model` (`requests.post`) | Caller-supplied (`ROUTING` or `PRIVATE_CONTENT`) | Low-level choke point |
| `gateway_client.py:157` | `call_route` (`requests.post`) | `ROUTING` (unless caller overrides) | Always `CLOUD`; choke point |
| `gateway_client.py:107, 189` | `refresh_jwt`, `validate_indirect_command` | `ROUTING` / auth | Deferred or low-level auth/command check |
| `auth_flow.py:80` | `requests.post` (`GATEWAY_URL/v1/auth/exchange`) | Auth (UNCLEAR — OAuth exchange, not model prompt) | Non-LLM gateway auth |
| `gemini_content.py:97, 114, 133, 179, 220` | `generate` (Anthropic, `model_pool`, Groq `requests.post`) | Caller-supplied (defaults to `PRIVATE_CONTENT`) | Tries local `SERVANT_GEN` first; 1 cloud attempt with consent |
| `claude_handler.py:215` | `_groq_fallback_call` | Caller-supplied | Shared Anthropic fallback wrapper |
| `claude_handler.py:1550` | `deliberate` | `ROUTING` | Rebuilds context internally from `session_context_cache` only |
| `claude_handler.py:1804` | `_route_groq` | `ROUTING` | Tiered/Groq routing |
| `claude_handler.py:1871, 1888, 1931, 1944` | `_routing_call` (`gemini_head`, `gateway_client`, Anthropic) | `ROUTING` | Rebuilds context from generalized state |
| `claude_handler.py:2123, 2163, 2178` | `synthesize_action_reply` | Local-only (`LOCAL`) | Groq/Haiku cloud fallbacks removed; deterministic stub template if local down |
| `claude_handler.py:2248, 2272` | `ask_confirmation` | `ROUTING` | Yes/no classification on short confirmation reply |
| `claude_handler.py:2303, 2319` | `summarize_text` | `PRIVATE_CONTENT` | Local `SERVANT_MECH` first; consented cloud fallback with truncation |
| `claude_handler.py:968, 1070, 1092, 1210, 1241, 1366, 1391` | `plan_organization`, `summarize_code_batch`, `plan_repo_outline`, `write_note_bodies` | `PRIVATE_CONTENT` | Repo-notes synthesis; local/consented |
| `claude_handler.py:2468, 2553` | `edge_tts.Communicate` | N/A (Phase 5) | Left untouched in Phase 2 (`test_scenario_k` remains xfailed) |
| `gemini_head.py:591, 637, 705` | `_route_via_groq`, `_route_via_openrouter` | `ROUTING` | Rebuilds `[PC STATE]` lines from `session_context_cache` |
| `tiered_classifier.py:1396, 1416, 1767, 1781` | `_call_groq_router`, `escalate_to_free_brain` | `ROUTING` | Sanitizes `delta_context` `[PC STATE]` via `session_context_cache` |
| `guard.py:302, 311, 327` | `guard.review` (`servant_clients.call_json`, `pool.call_json`) | `ROUTING` | Safety verdict on action + parameter |
| `element_matcher.py:299, 308` | `find_element_index` Phase 4 | Local-only (`LOCAL`, `PRIVATE_CONTENT`) | Cloud `client.messages.create` fallback removed; returns `None` if local down |
| `executor.py:3608` | `gmail_compose` -> `gemini_content.generate` | `PRIVATE_CONTENT` | User email draft brief |
| `executor.py:3873` | `_summarize_for_speech` / `read_file` | `PRIVATE_CONTENT` | Local first; consented cloud; no raw leak on denial |
| `executor.py:4827` | `summarize_file` (`summarize_text`) | `PRIVATE_CONTENT` | Local first; consented cloud; returns `"I kept that on this device."` on denial |
| `executor.py:4890` | `file_to_doc` -> `gemini_content.generate` | `PRIVATE_CONTENT` | Local first; consented cloud |
| `executor.py:5081, 5096` | `generate_to_clipboard` (`pool.call_model`, `gemini_content.generate`) | `PRIVATE_CONTENT` | Local `SERVANT_GEN` first; single consented cloud call; no unconsented fallback |
| `office_control.py:970, 1190` | `_word_generate`, `_excel_generate` | `PRIVATE_CONTENT` | Local first; consented cloud |
| `docs_control.py:70`, `sheets_control.py:90`, `slides_control.py:79` | Google Workspace `generate` | `PRIVATE_CONTENT` | Local first; consented cloud |
| `memory_observer.py:52`, `memory_compaction.py:70` | `servant_clients.call_openai_compatible` | `PRIVATE_CONTENT` (Local-only) | Already gated by `.is_local` |
| `speech_head.py:81, 132` | `generate_conversation_reply`, `generate_document_content` | UNCLEAR (`ROUTING` for chitchat, `PRIVATE_CONTENT` if doc prompt holds user text) | Chitchat `ROUTING`; doc generation `PRIVATE_CONTENT` |
| `teaching/llm.py:121, 143, 191` | `_chat`, `_chat_gemini`, model check | `LOCAL` / `PRIVATE_CONTENT` | Check locality on cloud calls |
| `teaching/sources.py:241`, `image_flow.py:*`, `repo_notes.py:*`, `executor.py:3002,3011,3251` | Web / GitHub / Image search HTTP `requests` | UNCLEAR (explicit user web/API fetches, not LLM prompts) | Non-model HTTP calls |
| `akira.py:561` | Whisper STT (`groq_client.audio.transcriptions.create`) | `PRIVATE_CONTENT` (audio) | Feature `"stt"`; routed through `egress.py` with `disclosed_default` consent; local `openai-whisper` (`base.en`) fallback / toggle via `AKIRA_STT_CLOUD=0` |
| `executor.py:279,1057`, `session_context_cache.py:210`, `hardware_gate.py:596`, `obsidian_api.py:116` | Loopback CDP / Ollama / Obsidian REST | `LOCAL` | Strictly `127.0.0.1` |
| `gateway_server/upstream.py:52, 112` | Server-side upstream proxy | Server-side (N/A on client) | Runs inside gateway server, not desktop client |

