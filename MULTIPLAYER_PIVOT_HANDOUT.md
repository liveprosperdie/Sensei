# Multiplayer Agents — Pivot Handout

> **Document Version:** 1.0 (Pivot Plan)
> **Target Audience:** Co-Founders, Core Engineering, Claude / AI collaborators
> **Source Repository:** `liveprosperdie/Sensei` (Akira desktop assistant)
> **Status:** Proposal. The vertical has **not** been picked yet (see §9).

---

## Table of Contents
1. [Problem Statement](#1-problem-statement)
2. [The Vision](#2-the-vision)
3. [Product Form: A Web App](#3-product-form-a-web-app)
4. [Core Primitives](#4-core-primitives)
5. [System Architecture](#5-system-architecture)
6. [Reuse Map: What We Take From Akira](#6-reuse-map-what-we-take-from-akira)
7. [Guard → Team Approval Gate (Detailed)](#7-guard--team-approval-gate-detailed)
8. [MVP Roadmap](#8-mvp-roadmap)
9. [Choosing the Vertical](#9-choosing-the-vertical)
10. [The Demo](#10-the-demo)
11. [Hard Problems & Risks](#11-hard-problems--risks)
12. [Tech Stack](#12-tech-stack)
13. [Open Decisions](#13-open-decisions)

---

## 1. Problem Statement

Google Docs beat Word and Figma beat Photoshop because they turned solo tools into
places where teams work together. AI hasn't had that moment yet. Working with an agent
is still single-player: a private chat box, and at best a read-only transcript link.

Agents now run tasks that take hours, days or weeks. Work at that scale pulls in many
people. **Anyone on the team should be able to drop into a live agent session to watch
it, redirect it, and hand it off**, the way they would with a human teammate.

**Our goal:** build AI that is multiplayer by default.

---

## 2. The Vision

> **The product is the session, not the chat.**

An agent session is a **lasting, shared object** that anyone can open by URL, like a
Figma file or a Google Doc.

- Humans **and** agents work in the same session.
- It keeps running when everyone closes their laptops.
- Anyone with access can watch, steer, approve, or pick it up later.
- Every action records who caused it: which human, which agent, which approval.

Every Google Docs-style product won with the same four pieces. We apply them to agents:

| Collaboration Ingredient | Google Docs / Figma | Multiplayer Agents |
|---|---|---|
| Single source of truth | The document | The **session event log** |
| Live presence | Cursors and avatars | Who's watching, who's driving |
| Clear editing control | Edit vs. suggest mode | **Driver** vs. **suggester** roles; instruction queue |
| History and attribution | Version history | Replayable, attributed timeline; fork from any step |

---

## 3. Product Form: A Web App

**Yes, the main product is a web app.** Joining by link is the whole idea, and only
the browser makes that zero-install.

| Layer | Form | Why |
|---|---|---|
| **Main UI** | Web app (Next.js or Vite + React) | Shareable URLs, live timeline, presence, steering box, approval cards |
| **Backend** | Python FastAPI, grown from `gateway_server/` | Keeps our existing Python agent logic; adds WebSockets, Postgres, Redis |
| **Agent runner** | Cloud workers and sandboxes | Tasks survive any one person going offline |
| **Notifications** | Slack / Teams bot, email | "Agent needs your approval": approve from Slack or click through |
| **Later (optional)** | CLI / VS Code extension | Only if we pick the engineering vertical |

**Not carried over:** Akira's voice loop and Windows desktop control. Voice could come
back later as a feature (asking the session out loud to catch you up), but it isn't the core.

---

## 4. Core Primitives

### 4.1 Session Event Log (build this first)
Each session is an **append-only list of events**, and each event records who caused it.

```jsonc
{
  "session_id": "sess_8f2a",
  "seq": 142,
  "ts": "2026-10-18T12:01:33Z",
  "actor": { "type": "human", "id": "user_priya" },   // or { "type": "agent", "id": "agent_main" }
  "kind": "instruction",                                // instruction | plan | tool_call | tool_result
                                                        // | approval_request | approval | checkpoint | summary
  "payload": { "text": "Don't refund yet, check the order history first." },
  "parent_seq": 139
}
```

Everything is built on top of this log:
- **Live view**: send new events to everyone watching.
- **Replay and audit**: scroll back through what happened, and who did it.
- **Handoff**: a new human or agent reads the log and continues.
- **Branching**: "fork from step 12 and try it another way."

### 4.2 Presence & Roles
| Role | Can watch | Can suggest | Can steer directly | Can approve risky actions |
|---|---|---|---|---|
| Observer | ✅ | ❌ | ❌ | ❌ |
| Contributor | ✅ | ✅ | ❌ | ❌ |
| **Driver** (one at a time) | ✅ | ✅ | ✅ | depends on policy |
| Approver | ✅ | ✅ | ❌ | ✅ |

The driver role can be passed to someone else ("take the wheel").

### 4.3 Steering (the hard, valuable part)
- **Instruction queue:** instructions from humans go into a queue. The agent reads it at
  **safe points**, meaning between steps and never in the middle of a tool call.
- **Driver vs. suggester:** only the driver's instructions apply immediately. Other people's
  suggestions show up for the driver to accept or reject, like Google Docs suggestions.
- **Interrupt and keep progress:** the agent saves a checkpoint after every step. A redirect
  keeps the finished work and replans only what's left.

### 4.4 Catch-Up & Handoff
For tasks that run for days, this matters more than the live view.
> "Since you last looked (6h ago): 14 steps done, ticket escalated to tier 2,
> **2 decisions waiting on you**: approve $120 refund, confirm the shipping address."

The system tracks where each user last read up to in the log, and generates the summary
from the events after that point.

### 4.5 Team Approvals
Risky actions pause the session and show an **approval card** to eligible approvers.
Policies can require one approver or **N of M** approvers. See §7.

---

## 5. System Architecture

```mermaid
flowchart LR
  subgraph Clients["Browsers"]
    A["Teammate A - watching"]
    B["Teammate B - driving"]
    C["Teammate C - approver"]
  end
  SL["Slack / Teams bot"]

  A & B & C <-->|"WebSocket: events and presence"| GW["Session Gateway (FastAPI)"]
  SL <-->|"approvals, notifications"| GW
  GW --> LOG[("Event Log - Postgres")]
  GW <--> BUS["Redis pub/sub + instruction queue"]
  BUS <--> RUN["Durable Agent Runner"]
  RUN --> PLAN["Planner / Brain (Claude, Groq, Gemini)"]
  RUN --> GUARD["Guard + Team Approval Gate"]
  GUARD -->|"needs sign-off"| GW
  RUN --> TOOLS["Cloud tools: Workspace, CRM, helpdesk, sandboxes"]
  RUN --> LOG
```

### Request lifecycle: a teammate redirects the agent mid-task
```mermaid
sequenceDiagram
  participant U as Teammate (Driver)
  participant GW as Session Gateway
  participant Q as Instruction Queue
  participant R as Agent Runner
  participant L as Event Log
  U->>GW: "Check order history before refunding"
  GW->>L: append instruction event (actor = user)
  GW->>Q: enqueue instruction
  GW-->>U: broadcast event to all viewers
  R->>R: finish current step, write checkpoint
  R->>Q: read queue at safe point
  R->>R: replan the remaining steps, keep finished results
  R->>L: append plan event (actor = agent)
  L-->>GW: new events
  GW-->>U: live update to everyone in the session
```

---

## 6. Reuse Map: What We Take From Akira

### ✅ Keep and adapt (head start)
| Akira Module | What it does today | Role in the new product |
|---|---|---|
| [`action_guard.py`](file:///d:/Coding/Projects/Sensei/action_guard.py) → `sanitize_actions()` | Rules that check how steps in a chain relate to each other (no LLM involved) | Chain-level policy checks before a plan runs |
| [`guard_rules.py`](file:///d:/Coding/Projects/Sensei/guard_rules.py) → `validate()`, `GuardToken`, `Verdict` | Per-step rule checks plus HMAC-signed tokens | Risk classification; tokens extended with **approver identity** |
| [`guard.py`](file:///d:/Coding/Projects/Sensei/guard.py) → `review()` | LLM second opinion that fails closed | Same role, now for cloud tools |
| [`action_router.py`](file:///d:/Coding/Projects/Sensei/action_router.py) → `tier()`, `rollback()`, `run_guarded()` | Risk tiers, how reversible an action is, guarded execution | Decides when an approval card is needed; reversibility info shown in the UI |
| [`akira.py`](file:///d:/Coding/Projects/Sensei/akira.py#L827-L867) → `run_actions()` | Runs chains of steps with `depends_on` and `{{stepX.result}}` substitution | Core of the headless agent runner (voice and global state removed) |
| [`session_context_cache.py`](file:///d:/Coding/Projects/Sensei/session_context_cache.py) | Sends only what changed in state between turns | Smaller context for the model; catch-up summaries |
| [`reliability.py`](file:///d:/Coding/Projects/Sensei/reliability.py), [`model_pool.py`](file:///d:/Coding/Projects/Sensei/model_pool.py), [`tiered_classifier.py`](file:///d:/Coding/Projects/Sensei/tiered_classifier.py) | Retries, model fallback, fast vs. deep routing | Keeps tasks that run for days alive through flaky APIs |
| [`gateway_server/`](file:///d:/Coding/Projects/Sensei/gateway_server/main.py) | FastAPI, JWT auth, Redis quotas, rate limits, upstream model proxy | Starting point for the Session Gateway |
| [`security_guard.py`](file:///d:/Coding/Projects/Sensei/security_guard.py) | Wraps outside content in `<untrusted_external_context>` tags | Prompt-injection defence for tool output **and** teammate input |
| [`google_mcp.py`](file:///d:/Coding/Projects/Sensei/google_mcp.py), [`docs_control.py`](file:///d:/Coding/Projects/Sensei/docs_control.py), [`sheets_control.py`](file:///d:/Coding/Projects/Sensei/sheets_control.py), [`mcp_client.py`](file:///d:/Coding/Projects/Sensei/mcp_client.py) | Google Workspace and MCP tools that already run in the cloud | First set of agent tools |

### 🔧 Rework
| Module | Problem | Change |
|---|---|---|
| [`background_tasks.py`](file:///d:/Coding/Projects/Sensei/background_tasks.py) | Threads in one process; state lost on restart | Durable queue (Redis Streams to start, Temporal/Inngest later) |
| [`procedural_memory/`](file:///d:/Coding/Projects/Sensei/procedural_memory) | SQLite encrypted with Windows DPAPI, so it belongs to one Windows user | Postgres with team/workspace scoping |
| [`auth_flow.py`](file:///d:/Coding/Projects/Sensei/auth_flow.py) | Desktop loopback login | Web login with OAuth (Google / Slack) |

### ❌ Drop
- **Voice:** `audio_pipeline.py`, `akira.onnx`, `speech_head.py`, `calibrate_mic.py`, `avatar_ui.py`
- **Local desktop control:** `office_control.py` (Win32 COM), `system_control.py`, `native_ui.py`,
  `structural_ui.py`, local Selenium / `chromedriver.exe`

> [!WARNING]
> The function directory in `PROJECT_CONTEXT_HANDOUT_FOR_CLAUDE.md` (lines ~342–345) lists
> `verify_guard_token`, `review_action`, `check_action_risk` and `is_confirmation_granted`.
> **None of these functions exist in the code.** The real APIs are the ones in the table above
> (`guard_rules.validate`, `GuardToken`, `guard.review`, `action_router.run_guarded`,
> `action_guard.sanitize_actions`). Fix that handout before giving it to anyone else.

---

## 7. Guard → Team Approval Gate (Detailed)

Today a risky step stops and asks the one user to say "yes" out loud. In the new product
the same pipeline produces an **approval card** that any eligible teammate can act on.

```mermaid
flowchart TD
  S["Planned step"] --> AG["action_guard.sanitize_actions - chain rules"]
  AG --> GR["guard_rules.validate - per-step rules + risk"]
  GR -->|"safe"| EX["Execute"]
  GR -->|"risky / flagged"| GM["guard.review - LLM second opinion, fails closed"]
  GM -->|"ALLOW"| EX
  GM -->|"FLAG"| AC["Approval card shown to approvers"]
  GM -->|"BLOCK"| BL["Blocked; logged and shown in the timeline"]
  AC -->|"N of M approve"| TK["Issue GuardToken with approver IDs"]
  TK --> EX
  AC -->|"reject / timeout"| BL
```

**Changes to `GuardToken`:**
- Add `session_id`, `approver_ids: list[str]`, and `policy_id` to the signed payload.
- Keep signing a hash of the parameters, so an approval can't be reused for a different action.
- Approvals expire after a short time (the current token expiry logic stays).

**Policy example:**
```yaml
policies:
  refund_over_100:
    match: { action: "issue_refund", amount_gt: 100 }
    approvers: { role: "approver", required: 2 }
    timeout_minutes: 120
  send_external_email:
    match: { action: "send_email", external: true }
    approvers: { role: "driver", required: 1 }
```

---

## 8. MVP Roadmap

| Phase | Weeks | Deliverable | Built from |
|---|---|---|---|
| **1. Headless engine** | 1–2 | `run_actions` taken out of `akira.py`; voice and global state removed; every step writes events | `akira.py`, `action_router.py` |
| **2. Session gateway** | 2–3 | Session rooms, WebSocket stream, presence, instruction queue, event log in Postgres | `gateway_server/` |
| **3. Team approvals** | 3–4 | Approval cards, N-of-M policies, approver identity in `GuardToken`, Slack approve button | `guard*.py`, `action_router.py` |
| **4. Catch-up and handoff** | 4–5 | Per-user read position, "since you last looked" summaries, passing the driver role | `session_context_cache.py` |
| **5. Web UI** | 5–6 | Live timeline, presence avatars, steering box, approval cards, fork from any step | New (React) |
| **6. Durability** | 6+ | Sessions survive restarts (checkpoints + durable queue), sandboxed tool execution | `background_tasks.py`, `reliability.py` |

**Done criteria for the MVP:** 3 users in one session; the agent keeps running when every
browser is closed; a redirect mid-task keeps the finished steps; a 2-of-3 approval gates a
risky action; a user joining late gets a correct catch-up.

---

## 9. Choosing the Vertical

Going horizontal ("every kind of work") is too much for a small team, and engineering is
already crowded (Cursor, Devin, Replit, Claude Code). **Pick one vertical.**

| Vertical | Fit with the problem | Fit with our code | Notes |
|---|---|---|---|
| **Support ticket resolution** ⭐ recommended | Several people work one ticket; handoffs all the time; approvals like refunds come up naturally | Guard and approvals are a real advantage | Integrate Zendesk / Intercom / Freshdesk |
| **Sales deal rooms** | Many people work one deal over weeks; "catch me up" is the killer feature | Workspace tools, catch-up | Buyers have budget; integrate CRM (HubSpot / Salesforce) |
| **Analyst / finance models** | Teams build one model together | Some Excel/Sheets tooling | Slower to sell into |
| **Engineering** | Clear demand | Weakest; would need sandboxes and Git tools | Most crowded |

> [!IMPORTANT]
> A vertical where we **personally know users** beats this ranking. Decide before Phase 3,
> because the tools and approval policies depend on it.

---

## 10. The Demo

> Three people open **one URL**. The agent is working a support ticket.
> 1. **Priya (driver)** watches it pull order history and draft a reply.
> 2. **Arjun** suggests "check the warranty first". Priya accepts, and the agent replans
>    while keeping the steps it already finished.
> 3. The agent proposes a $150 refund. An **approval card** appears for Arjun and Meera.
>    Both approve; one of them does it from Slack.
> 4. **Meera** joined late and got a 3-line catch-up the moment she opened the link.
> 5. Everyone closes their laptop. The agent finishes and posts a summary to Slack.

---

## 11. Hard Problems & Risks

| Area | Risk | Mitigation |
|---|---|---|
| Steering conflicts | Two people steer at once | One driver plus suggestions; queue read only at safe points |
| Long-running reliability | Crashes, rate limits, tasks that run for days | Checkpoint after every step; durable queue; model fallback (`model_pool.py`) |
| Prompt injection | Tool output or a teammate's input takes over the agent | Untrusted-content tags; every event attributed; guard fails closed |
| Cost | Hours of agent runtime | Send only state changes to the model; cheap models for routing; quotas per session (`gateway_server/quota.py`) |
| Trust / compliance | Teams fear agents taking real actions | Approval policies, full audit log, rollback labels from `action_router.rollback()` |
| Competition | Incumbents add a "share session" button | Go deep on one vertical: steering, approvals and catch-up, not just sharing |

---

## 12. Tech Stack

| Concern | Choice | Notes |
|---|---|---|
| Frontend | Next.js or Vite + React, vanilla CSS | Live timeline, presence, approval cards |
| Realtime | FastAPI WebSockets + Redis pub/sub | Move to Liveblocks/Ably only if needed |
| Backend | Python FastAPI (from `gateway_server/`) | Keeps the existing Python agent code |
| Database | Postgres (Supabase is fine) | Event log, sessions, teams, policies |
| Queue / durability | Redis Streams → Temporal / Inngest | Start simple |
| Models | Claude, Groq, Gemini via `model_pool.py` | Fallback already built |
| Sandboxes | E2B / Modal / Docker | Only if tools need code execution |
| Auth | OAuth (Google, Slack) + JWT | Replaces the desktop loopback login |
| Notifications | Slack app, email | Approvals and catch-up summaries |

---

## 13. Open Decisions

1. **Context:** hackathon, accelerator application, or a real startup pivot? This decides
   how much we build properly versus mock for the demo.
2. **Vertical:** support (recommended), sales, analysts, or one where we know users personally?
3. **Team:** how many people, and who owns the frontend? The live UI is half the product.
4. **Repo:** start a new repo and copy modules over, or restructure Sensei in place?
   *Recommendation:* new repo; copy the guard, router and executor modules with their tests.
5. **Akira's future:** keep the desktop assistant as a separate product, or retire it?
