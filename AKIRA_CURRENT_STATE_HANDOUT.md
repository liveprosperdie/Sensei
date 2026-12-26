# Akira (Sensei): Current State Handout

> **Document Version:** 1.0, taken from the code on 2026-10-18
> **Target Audience:** Co-Founders, Core Engineering, Claude / AI collaborators
> **Repository:** `liveprosperdie/Sensei`
> **Runtime:** Windows 10/11 x64, Python 3.11+, pywin32 (COM), Selenium (CDP), PyAudio, Silero VAD, openWakeWord (ONNX), FastAPI, Redis, SQLite (FTS5)

> [!IMPORTANT]
> Everything here was checked against the source code (AST scan of every module + reading the
> key files). Function names and line numbers are real. Where this disagrees with
> `PROJECT_CONTEXT_HANDOUT_FOR_CLAUDE.md`, **this document is correct**. See §15.

---

## Table of Contents
1. [What Akira Is](#1-what-akira-is)
2. [Codebase at a Glance](#2-codebase-at-a-glance)
3. [End-to-End Turn Lifecycle](#3-end-to-end-turn-lifecycle)
4. [Voice I/O Layer](#4-voice-io-layer)
5. [Routing & Brains](#5-routing--brains)
6. [Safety Stack (Guard)](#6-safety-stack-guard)
7. [Execution Layer (Hands)](#7-execution-layer-hands)
8. [Memory & Context](#8-memory--context)
9. [Local File Index](#9-local-file-index)
10. [Tiers, Quotas & Model Pool](#10-tiers-quotas--model-pool)
11. [Thin Server Gateway](#11-thin-server-gateway)
12. [Teaching Mode](#12-teaching-mode)
13. [Verification & Tests](#13-verification--tests)
14. [Configuration](#14-configuration)
15. [Known Gaps, Stale Docs & Tech Debt](#15-known-gaps-stale-docs--tech-debt)
16. [Master Function Directory (Verified)](#16-master-function-directory-verified)

---

## 1. What Akira Is

Akira is a **voice-first desktop assistant for Windows**. You say "Akira", give a command,
and it plans and runs actions on your PC: browser, Office, Spotify, files, OS settings,
Google Workspace, Obsidian. Several safety layers check every action before it runs.

| Property | Reality in code |
|---|---|
| Interface | Voice (wake word → VAD → Whisper STT → TTS). Text mode in `text_mode.py`. Optional desktop avatar in `avatar_ui.py` |
| Users | **One user, one machine.** All state is in-process or on local disk |
| Brains | Groq (Llama / Qwen / GPT-OSS) through `model_pool.py`; Claude through the gateway or dev keys; Gemini for long-form content |
| Hands | `executor.py` (6.5k lines): Selenium over CDP, Win32 COM, UI Automation, OS calls |
| Safety | 4 layers: chain rules → per-step rules + HMAC token → LLM guard → spoken confirmation; plus a structural deny layer |
| Server | Thin FastAPI gateway for auth, quota and model proxying only. **Execution never runs on the server** |
| Extra product | Teaching Mode: a local web app tutor (`teaching/`) |

---

## 2. Codebase at a Glance

| Area | Files | Approx. lines |
|---|---|---|
| Orchestration | `akira.py`, `text_mode.py` | 2.3k |
| Brain / LLM | `claude_handler.py`, `gemini_head.py`, `gemini_content.py`, `speech_head.py`, `servant_clients.py`, `llm_json.py` | 5.1k |
| Routing | `tiered_classifier.py`, `tiered_config.py`, `action_router.py`, `local_adapter.py` | 2.8k |
| Safety | `action_guard.py`, `guard_rules.py`, `guard.py`, `security_guard.py` | 1.3k |
| Execution | `executor.py`, `office_control.py`, `system_control.py`, `native_ui.py`, `structural_ui.py`, `dom_extract.py`, `element_matcher.py`, `image_flow.py`, `obsidian_*`, `*_control.py` (Google) | 12k+ |
| Memory / context | `memory_control.py`, `memory_observer.py`, `memory_compaction.py`, `session_context_cache.py`, `session_crypto_logger.py`, `procedural_memory/` | 2.5k |
| File index | `file_index/` | 2.2k |
| Tiers / infra | `tiers.py`, `model_pool.py`, `hardware_gate.py`, `reliability.py`, `akira_quota.py`, `background_tasks.py`, `chunked_read.py` | 2.9k |
| Gateway | `gateway_server/`, `gateway_client.py`, `auth_flow.py` | 1.8k |
| Teaching | `teaching/` | 2.6k |
| Gates / tests | `verify_*.py` (7), `tests/` (28 files), `adapter_agreement_harness.py` | 5k+ |

**Model assets:** `akira.onnx` (wake word, ~14 KB). `Akira/` holds GGUF files: a Llama-3-8B
Q4_K_M base plus ~168 MB adapters `akira_api`, `akira_guard`, `akira_mech`. They are used by
`hardware_gate.py` to start a local llama server.

---

## 3. End-to-End Turn Lifecycle

```mermaid
flowchart TD
  MIC["Microphone"] --> WW["Wake word - akira.onnx"]
  WW --> REC["record_command - Silero VAD + bandpass + noise gate"]
  REC --> STT["transcribe_command - Whisper"]
  STT --> GAR["get_akira_response"]
  GAR -->|"pending confirmation?"| CONF["ask_confirmation / spoken yes"]
  GAR --> PM["procedural_memory.check_procedural_recall"]
  PM -->|"replay hit"| RA
  PM -->|"miss"| TC["tiered_classifier.classify - Layer 0 reflex"]
  TC -->|"simple command"| SYN["classify_and_synthesize"]
  TC -->|"complex"| BRAIN["ask_akira - Head model via model_pool / gateway"]
  SYN --> ENV["JSON action envelope - llm_json.parse"]
  BRAIN --> ENV
  ENV --> HR["handle_response"]
  HR --> GAE["guard_action_envelope"]
  GAE --> RA["run_actions"]
  RA --> SAN["action_guard.sanitize_actions"]
  SAN --> RG["action_router.run_guarded (per step)"]
  RG --> EX["executor.execute(action, parameter, guard_token)"]
  EX --> RES["record_action_results → synthesize_action_reply"]
  RES --> TTS["speak / speak_async"]
```

**Key functions in [`akira.py`](file:///d:/Coding/Projects/Sensei/akira.py):**

| Function | Line | Role |
|---|---|---|
| [`record_command`](file:///d:/Coding/Projects/Sensei/akira.py#L526) | 526 | Records audio after the wake word |
| [`transcribe_command`](file:///d:/Coding/Projects/Sensei/akira.py#L548) | 548 | Speech to text |
| [`speak_and_wait`](file:///d:/Coding/Projects/Sensei/akira.py#L645) | 645 | TTS that blocks until finished |
| [`run_actions`](file:///d:/Coding/Projects/Sensei/akira.py#L827) | 827 | Runs step chains: `id`/`depends_on`, `{{stepX.result}}` substitution, failure cascade, background hand-off, filler speech for slow steps |
| [`guard_action_envelope`](file:///d:/Coding/Projects/Sensei/akira.py#L1131) | 1131 | Checks the whole envelope before any step runs |
| [`handle_response`](file:///d:/Coding/Projects/Sensei/akira.py#L1300) | 1300 | Runs actions and speaks the result |
| [`get_akira_response`](file:///d:/Coding/Projects/Sensei/akira.py#L1545) | 1545 | Entry point per turn; handles pending confirmations first, then routes |

**Confirmation state** is kept in module globals (`pending_action`, `pending_parameter`,
`pending_execute`, `pending_origin`, `_pending_blocked_action`). This works only because
there is one user.

---

## 4. Voice I/O Layer

| Module | What it does |
|---|---|
| [`audio_pipeline.py`](file:///d:/Coding/Projects/Sensei/audio_pipeline.py) | Butterworth bandpass 80–7500 Hz, Silero VAD scores, trim to voice, soft noise gate, `record_command_vad`, `clean_transcription_text` |
| [`claude_handler.py`](file:///d:/Coding/Projects/Sensei/claude_handler.py) | Despite the name, also owns **TTS**: `prepare_tts`, `speak`, `speak_async`, `stop_speaking`, and echo rejection (`is_speaker_echo`) so Akira doesn't hear itself |
| [`chunked_read.py`](file:///d:/Coding/Projects/Sensei/chunked_read.py) | Reads long text aloud in chunks, asking "continue or stop?" (`begin`, `more`, `stop`) |
| [`calibrate_mic.py`](file:///d:/Coding/Projects/Sensei/calibrate_mic.py) | Measures mic and background-music energy and writes thresholds to `.env` |
| [`avatar_ui.py`](file:///d:/Coding/Projects/Sensei/avatar_ui.py) | Frameless always-on-top 2D avatar (`AvatarWindow`) with eye tracking and state sprites |
| [`text_mode.py`](file:///d:/Coding/Projects/Sensei/text_mode.py) | Keyboard instead of voice |
| [`cinematic_demo.py`](file:///d:/Coding/Projects/Sensei/cinematic_demo.py) | Scripted demo with neural female voice and avatar |

---

## 5. Routing & Brains

### 5.1 Layer 0: Reflex classifier
[`tiered_classifier.py`](file:///d:/Coding/Projects/Sensei/tiered_classifier.py) (1.7k lines):
classifies each utterance into **command / conversation / content** modes, cheaply.
- [`classify`](file:///d:/Coding/Projects/Sensei/tiered_classifier.py#L422): main decision, returns `DecisionResult`
- [`decompose_utterance`](file:///d:/Coding/Projects/Sensei/tiered_classifier.py#L103), [`check_chain_independence`](file:///d:/Coding/Projects/Sensei/tiered_classifier.py#L153): split "do X and Y" into sub-tasks and check whether they depend on each other
- [`classify_and_synthesize`](file:///d:/Coding/Projects/Sensei/tiered_classifier.py#L1553): builds the action envelope directly for simple commands
- [`escalate_to_free_brain`](file:///d:/Coding/Projects/Sensei/tiered_classifier.py#L1595): hands off to the Head when the classifier isn't confident
- Thresholds and allowlists are in [`tiered_config.py`](file:///d:/Coding/Projects/Sensei/tiered_config.py) (`get_min_confidence`, `get_fan_out_threshold`, `check_ambiguous_pattern`, `is_claude_disabled`)

### 5.2 The Head (brain)
| Module | Role |
|---|---|
| [`claude_handler.py`](file:///d:/Coding/Projects/Sensei/claude_handler.py) | Main brain plumbing. [`ask_akira`](file:///d:/Coding/Projects/Sensei/claude_handler.py#L1884) plans actions; [`deliberate`](file:///d:/Coding/Projects/Sensei/claude_handler.py#L1450) is the slow reasoning path; [`synthesize_action_reply`](file:///d:/Coding/Projects/Sensei/claude_handler.py#L2065) writes the spoken reply; [`resolve_tier`](file:///d:/Coding/Projects/Sensei/claude_handler.py#L110) / [`servant_or_none`](file:///d:/Coding/Projects/Sensei/claude_handler.py#L130) pick the model per call site. Also repo→notes helpers and `summarize_text` |
| [`gemini_head.py`](file:///d:/Coding/Projects/Sensei/gemini_head.py) | Free-tier Head adapter: `route()`, `readiness()`, `CapReachedEscalate` |
| [`speech_head.py`](file:///d:/Coding/Projects/Sensei/speech_head.py) | Cheap model for simple conversation replies and document content |
| [`gemini_content.py`](file:///d:/Coding/Projects/Sensei/gemini_content.py) | Long-form content generation, kept outside the routing JSON |
| [`servant_clients.py`](file:///d:/Coding/Projects/Sensei/servant_clients.py) | Cheaper servant models: `call_openai_compatible`, `call_json`; raises `ServantUnavailable` and falls back to the brain (fails open) |
| [`llm_json.py`](file:///d:/Coding/Projects/Sensei/llm_json.py) | Tolerant JSON envelope parser (`parse`, `extract_spoken_text`). Added after real unterminated-string crashes |
| [`local_adapter.py`](file:///d:/Coding/Projects/Sensei/local_adapter.py) | **Deprecated** for routing. Still synthesizes document envelopes |

**Action envelope shape** (what every brain returns):
```jsonc
{
  "mode": "command",
  "speak": "Opening Spotify and playing lo-fi.",
  "actions": [
    { "id": "s1", "action": "open_application", "parameter": "spotify" },
    { "id": "s2", "action": "spotify_control", "parameter": "play|lofi beats", "depends_on": "s1" }
  ]
}
```
Parameters are **pipe-delimited strings** (`"word|insert image|third"`), not structured objects.

---

## 6. Safety Stack (Guard)

There are four layers, and each module has one job:

```mermaid
flowchart LR
  P["Planned chain"] --> AG["1. action_guard.sanitize_actions - between steps"]
  AG --> GR["2. guard_rules.validate - within one step, deterministic"]
  GR --> GM["3. guard.review - LLM judgement, fails closed"]
  GM --> RT["action_router.run_guarded - timing: parallel vs serial"]
  RT -->|"Tier A / A-adjacent + rollback-safe"| PAR["guard runs alongside execution"]
  RT -->|"Gated or rollback-unsafe"| SER["guard first, then spoken confirmation, then execute"]
  SD["security_guard - structural deny"] -.->|"always on"| RT
```

| Layer | Module | Public API | Behaviour |
|---|---|---|---|
| Chain rules | [`action_guard.py`](file:///d:/Coding/Projects/Sensei/action_guard.py) | [`sanitize_actions(steps)`](file:///d:/Coding/Projects/Sensei/action_guard.py#L39) | Pure, no model. No `download_image` in the same chain as `search_image`; at most one download per chain; steps depending on a dropped step are dropped too |
| Step rules | [`guard_rules.py`](file:///d:/Coding/Projects/Sensei/guard_rules.py) | [`validate(action, parameter)`](file:///d:/Coding/Projects/Sensei/guard_rules.py#L465) → [`Verdict`](file:///d:/Coding/Projects/Sensei/guard_rules.py#L125); [`GuardToken`](file:///d:/Coding/Projects/Sensei/guard_rules.py#L80); [`Rule`](file:///d:/Coding/Projects/Sensei/guard_rules.py#L183); `GuardBypassError` | Is the action known, is the parameter shaped right, does the risk taxonomy object. Issues an **HMAC-signed `GuardToken`** bound to action + parameter hash + decision + timestamp |
| LLM guard | [`guard.py`](file:///d:/Coding/Projects/Sensei/guard.py) | [`review(action, parameter)`](file:///d:/Coding/Projects/Sensei/guard.py#L261), [`available()`](file:///d:/Coding/Projects/Sensei/guard.py#L345) | **Fails closed.** Missing key, timeout, truncated reply, bad JSON or unknown decision → FLAG (never ALLOW). Shape violations → BLOCK with no model call |
| Timing | [`action_router.py`](file:///d:/Coding/Projects/Sensei/action_router.py) | [`tier`](file:///d:/Coding/Projects/Sensei/action_router.py#L340), [`rollback`](file:///d:/Coding/Projects/Sensei/action_router.py#L365), [`parallel_ok`](file:///d:/Coding/Projects/Sensei/action_router.py#L370), [`run_guarded`](file:///d:/Coding/Projects/Sensei/action_router.py#L437) → `Outcome` | `Tier` = A / A-adjacent / GATED (GATED comes from `akira._is_dangerous_step`, never a separate list). `Rollback` = SAFE / UNSAFE / UNKNOWN (UNKNOWN treated as UNSAFE). The guard runs on a background thread because Selenium, COM and audio must stay on the main thread |
| Structural deny | [`security_guard.py`](file:///d:/Coding/Projects/Sensei/security_guard.py) | `assert_not_codebase_path`, `check_self_modification`, `check_destructive_command`, `is_system_critical_process` | Hard rules: Akira may never modify its own source code or kill critical system processes |

**Confirmation** is spoken. `get_akira_response` matches `CONFIRMATION_PHRASES` and the
affirmative-word regex `claude_handler._YES_WORDS`. For longer replies it calls
[`claude_handler.ask_confirmation`](file:///d:/Coding/Projects/Sensei/claude_handler.py#L2156).
Prompt-injection defence: indirect context is wrapped in `<untrusted_external_context>` tags,
and indirect app-open commands go through `gateway_client.validate_indirect_command` → `/v1/validate-command`.

---

## 7. Execution Layer (Hands)

**Single dispatch point:** [`executor.execute(action, parameter, guard_token)`](file:///d:/Coding/Projects/Sensei/executor.py#L6479).
Every action needs a guard token.

| Domain | Module / functions |
|---|---|
| **Browser (Selenium over CDP)** | `get_browser`, `browser_control`, `click_element`, `atomic_click`, `fill`, `scroll`, tabs (`new_tab`, `switch_tab`, `close_tab`, `list_open_tabs`, `open_site_tab`). Helpers: [`dom_extract.py`](file:///d:/Coding/Projects/Sensei/dom_extract.py), [`element_matcher.py`](file:///d:/Coding/Projects/Sensei/element_matcher.py), [`structural_ui.py`](file:///d:/Coding/Projects/Sensei/structural_ui.py). Setup: `browser_setup.py`, `setup_browser_patch.py` (adds `--remote-debugging-port` to browser shortcuts) |
| **Site controllers** | `youtube_control`, `netflix_control`, `meet_control`, `amazon_control`, `flipkart_control`, `github_control`, `gmail_compose`, `spotify_control`, `vscode_control` (all in `executor.py`) |
| **Files** | `create_file`, `read_file`, `write_file`, `edit_file`, `search_file`, `open_folder`, `list_folder`, `copy_files`, `move_files`, `delete_files`, `organize_folder`, `bulk_rename_files`, `compress_files`, `extract_files`, `summarize_file`, `file_to_doc` |
| **Clipboard** | `read_clipboard`, `write_clipboard`, `generate_to_clipboard` |
| **Apps / windows** | `open_application`, `safe_open_app`, `close_application`, `switch_window`, `maximize_window`, `minimize_window`, `screenshot`, `set_wallpaper` |
| **OS** | [`system_control.py`](file:///d:/Coding/Projects/Sensei/system_control.py): settings, Wi-Fi/Bluetooth, lock/sleep/hibernate/shutdown/restart, temp/recycle-bin/browser-cache cleanup, `performance_stats`. Volume and brightness are in `executor.py` |
| **Native UI** | [`native_ui.py`](file:///d:/Coding/Projects/Sensei/native_ui.py): Windows UI Automation (`click_native`, `toggle_setting`). Pixel and vision clicking were removed on purpose |
| **Microsoft Office** | [`office_control.py`](file:///d:/Coding/Projects/Sensei/office_control.py): Word / Excel / PowerPoint over COM, plus Teams open/focus |
| **Google Workspace (MCP)** | [`google_mcp.py`](file:///d:/Coding/Projects/Sensei/google_mcp.py) runs two MCP server instances (read-only and read-write) through [`mcp_client.py`](file:///d:/Coding/Projects/Sensei/mcp_client.py). Dispatchers: `calendar_control`, `docs_control`, `sheets_control`, `slides_control`, `gmail_control` (**strictly read-only**). Sharing is not wired |
| **Obsidian** | [`obsidian_api.py`](file:///d:/Coding/Projects/Sensei/obsidian_api.py) (Local REST API plugin), [`obsidian_context.py`](file:///d:/Coding/Projects/Sensei/obsidian_context.py) (focus-session state), [`obsidian_control.py`](file:///d:/Coding/Projects/Sensei/obsidian_control.py), [`repo_notes.py`](file:///d:/Coding/Projects/Sensei/repo_notes.py) (GitHub repo → linked notes) |
| **Images** | [`image_flow.py`](file:///d:/Coding/Projects/Sensei/image_flow.py) (search, pick, download), [`doc_image_plan.py`](file:///d:/Coding/Projects/Sensei/doc_image_plan.py) (adds images to a document after it's generated) |
| **Background work** | [`background_tasks.py`](file:///d:/Coding/Projects/Sensei/background_tasks.py): daemon thread per slow task (one that produces a file or note, not a spoken answer); announces when done through the main loop (`take_announcements`) |

---

## 8. Memory & Context

| Module | What it stores | Where |
|---|---|---|
| [`memory_control.py`](file:///d:/Coding/Projects/Sensei/memory_control.py) | Turn logs, saved facts: `log_turn`, `save_memory`, `search_memory`, `forget_today`, `wipe_all_memory` | `memory/` |
| [`memory_observer.py`](file:///d:/Coding/Projects/Sensei/memory_observer.py) | `observe_turn_async`: background extraction of facts | — |
| [`memory_compaction.py`](file:///d:/Coding/Projects/Sensei/memory_compaction.py) | Deletes daily logs older than 30 days, keeping lasting facts | — |
| [`session_context_cache.py`](file:///d:/Coding/Projects/Sensei/session_context_cache.py) | Full desktop state on turn 1, then **only what changed** each turn. App and tab names are made generic so no document titles leak. In memory only | RAM |
| [`session_crypto_logger.py`](file:///d:/Coding/Projects/Sensei/session_crypto_logger.py) | Generic session summaries, encrypted with Fernet | disk |
| [`procedural_memory/`](file:///d:/Coding/Projects/Sensei/procedural_memory) | Caches successful multi-step plans for replay without an LLM. Pipeline modes `shadow` (default) / `replay` / `off`. `scrubber.py` rejects PII, credentials and relative references ("this", "that"); `tags.py` allows only plans the guard would allow (default-deny); Fernet key wrapped with DPAPI | encrypted SQLite |

---

## 9. Local File Index

[`file_index/`](file:///d:/Coding/Projects/Sensei/file_index): local filename and content search.
- `db.py`: SQLite + FTS5 triggers, NTFS compression, VACUUM maintenance
- `scanner.py`: first full scan that skips excluded folders during the walk; exports drive maps
- `watcher.py`: watchdog-based live sync
- `content_extractor.py`: low-priority background text extraction
- `search.py`: `is_sensitive_file` filter; **content search is tier-gated**
- `config.py`: tracks drives by volume serial (so the index survives drive-letter changes) and holds scope config
- Public API: `init_file_index`, `search_files`, `manage_index_scope`, `get_index_stats`

---

## 10. Tiers, Quotas & Model Pool

### 10.1 Tier table ([`tiers.py`](file:///d:/Coding/Projects/Sensei/tiers.py))
**Five layers, each switchable on its own** via env vars. `AKIRA_TIER` is the default for any layer not set:

| Env var | Layer |
|---|---|
| `AKIRA_HEAD_TIER` | Head (brain) |
| `AKIRA_GUARD_TIER` | Guard model |
| `AKIRA_SERVANT_TIER` | Servant for A / A-adjacent work |
| `AKIRA_SERVANT_GATED_TIER` | Servant for Gated work |
| `AKIRA_GUARD_MODE_TIER` | Parallel / serial / reliability-gate policy |

`warnings()` reports three known-bad combinations at startup but still allows them.
Gated actions also go through the **reliability ledger**.

### 10.2 Reliability ledger ([`reliability.py`](file:///d:/Coding/Projects/Sensei/reliability.py))
The "20-run gate": a risky action type stays on probation until it has a record of
successes (`record`, `cleared`, `remaining`, `status`).

### 10.3 Model pool ([`model_pool.py`](file:///d:/Coding/Projects/Sensei/model_pool.py))
`ModelPoolManager` rotates between free Groq models (27B+ class), reads rate-limit reset
headers (`parse_reset_seconds`), raises `PoolExhaustedError`, can fall back to a local model
(`set_local_floor_runner`), and spaces out multi-step chains (`throttle_chain_step`).

### 10.4 Hardware gate ([`hardware_gate.py`](file:///d:/Coding/Projects/Sensei/hardware_gate.py))
Checks RAM/VRAM/GPU (`probe`, `capability`), works out GPU layers, finds the llama binary and
GGUF files, starts and health-checks a local llama server (`runtime_verified`,
`local_serving_status`). Fails closed: `NotVerified` unless the server is proven to work.

### 10.5 Gemini quota ([`akira_quota.py`](file:///d:/Coding/Projects/Sensei/akira_quota.py))
One shared daily counter for Gemini free-tier requests.

---

## 11. Thin Server Gateway

[`gateway_server/`](file:///d:/Coding/Projects/Sensei/gateway_server) (FastAPI + Redis + SQLite/Postgres):

| Endpoint | Purpose |
|---|---|
| `GET /health` | Health check |
| `POST /v1/auth/exchange` | Exchanges a one-time code + nonce for a JWT (HS256, 30 min), refresh token and tier |
| `POST /v1/auth/refresh` / `/v1/auth/revoke` | Session lifecycle |
| `POST /v1/validate-command` | Rejects shell metacharacters, `..`, and strings over 260 chars in indirect commands |
| `POST /v1/route` | Proxies model calls with the quota checked first: Claude up to the daily cap, then Groq fallback, then 429 |
| `GET /v1/quota` | Usage summary |

- **Quotas** ([`quota.py`](file:///d:/Coding/Projects/Sensei/gateway_server/quota.py)): Standard 30 / Pro 53 Claude turns per day, then a Groq fallback capped at 250; resets at 00:00 UTC. If Redis is down, it degrades to the Groq fallback and counts in memory
- **Subscriptions** ([`subscriptions.py`](file:///d:/Coding/Projects/Sensei/gateway_server/subscriptions.py)): signup, trials, day-5 nudge, payment method, trial expiry, price-change notices, a promotion counter backed by Postgres
- **Zero content logging**: prompts and completions are never stored ([`upstream.py`](file:///d:/Coding/Projects/Sensei/gateway_server/upstream.py))
- **Free tier never calls the gateway**; the server rejects Free tokens with 403
- **Client side**: [`gateway_client.py`](file:///d:/Coding/Projects/Sensei/gateway_client.py) (`call_route`, `get_valid_jwt`, `refresh_jwt`), [`auth_flow.py`](file:///d:/Coding/Projects/Sensei/auth_flow.py) (browser login with a callback on `127.0.0.1:8765`)
- **No BYOK** (users can't bring their own API keys). `AKIRA_DEV_DIRECT_KEYS=true` switches to `.env` keys for development and prints a loud warning banner

---

## 12. Teaching Mode

[`teaching/`](file:///d:/Coding/Projects/Sensei/teaching): a local adaptive tutor. Run it with
`python -m teaching [--demo] [--no-browser]`.

- **Server** (`server.py`): binds to 127.0.0.1 on a random port and requires a token. Already a small **local web app**
- **Pipeline** (`pipeline.py`): the HEAD plans the course (syllabus, roadmap, sources); the WORKER writes lessons, quizzes and Mermaid diagrams just in time. Functions: `plan_topic`, `begin_course`, `generate_lesson`, `submit_quiz`, `calibrate`, `evaluate_feynman`, `check_relevance`
- **Adaptation** (`heuristics.py`): quiz grading and next-step decisions are local rules; a model is called only when a threshold is crossed
- **LLM access** (`llm.py`): **free tier only, Claude is never called**; tries free OpenAI-compatible endpoints in order
- **Schema** (`schema.py`): checks all model output before it's written (Mermaid sanitizing, HTML stripping, quiz validation)
- `demo.py` seeds a sample course that works offline

---

## 13. Verification & Tests

**Acceptance gates** (run from the repo root):
| Script | Checks |
|---|---|
| [`verify_tiers.py`](file:///d:/Coding/Projects/Sensei/verify_tiers.py) | Tier table, layer independence, inert slots, no-spend, ledger, probation, failsafe |
| [`verify_akira_head.py`](file:///d:/Coding/Projects/Sensei/verify_akira_head.py) | Head schema translation, shared quota, no silent escalation |
| [`verify_guard_wiring.py`](file:///d:/Coding/Projects/Sensei/verify_guard_wiring.py) | Every path actually reaches the guard; the router is the only way in; who triggered each action is recorded |
| [`verify_guard_coverage.py`](file:///d:/Coding/Projects/Sensei/verify_guard_coverage.py) | Static AST check: every dispatchable action has a rule and fails closed |
| [`verify_router.py`](file:///d:/Coding/Projects/Sensei/verify_router.py) | Router tables, policy, concurrency, guard thread fails closed (runs offline) |
| [`verify_hardware_gate.py`](file:///d:/Coding/Projects/Sensei/verify_hardware_gate.py) | Thresholds, fail-closed, CPU-only, live check |
| [`verify_servant_tier.py`](file:///d:/Coding/Projects/Sensei/verify_servant_tier.py) | **Live** provider API checks, nothing mocked |

**Unit / integration tests:** 28 files in [`tests/`](file:///d:/Coding/Projects/Sensei/tests),
covering guard parity and structural enforcement, safety boundaries, codebase protection,
file index, procedural memory, model pool, gateway quota, Redis outage, tiered routing,
session context, teaching mode, and live flow traces.
Plus [`adapter_agreement_harness.py`](file:///d:/Coding/Projects/Sensei/adapter_agreement_harness.py),
which runs a regression and agreement suite for the local adapter.

---

## 14. Configuration

Main `.env` keys (see [`.env.example`](file:///d:/Coding/Projects/Sensei/.env.example)):

| Key | Purpose |
|---|---|
| `GROQ_API_KEY`, `GROQ_MODEL` | Free Head and servants |
| `ANTHROPIC_API_KEY` | Claude (dev-direct only; production goes through the gateway) |
| `GEMINI_API_KEY` | Long-form content |
| `AKIRA_TIER`, `AKIRA_*_TIER` | Tier layers (§10.1) |
| `AKIRA_DISABLE_CLAUDE` | Run entirely on free APIs |
| `AKIRA_DEV_DIRECT_KEYS` | Skip the gateway in development |
| `AKIRA_PROCEDURAL_MEMORY_MODE` | `shadow` / `replay` / `off` |
| `AKIRA_DEBUG_DUMP_PROMPTS` | Turns on [`prompt_dump.py`](file:///d:/Coding/Projects/Sensei/prompt_dump.py) capture |
| `AKIRA_JWT_SECRET`, Redis URL | Gateway |
| `AKIRA_LOCAL_MODEL_PATH` | Local GGUF |

Helpers: `start_ai_engines.bat` (starts local engines) and `auto_commit_watcher.py` (auto-commits by line delta, a dev tool).

---

## 15. Known Gaps, Stale Docs & Tech Debt

> [!WARNING]
> **`PROJECT_CONTEXT_HANDOUT_FOR_CLAUDE.md` lists functions that don't exist** (around lines 342–345):
> `verify_guard_token`, `review_action`, `check_action_risk`, `is_confirmation_granted`.
> The real APIs are `guard_rules.validate`, `GuardToken`, `guard.review`, `action_router.tier` /
> `run_guarded`, `action_guard.sanitize_actions`, and spoken confirmation inside `akira.get_akira_response`.
> Its "<0.1ms, 0 tok" claim for the reflex layer is also unmeasured.

| # | Issue | Where |
|---|---|---|
| 1 | **Docs contradict each other on Gemini.** The `tiers.py` docstring says "Gemini has been completely removed", but `gemini_head.py`, `gemini_content.py` and `akira_quota.py` are still present and imported | `tiers.py` L30–31 |
| 2 | **Docs contradict each other on local models.** `tiers.py` says "no local inference runtime exists… `LocalModel.resolve()` always returns Unavailable", but `hardware_gate.py` can start a llama server and `Akira/` ships GGUF adapters | `tiers.py` L55–63 vs `hardware_gate.py` |
| 3 | **Very large files**: `executor.py` (6.5k lines), `claude_handler.py` (2.6k), `akira.py` (2.1k), `office_control.py` (2k) | — |
| 4 | **`claude_handler.py` is misnamed.** It also owns TTS, echo cancellation and repo-notes code, not only Claude | — |
| 5 | **Global mutable state** for pending confirmations and the shared Selenium driver. Can't support more than one user or one concurrent session | `akira.py`, `executor.py` |
| 6 | **Parameters are pipe-delimited strings**, not typed objects, which is fragile to parse | everywhere |
| 7 | Free / Standard **servant layer is inert** without a local runtime (by design, reported by `warnings()`) | `tiers.py` |
| 8 | Python distribution means local checks can be edited by the user; compiling and signing is on the roadmap | README §7 |
| 9 | `.env`, `credentials.json` and the `Akira/` GGUF models are **gitignored**. Secrets are safe, but a fresh clone has **no local models**, so they have to be shared separately. `.gitignore` has been saved as UTF-16 four times before (which silently disables every rule); see its header | `.gitignore` |
| 10 | Google sharing tools aren't wired; Gmail is read-only | `*_control.py` |

---

## 16. Master Function Directory (Verified)

Public, top-level functions only. Line numbers are from the 2026-10-18 scan.

| Module | Key API |
|---|---|
| `akira` | `record_command` L526 · `transcribe_command` L548 · `speak_and_wait` L645 · `run_actions` L827 · `guard_action_envelope` L1131 · `handle_response` L1300 · `get_akira_response` L1545 |
| `claude_handler` | `resolve_tier` L110 · `servant_or_none` L130 · `deliberate` L1450 · `ask_akira` L1884 · `record_action_results` L1995 · `synthesize_action_reply` L2065 · `ask_confirmation` L2156 · `summarize_text` L2220 · `speak` L2415 · `speak_async` L2573 |
| `tiered_classifier` | `decompose_utterance` L103 · `check_chain_independence` L153 · `classify` L422 · `normalize_action_step` L1358 · `classify_and_synthesize` L1553 · `escalate_to_free_brain` L1595 |
| `gemini_head` | `readiness` L242 · `route` L1434 · `CapReachedEscalate` L1466 |
| `servant_clients` | `call_openai_compatible` L142 · `call_json` L244 · `ServantUnavailable` L57 |
| `action_guard` | `sanitize_actions` L39 |
| `guard_rules` | `GuardToken` L80 · `Verdict` L125 · `Rule` L183 · `validate` L465 |
| `guard` | `review` L261 · `available` L345 |
| `action_router` | `Tier` L90 · `Rollback` L98 · `tier` L340 · `rollback` L365 · `parallel_ok` L370 · `Outcome` L412 · `run_guarded` L437 |
| `security_guard` | `assert_not_codebase_path` L96 · `is_system_critical_process` L127 · `check_self_modification` L186 · `check_destructive_command` L208 |
| `executor` | `execute` L6479 · `get_browser` L782 · `click_element` L1074 · `get_pc_context` L969 · `open_application` L5666 · `fill` L6098 |
| `background_tasks` | `should_background` L99 · `start` L133 · `take_announcements` L218 · `status_line` L235 |
| `session_context_cache` | `SessionContextCache` L203 · `get_cache` L495 |
| `procedural_memory.pipeline` | `check_procedural_recall` L109 · `stage_pending_derivation` L196 |
| `model_pool` | `ModelPoolManager` L361 · `get_pool` L753 · `throttle_chain_step` L761 |
| `tiers` | `plan_for` L99 · `head` L228 · `guard` L262 · `servant` L283 · `guard_mode` L364 · `gated_available` L386 · `warnings` L482 |
| `reliability` | `record` L106 · `cleared` L133 · `status` L160 |
| `hardware_gate` | `probe` L356 · `capability` L402 · `runtime_verified` L655 · `local_serving_status` L714 |
| `gateway_client` | `get_valid_jwt` L78 · `call_route` L125 · `validate_indirect_command` L186 |
| `gateway_server.main` | `auth_exchange` L101 · `auth_refresh` L134 · `validate_command` L161 · `route_call` L168 · `get_quota` L243 |
| `gateway_server.quota` | `check_and_increment_turn` L96 · `get_user_quota_summary` L215 |
| `file_index` | `init_file_index` L51 · `search_files` L131 · `manage_index_scope` L144 · `get_index_stats` L207 |
| `teaching.pipeline` | `plan_topic` L181 · `begin_course` L234 · `generate_lesson` L278 · `submit_quiz` L451 · `evaluate_feynman` L573 |
