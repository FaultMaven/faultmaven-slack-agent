# FaultMaven Slack Agent — Design

> Authoritative design for the FaultMaven Slack AI agent. Replaces an earlier
> "Option B raw-webhook" proposal (`docs/PRODUCT_BLUEPRINT.md`, removed — see git
> history) that predated the decision to rebuild on Bolt's Assistant container.

---

## 0. TL;DR — what we are building and why

A **Slack-native AI troubleshooting copilot** that brings FaultMaven's
investigation engine into the place incidents actually happen — Slack threads and
the AI side panel — with full feature parity to the
[FaultMaven Copilot browser extension](https://github.com/FaultMaven/faultmaven-copilot),
backed by the existing **FaultMaven core API** (`faultmaven`).

Two goals drive every decision, and they are **complementary, not in tension**:

1. **Business value** — deliver Copilot-grade troubleshooting (turn-based
   investigations, evidence capture, hypotheses, suggested actions, knowledge
   grounding, reports) using the FaultMaven API server as the backend.
2. **A trustworthy, Slack-native experience** — a multi-workspace,
   publicly-installable (App Directory-eligible) agent built on Slack's own
   AI-App capabilities, so it feels native rather than bolted-on and enterprises
   can adopt it with confidence.

### Decisions locked

| Decision | Choice | Rationale |
|---|---|---|
| Framework | **Rebuild on Bolt for Python** (replace the raw-FastAPI skeleton) | Unlocks the Slack AI-App primitives that make the agent feel native; the skeleton uses none of them. |
| Primary UX | **Assistant / AI-App container** (side panel) + channel `app_mention` (+ auto-continue) + the **Ask** message shortcut | The side panel is the natural home for a 1:1 investigation; channels are the war room. We serve both. |
| Interaction model | **Explicitly summoned, then thread-scoped** — a mention or shortcut *creates* an owned investigation; plain replies in that thread **auto-continue** it (no re-ping), but the agent acts only on threads it already owns (§5). One turn per thread, **drop-if-busy** (§5.3). | Deliberate creation protects the soundness guarantee and keeps the agent non-ambient; in-thread continuity is the natural UX once summoned; the linear backend can't reconcile N:1 concurrency, so strict turn-taking lives agent-side. |
| Case scoping & lifecycle | **Thread-scoped collaborative cases shared to the workspace's Team**, with offer-to-close / auto-close-on-inactivity, and terminal-is-permanent (never reopened) (§6) | A Slack thread never "closes" on its own; the agent must supply the lifecycle drivers a Copilot user did by hand, so cases stay bounded and the knowledge flywheel keeps turning. |
| Required Slack tech | **Slack AI capabilities only** | Assistant container, suggested prompts, streaming, `set_status`, feedback. Directly serves the business need. MCP / Real-Time Search deferred (§14). |
| Deploy / auth | **Cloud OAuth, multi-workspace** | Slack workspace ↔ a FaultMaven **Team** (within the customer's **enterprise**, the isolation boundary); per-user FaultMaven account linking. |
| Privacy posture | **Subscribe-and-gate** — `message.channels`/`message.groups` for in-thread continuity, but act only on already-owned threads (never ambient) | Same enterprise-trust "no firehose" guarantee as strict mention-only, with the in-thread UX; ownership gate does the filtering. |
| Backend integration | **FaultMaven REST** (`/cases`, `/cases/{id}/turns`, `/reports`, `/knowledge`) | Carries the case state machine, evidence pipeline, and milestones. |

### The one bug to fix no matter what

The original skeleton posts to **`POST /api/v1/investigations/turn`, which does
not exist.** The real contract is: **create a case**
(`POST /api/v1/cases`) → **submit turns**
(`POST /api/v1/cases/{case_id}/turns`, *multipart form-data*). See §8.

### Implementation status (this doc is design intent, not all shipped)

| State | Surfaces / features |
|---|---|
| **Built** | Assistant side panel (§4.1) · `@mention` + **auto-continue** (§4.2, §5.2) · **Ask** message shortcut (§4.3) · file-evidence ingestion (§5.4) · **one-turn-per-thread drop-if-busy** with ⏭️ + replier `@mention` (§5.3) · suggested-action buttons (§9.2), including the **save-as-data offer** for output typed into a message and its data-box modal (contract 13.3.0) · thread→case map · **graceful replies when a case is missing or concluded** (§6.4, §6.4a) · preflight doctor · **HTTP/Events transport + multi-workspace OAuth** with a Postgres `InstallationStore`/`OAuthStateStore` (§10.1) — `SLACK_TRANSPORT=http`, hosted per `docs/HOSTING.md`; Socket Mode remains the local-dev transport · **install-time workspace→Team binding** (§10.1a) — a per-workspace service account (`slack-<team id>`) holding a rotating refresh credential, stored beside its installation (`binding.py`, `pending_binds.py`, `workspace_credentials.py`). A workspace that is not bound falls back to the process-wide default account, or is refused under `FAULTMAVEN_REQUIRE_WORKSPACE_BINDING=true`. |
| **Designed, not yet built** | per-user FaultMaven account linking (§10.2) — every turn runs as the workspace's service account · token-streaming reasoning timeline (§9.1 v2) · terminal-state reports (§8.2) · case-lifecycle drivers — offer-to-close / auto-close-on-inactivity (§6.2). |
| **Cut (dashboard-duplicative)** | slash commands and an App-Home *case list* (see §4.4, §4.5). Managing/browsing cases, KB, and full reports live on the **Dashboard**; Slack owns the *in-flow* investigation and deep-links out for the rest (§1 non-goals). |

---

## 1. Goals and non-goals

### Flagship scenario — "investigate this → resolved + runbook"

One capability done excellently beats three done ordinarily. The flagship is the
universal **"investigate this"** flow:

1. From **any** message — an alert, a pasted error/log, a problem description — a
   user fires the **"Ask FaultMaven" message shortcut** (§4.3): a
   case opens, seeded with that message (+ optional context/file via the modal).
2. FaultMaven drives a **structured investigation** in the thread — triage →
   hypotheses → *specific* data requests → root cause → verified fix —
   collaborating as the user supplies data.
3. On resolution it posts a **resolution summary + auto-generated runbook** (the
   knowledge flywheel) and the case closes (§6).

It exercises every FaultMaven strength (milestones, hypotheses, evidence,
RAG-against-past-runbooks, reports) in one loop, and it is the cleanest demo. The
war-room variant is the *same flow* reached by `@mention` with a catch-up read on
entry (§5.2). Ad-hoc Q&A, thread summaries, and ambient chatter are deliberately
**not** headlines — they are commodity and dilute the one thing FaultMaven is
uniquely great at.

**Goals**

- Parity with the Copilot's user-facing capabilities, re-expressed in Slack's
  primitives (§7).
- A first-class AI-App experience: suggested prompts, live status, streamed
  reasoning, hypotheses, and actionable next steps.
- Multi-workspace cloud deployment with clean tenant isolation
  (the customer's **enterprise** is the tenant/isolation boundary; each Slack
  workspace maps to a **Team** within it).
- Honor FaultMaven's two soundness guarantees in every rendered turn (§9.3):
  **never present an incorrect conclusion; never collapse under pressure** —
  when data is inadequate, keep engaging and *name the missing data*.

**Non-goals (v1)**

- **Ambient conversational participation.** FaultMaven does *not* read background
  channel traffic, does *not* decide on its own when to speak, and does *not*
  follow a flowing multi-party discussion. It acts only when explicitly pinged
  (§5). This is deliberate — autonomous floor-management is an unsolved,
  high-cost problem with little payoff, and ambient input would poison a sound
  investigation. Every comparable agent makes the same choice.
- Replacing the Dashboard — deep heavy artifacts (full reports, KB editing) link
  out to the Dashboard rather than reimplementing them in Slack.
- MCP server and Real-Time Search integrations (§14 — reconsidered later).

---

## 2. Why re-create the skeleton

The existing skeleton is a competent raw-FastAPI webhook service, but it was
built against a model that the product design has since moved past:

| Current skeleton | This design |
|---|---|
| Raw FastAPI webhooks, manual signature verify | **Bolt for Python** (signature, retries, OAuth, Assistant routing handled by the framework) |
| Posts plain Block Kit messages | **Assistant container**: suggested prompts, `set_status`, `chat_stream` reasoning timeline, feedback buttons |
| Calls non-existent `/investigations/turn` | Correct **case → turns** lifecycle (§8) |
| Single bot token, no install flow | **Multi-workspace OAuth** install store + per-user account linking (§10) |
| Mention + shortcut only | Mention (+ auto-continue) + shortcut + **Assistant panel** + interactive buttons |

What we **keep** from the skeleton: the privacy posture (mention-only, no
firehose), the "thread = session" insight, `event_id` de-duplication, the
3-second-ack discipline, and graceful degradation. These are good instincts and
carry forward — Bolt just gives us better machinery to express them.

We keep the repo and its history; we replace the runtime under `main.py` /
`services/` with a Bolt application (§12), and reuse `utils/` ideas where Bolt
doesn't already cover them.

---

## 3. Architecture

> **Rendered diagram:** [`docs/architecture.png`](architecture.png) (regenerate
> via `python3 docs/architecture_diagram.py`). The ASCII sketch below is the same
> system in text.

```text
                         Slack Workspace (per-tenant install)
   ┌──────────────────────────────────────────────────────────────────────┐
   │  Assistant side panel │ Channel threads (mention + auto-continue) │ Ask shortcut │
   └───────────────┬────────────────────────┬────────────────────────────┬───┘
                   │ events / interactivity (HTTPS+OAuth, shipped; Socket Mode = local dev)
                   ▼
   ┌────────────────────────────────────────────────────────────────────────┐
   │                 FaultMaven Slack Agent  (Bolt for Python)                │
   │                                                                          │
   │  listeners/      assistant · events (mention + auto-continue) · shortcuts · actions │
   │  rendering/      TurnResponse → Block Kit + chat_stream (task/plan)       │
   │  faultmaven/     REST client · account-linking OAuth · token refresh      │
   │  store/          InstallationStore · OAuthStateStore · thread→case map     │
   │                  · per-thread drop-if-busy gate · user→FM-token  (Postgres)│
   │  lifecycle/      offer-to-close · auto-close-on-inactivity (background)    │
   └───────────────┬───────────────────────────────────────┬──────────────────┘
                   │ Slack Web API (chat.*, assistant.*,     │ HTTPS + Bearer (per-user
                   │ files.*; conversations.replies ONLY     │ FaultMaven OAuth token)
                   │ for the @mention catch-up read, §5.2)   ▼
                   ▼                          FaultMaven Core API (faultmaven)
            api.slack.com                     /cases · /cases/{id}/turns
                                              /cases/{id}/reports · /knowledge
                                              /auth (OAuth, multi-tenant orgs)
                                                          │
                                          Investigation engine · RAG (ChromaDB/BGE-M3)
                                          · LLM router (9 providers) · Cases/Knowledge DB
```

Deployment shape (Cloud OAuth): the agent runs as an **HTTP service** exposing
`POST /slack/events` (events *and* interactivity — Bolt routes both here),
`GET /slack/install`, `GET /slack/oauth_redirect`, plus a dependency-free
`GET /health` probe (see `web.py`). We host Bolt's request handler on a
**FastAPI** app so we keep async I/O and the existing FastAPI operational surface
while getting Bolt's listener ergonomics. Bolt owns
signature verification, the 3-second ack, and retry de-duplication; slow
FaultMaven calls run **inside the listener** (the Assistant `user_message`
handler streams as it works) or via Bolt **lazy listeners** for non-assistant
events — not hand-rolled Starlette background tasks.

---

## 4. Slack surface design — three entry points, one engine

Three ways to *summon* FaultMaven — the **Assistant panel**, an `@mention`, and
the **Ask** shortcut — all funnel into the same `run_turn(case, input)` core;
they differ only in how the user summons it and where replies land. (Once a
thread is owned, plain replies auto-continue it, and result **buttons** advance
it — but those act on an existing case, they don't open one.) *How* a turn is
scoped, triggered, and serialized is the **interaction model** (§5).

### 4.1 Assistant container (the AI side panel) — primary 1:1 surface

The flagship experience, and the heart of the "Slack AI capabilities" story.
It is 1:1 and serialized by construction, so it maps **exactly** onto the
backend's single-author turn model — Slack's own recommended home for an AI
conversation.

- **`assistant_thread_started`** → greet + **FaultMaven-aware suggested prompts**:
  - "Investigate an error or stack trace" → opens a data-paste flow
  - "Summarize an incident thread" → catch-me-up
  - "What changed recently?" → recent-deploy correlation prompt
  - "Search our runbooks" → knowledge Q&A
- **`user_message`** → one turn against the case bound to this assistant thread:
  1. `set_status("Investigating…", loading_messages=[milestone hints])`
  2. Call FaultMaven (`/cases/{id}/turns`).
  3. Stream the result via `chat_stream` as a **reasoning timeline** (§9).
  4. Close with **suggested-action buttons** and a **feedback** block.
- Each assistant thread `thread_ts` maps 1:1 to a FaultMaven case.

### 4.2 Channel `@FaultMaven` mention — the war-room surface

For collaborative incident channels. Same engine, replies land **in-thread** so
the parent channel stays quiet. A mention **creates** the investigation and does
*not* replay the surrounding thread (see §5.2 for why, and the one explicit
exception); after that, plain replies **auto-continue** it (§5.2). We subscribe
to `app_mention` plus `message.channels`/`message.groups`, but act only on
threads the agent already owns — never ambient chatter.

### 4.3 Message shortcut — the universal case-opener

"Ask FaultMaven" is a registered **message shortcut** (named just `Ask` in the
manifest — Slack appends the app name in the menu, so it reads *Ask FaultMaven*;
in the ⋮
*More actions* menu of any message — *not* a slash command). It is the
**universal entry**: it works on *any* message (an alert's Block Kit payload, a
pasted stack trace, a teammate's description), and Slack hands our agent the
**full selected message** (`message.blocks` included) in the `message_action`
payload — no copy-paste, no thread read.

On invocation the agent may open a lightweight **modal** (via the payload's
`trigger_id`, within ~3 s) carrying an optional **context box** and a Block Kit
**`file_input`** — so "open the case + add what only the human knows + attach the
first evidence" is one step. It then `POST /cases` + `POST /cases/{id}/turns`
(seed = the message + modal inputs) and posts FaultMaven's first reply **threaded
under the selected message** (`thread_ts = message.ts`), starting the
investigation in place. (The shortcut itself opens nothing; *our handler* creates
the thread.)

> **Make-or-break caveat:** alert messages are rich Block Kit / attachments —
> extract readable text from `message.blocks`/`attachments`, **not** just
> `message.text` (usually a stub). See §5.4.
>
> The shortcut is the precise *opener* but is buried in the ⋮ menu; `@mention`,
> the side panel, and onboarding carry *discoverability* (§5.2).

### 4.4 Slash command — cut

> **Rejected.** A `/faultmaven` command was designed and dropped. A free-text
> `/faultmaven <problem>` only duplicates the `@mention`, which already opens an
> investigation (with or without a problem statement) and reads better; and the
> management flavors (`cases`, `status`) are dashboard-duplicative — case
> browsing belongs on the **Dashboard**, deep-linked, not rebuilt in Slack (§1).
> Account-linking is a button, not a command (§10.2).

### 4.5 App Home — a landing card, not a case list

If we ship an App Home at all, it is a **lightweight landing/help card** —
what FaultMaven does, how to summon it, and a **deep link to the Dashboard** for
the case portfolio, KB, and full reports. We deliberately do **not** reimplement
the Dashboard's case list in Slack (§1 non-goals): Slack owns the *in-flow*
investigation; browsing and managing cases is better online. *(Not yet built.)*

---

## 5. Interaction model — a deliberately-invoked tool

This section defines *when* FaultMaven responds, *what* it treats as a turn, and
*how* concurrent input is handled. It is the load-bearing adaptation from the
backend's world (a serialized, single-author 1:1 conversation) to Slack's
(an asynchronous, multi-author, unlocked message stream).

### 5.1 Stance: explicitly summoned, then owned-thread only — never ambient

FaultMaven is a **tool you invoke**, not a participant that decides when to speak.
It only ever engages after an explicit summon — an `@mention`, the **Ask**
shortcut, or a message in the Assistant side panel. Once summoned into a thread,
it **auto-continues** that thread's investigation (plain replies, no re-summon,
§5.2) — but it acts *only* on threads it already owns, and is silent everywhere
else. It never joins arbitrary channel chatter.

This is not a compromise — it is the convergent design of the whole ecosystem:

- **Slack's own AI-apps guidance** puts the AI conversation in the 1:1 assistant
  container "to separate it from channel noise," treats channel `@mention` as a
  *light, optional* touch, and even suggests redirecting users to the container
  to actually converse.
- **The reference AI Slackbots** respond to `app_mention` / assistant-thread /
  DM events only — *never every message*.
- **Incident-response leaders** (Rootly, incident.io) are ChatOps tools — slash
  commands, buttons, reactions, and a *scoped, explicitly-invoked* "Ask AI" — not
  ambient participants.

The cost of ambient participation (autonomously deciding when to take the floor
in a multi-party chat) is high and the payoff low: humans tolerate imperfect
turn-taking, so a deliberately-invoked agent that's occasionally out of order is
*fine*, while feeding the agent the raw cross-talk would actively harm it (§5.2).

### 5.2 Entry & context — seeded by the summon, then auto-continue

FaultMaven gets its context from **how it was summoned** — not by reading the
channel. The opening turn is seeded by the entry gesture:

| Entry | Seed (the opening turn) | Discoverability |
|---|---|---|
| **Message shortcut** (§4.3) — the universal opener | *that specific message* (Slack delivers it) + optional modal context/file | buried in ⋮; the precise *opener* |
| **`@mention` mid-thread** (a thread that already has replies) | the case is created *here*, but the opening turn is seeded by a **one-time catch-up read** of the earlier thread messages (up to ~50, via `conversations.replies`) → FaultMaven synthesizes *"here's what I understand … correct?"* then leads. It is **not blind to what preceded the summons.** | natural (`@`) |
| **`@mention`/message in a fresh thread or the side panel** | the mention text (or nothing — a bare `@FaultMaven` still opens the case) | natural |

After the opening, the thread becomes an **owned investigation**, and FaultMaven
**auto-continues** it: plain replies in *that thread* advance the case with no
re-`@mention` needed (users flagged re-pinging every turn as friction). Each
turn's input is still just the message that triggered it; FaultMaven's memory of
the conversation is its **own case history** (held server-side), not a re-read of
the thread.

This subscribes to `message.channels`/`message.groups`, but it is **not
ambient**: the agent acts *only* on threads it already owns (a `store` lookup
gates every message), so it never responds to channel chatter, top-level
messages, or threads it wasn't summoned into. Creation still requires an explicit
mention or the shortcut — a bare reply-in-thread does nothing. So the "no
firehose" posture is preserved; the mechanism (subscribe-and-gate) changed, not
the behaviour.

> **Rejected alternative.** *Strict mention-only, re-ping every turn* (v1, no
> `message.channels`): correct on privacy but poor UX in an active thread — the
> subscribe-and-gate model gives the same privacy with in-thread continuity.

Why the catch-up read is the *only* full thread read:

- **Soundness.** Feeding raw multi-party cross-talk — contradictions, tangents,
  half-formed guesses — into a *stateful* investigation pollutes it and threatens
  the "no incorrect conclusion" guarantee. The catch-up read is bounded and
  *synthesizes + confirms* rather than ingesting as truth, which is itself the
  soundness behavior.
- **Privacy.** The shortcut reads nothing beyond the message it was fired on;
  only the mid-thread `@mention` reads that one thread's prior messages, on
  explicit invitation, for the one-time catch-up.
- **Simplicity & concurrency.** Smaller blast radius, each turn self-contained.

> Curation is the trade-off — and a feature: point at a message (shortcut), or
> include the context in the ping; the human controls what FaultMaven sees.
> Copy-paste works everywhere but is manual — a fallback, not a designed path.

### 5.3 Concurrency — one turn per thread, drop-if-busy

The backend is **linear and client-agnostic**: a turn advances the case by one,
its next context includes the latest reply, and it cannot tell a Slack N:1
war-room from the Copilot's 1:1 chat (and must not try — accommodating hundreds
of concurrent repliers server-side is unbounded complexity). A Slack thread,
however, is **concurrent and multi-author**. The agent bridges the two by
enforcing strict turn-taking, entirely agent-side:

- **One turn per thread at a time.** A per-`(team, channel, thread_ts)` gate
  admits the first message and runs it on a background worker (so the Bolt
  listener returns immediately and the Socket Mode worker pool isn't pinned by a
  20 s+ turn).
- **Drop-if-busy, not queue.** Any message that arrives *before* FaultMaven's
  reply is posted is **skipped**, marked ⏭️ (`reactions:write`) so its sender
  knows to resend after the reply. We deliberately do **not** queue or merge
  those messages: queuing would answer a message its sender wrote against a state
  that has since moved on, and merging blends different people's (possibly
  contradictory) input into one turn the linear backend would mis-read.
- **Address the replier.** FaultMaven `@mention`s the user whose message it
  answered, so a multi-person thread reads "→ @alice … → @bob …" instead of a
  confusing run — and a one-time note on the first reply sets the etiquette
  ("I take these one at a time — wait for my reply before sending the next").

> **Rejected alternatives.** *Serialize-and-queue* (v1) and *coalesce the burst
> into one turn* (v2) were both built and discarded: the accepted residual — that
> a reply written while FaultMaven is *composing* is judged against the newer
> state — is inherent to a linear backend and no amount of queuing/merging or
> debouncing removes it, so the simplest honest rule (answer the first, skip the
> rest with a visible ⏭️, keep the backend linear) won.

**Multi-author** is handled as metadata, not a turn-model change: a turn is
attributed to the pinging Slack user (used for the `@mention`); the *case* is a
collaborative artifact shared to the workspace's Team (§6.1). Content drives the
diagnosis, not authorship.

### 5.4 Data input — consume Slack's native inputs, don't build an uploader

The Copilot had to ship a file picker, a page-capture engine, and a text-pad
because a web page provides none. Slack provides file upload, paste, and image
sharing **natively**, so our job shrinks to *consuming* them and forwarding to the
turn (§8.1):

| Data | Slack mechanism | → backend |
|---|---|---|
| **File(s)** | native composer (drag/drop, paperclip) **or** the opening modal's `file_input`; **multiple per turn** | download via `url_private` (`files:read`) → multipart `files` |
| **Pasted text / logs** | a Slack **text snippet** on the ping (composer *+* → *Create a text snippet*) | `pasted_content`, `input_type=paste` (`slack_files._is_snippet`: a text-mimetype `mode: "snippet"` file is a paste, not an upload) |
| **The ping's own text** (code blocks included) | typed into the composer | `query` — a **claim**, never evidence. A log pasted here is not data; the agent says so up front (App Home, the case-opening reply's context line, the Assistant greeting) |
| **Screenshots** (dashboards, errors) | image upload | multipart `files` → backend **multimodal** (`MULTIMODAL_PROVIDER`) |
| **Existing Slack content** (an alert, a teammate's log) | the **message shortcut** on it (§4.3) | `pasted_content` — the *page-capture analog*: capture what's already in the conversation |

There is **no DOM page-capture** in Slack (no browser); its intent is covered by
shortcutting the monitoring message or a screenshot. Data rides on a **ping**:
a file or snippet *with* an `@mention`, or in the side panel where every message
is a turn, or via the opening modal. So a single turn can carry several files at once
— richer than the Copilot's one-at-a-time. We extract readable text from a
message's `blocks`/`attachments`, not just `.text` (§4.3 caveat).

---

## 6. Case scoping & lifecycle

FaultMaven's data model is **case-centric and bounded**: a case has a lifecycle
(INQUIRY → INVESTIGATING → RESOLVED/CLOSED) and was designed for an individual
who *deliberately* resolves and closes it. A Slack thread is multi-author and
never "closes" on its own. A naïve thread→case mapping therefore produces
**eternal, ownerless, topic-mixed cases** — unbounded context, lost focus, no
runbook flywheel, growing cost. This section is how we keep every case a bounded
problem-solving unit.

### 6.1 Ownership — collaborative, not individual

Stop mapping Slack onto "an individual's private cases." In a war room a case is
a **team artifact**:

- The tenancy/isolation boundary is the customer's **FaultMaven enterprise**
  (ADR-017 D2: isolation is default-deny and database-enforced at the
  enterprise, §10); the Slack workspace maps to a **Team** (the sharing unit)
  within that enterprise. That is the real tenancy line.
- A case is **scoped to its thread/channel** and **shared to the workspace's
  Team** — not owned by one person.
- Case *browsing* is the Dashboard's job (deep-linked from Slack), scoped
  per-channel/workspace there — not a global "my cases" pile reimplemented in
  Slack (§4.5).

So "all Slack users collapse to one user" stops being a bug once the meaningful
sharing scope is the workspace's *Team* (within the **enterprise**).

> **The API server's client is this agent, not the humans in Slack.** A
> **service** account (`account_kind='service'`, `service_channel='slack'`) is
> associated with a Slack **client**; an `individual` account is
> whoever uses **Copilot** as their frontend. From the server's perspective the
> two are the same shape — a client sends a request, the server responds. The
> difference is entirely client-side: this agent talks to many humans through
> Slack's servers, and the API server sees none of them. Since contract 15.6.0
> it sees one thing more and nothing else: an opaque per-person ordering key on
> each turn (`X-FaultMaven-Requester`, §8.1 item 4), with which it takes the
> account's people in turn for worker slots. The key is an HMAC no one can read
> a Slack id out of, is not stable across a key change, and grants nothing: it
> is no principal, no author and no identity.
>
> **Being a Slack user does not make you a FaultMaven principal.** A FaultMaven
> account is a Copilot/dashboard identity; nothing about appearing in a Slack
> workspace creates one. So for an **unlinked** user — every user today, and the
> war-room fallback by design (§10.2) — the server's principal is this agent's
> service account, and `case_messages.author_id` records exactly that: a complete
> and accurate statement of which principal made the request, not a degraded
> stand-in for a per-human identity that was never in the model.
>
> **Account linking (§10.2) does not change this; it sidesteps it.** A linked
> user authenticates with *their own* FaultMaven bearer token, so the server sees
> an ordinary `individual` principal and attributes the turn to them with no
> Slack-specific mechanism at all. Linking is a human bringing an account they
> already have — not a mapping from a Slack identity to a FaultMaven one.
>
> Who said what *inside* the Slack conversation is Slack's record, in the place
> that conversation happened; the FaultMaven case is a derived artifact of it.
>
> ADR-012 D2 states the same thing from the backend side ("no per-user Slack
> attribution"), and `author_external_ref` was dropped for this structural
> reason — not as a deferral. The requester key does not reopen it: core uses
> it to order admission and never records it on a message, a case or any row. ADR-013 widening *visibility* does not change it:
> more readers of a transcript does not create an identity that never existed.

### 6.2 The thread is the scope; the agent supplies the lifecycle drivers

**One thread = one case = one problem.** A thread is already a good topical
boundary; the gap is only that the case doesn't *terminate* with it. The backend
already has the machinery — terminal states, `closure_reason`, closure summaries,
report-on-resolution, org tenancy. What's missing are the **drivers** a Copilot
user supplied by hand. The agent supplies them:

- **Offer-to-close when resolved.** When the backend signals resolution, surface
  a proactive **DECIDE** action ("Looks resolved — close this case?"). Drives
  terminal states *and* the runbook flywheel. (Reuses the button machinery.)
- **Auto-close on inactivity.** A background job closes a case whose thread has
  gone quiet (`closure_reason="inactive"`). **Defaults (configurable):** an
  offer-to-close nudge at **~48 h** of quiet; a hard auto-close at **~7 days**.
  (Conservative, so a slow-moving incident isn't closed out from under the team.)
- **Fresh thread for a new problem.** A terminal case is **never reopened** —
  the backend has no reopen path and terminal is permanent by design (`update_case`
  rejects terminal writes; `submit_turn` refuses `status_transition` on terminal).
  A concluded thread stays useful for questions *about* what was found; anything
  new belongs in a new thread. *(Not yet built: opening a fresh case automatically
  from a concluded thread — see §6.4 for what the agent does today.)*

> **Rejected alternative.** *Reopen the same case if revived within a ~48 h grace
> window.* It contradicts the backend's terminal-is-permanent rule, and adds a
> grace-window state machine to express something the server will not do.

### 6.3 Why this is achievable, not a rewrite

The backend's bounded, lifecycle-managed case model is *correct* — we are not
forcing it to be something it isn't. The Slack agent simply owns the **lifecycle
policy** (case-per-thread, the auto-close job, offer-to-close actions) that the
individual Copilot user provided manually. The payoff: bounded focus, a flywheel
that actually turns (cases reach RESOLVED → runbooks), and bounded storage/cost.

### 6.4 When the case is gone or concluded — what the agent says

Two axes govern a case, and the agent must not conflate them (**ADR-005**):
*workflow state* (`inquiry`/`investigating` → `resolved`/`closed`) and *data tier*
(`online` → `archived` → `purged`). A `closed` case is finished on the first axis
and still fully **online** on the second.

The agent is **reactive**: it never proactively announces that a case ended.
The Slack transcript is still there regardless, so nothing is lost by waiting for
the next message and answering it clearly.

| Condition | What the agent sees | Reply |
|---|---|---|
| **Terminal, still online** (`resolved`/`closed`) | `409` with `x-error-code: CASE_TERMINAL` | Says the investigation is closed, that it can still answer questions about what was found, and that anything new needs a fresh thread. No HTTP status, no "error". |
| **Missing** | `404` with `x-error-code: CASE_NOT_FOUND` on the turn POST (contract 15.0.0; an unlabelled 404 is something else's, a proxy's or one inside the case, and is reported as a plain failure) | Says it *couldn't find* the case — a 404 is the whole of what we know, and deletion, a DB reset and a restore that predates the case are indistinguishable from here. **Tombstones** the thread (§6.4a) and refuses the turn rather than answering it on a new case: the message was written into a conversation whose history is what has gone missing. Points at the deliberate restart that suits the surface — an `@mention` in a channel, a new chat in a 1:1. |
| **Being deleted** | `409` with `x-error-code: CASE_DELETE_IN_PROGRESS` (contract 14.14.0) | Says the case is being deleted, that the message was not added, and to write here again in a moment. No restart hint, and it outranks the drain notice: a restart does not undo a delete that succeeds. The buttons stay armed: a re-click is refused again while the delete runs, meets the `404` path once the case is gone, and is applied if the delete failed (on a case the agent still drives). **Not** tombstoned: the delete can still fail and keep the case (`500 DELETE_CASE_ERROR`), and once it succeeds the next message meets the `404` above. `DELETE /cases/{id}` is creator-only, so this reaches a thread when the agent runs on an account a human also uses (the default credential with `FAULTMAVEN_DEV_LOGIN_USERNAME`, or a human's `FAULTMAVEN_API_TOKEN`: Slack cases are then created by that account, and that human can delete them), or for a case moved to a human owner (`fm-reassign-cases`) that the agent still reads through a team share (Cloud's workspace Team): there every turn outside a delete is answered `403`, so after a failed delete a message or a re-click gets the `403` reply. Without a share, every turn is a `404`, and this refusal never reaches the thread. |
| **Version conflict** (*not* a lifecycle event) | `409` with `x-error-code: CASE_VERSION_CONFLICT` | Asks for a re-send — the turn never committed. The **only** 4xx where retrying is the right advice. |
| **Rate limited** (*not* a lifecycle event) | `429` + `Retry-After` | Says FaultMaven is rate-limiting and quotes the wait ("send it again in 45 seconds" / "about an hour"). Not framed as an error — nothing is broken — and never "re-sending won't help", because a 429 *does* succeed later. |
| **Being archived** | `503` with `x-error-code: CASE_ARCHIVE_IN_PROGRESS` (contract 19.12.0) | Says the case is being archived, that nothing was saved, and to write here again in a minute. The agent does not send the turn again by itself. The buttons come back. |
| **Archived** | `409` with `x-error-code: CASE_ARCHIVED` (contract 19.9.0) | Says the investigation is archived and read-only and that the message was not added, links its record (`{FAULTMAVEN_DASHBOARD_URL}/cases/{case_id}`, or names the case id when that is unset), and points to a new thread, or a new chat in a 1:1. Every message in the thread gets it, and the buttons stay down. **Not** tombstoned, and no new case is opened in the thread: an operator can undo the archiving, and the thread then goes on with the same case. |

The `429` reply quotes a wait rather than saying "try again", because the wait is
the only actionable part and it spans two orders of magnitude: the backend's
per-minute limits refuse for ~60s, the hourly ones for up to an hour (both per
account since contract 19.8.0). The interval comes from the
`Retry-After` **header** — the protocol value the limiter computed for this
caller, and the only one present when the body is not JSON — with the body's
`retry_after` as fallback. An unparseable or absent value degrades to "in a
little while": a guessed number earns the user a second refusal.

These `409`s are unrelated conflicts sharing one status and needing opposite
advice, so the client separates them at the boundary by `x-error-code`, matched
positively: `CASE_TERMINAL` is `CaseTerminalError`, `CASE_DELETE_IN_PROGRESS` is
`CaseDeleteInProgressError`, `CASE_ARCHIVED` is `CaseArchivedError`,
`CASE_VERSION_CONFLICT` is `CaseVersionConflictError`, and the idempotency and in-progress labels have
their own classes. Since contract 12.3.0 the backend labels every terminal-case
`409`, and its CI fails on any unlabelled, unclassified one. So an unlabelled or
unrecognised `409` is **not** read as a closed case: it falls through to the
generic 4xx reply, the honest answer for a conflict we don't model. Reading
*absence* of a label as "your investigation is closed" was the earlier rule; it
was only as sound as a premise this repo did not own, and it is gone. Matching on
the wording of `detail` instead would break the moment the backend rephrases a
message we don't own.

**Ordering against shutdown.** A terminal case is *permanent*, so its reply
outranks the "I'm restarting — resend in a minute" drain notice: that promise
can never be kept, since the resend fails identically forever. This is the same
rule that hoists the dead-credential and workspace-unlinked messages — and, since
the thread is tombstoned rather than forgotten, the missing case now sits up
there too: the resend the drain notice invites would only reach the same
"couldn't find it" reply a minute later. An archived case is there too: a
restart does not bring it back. The version conflict, being transient,
stays below the drain notice, where "resend in a minute" is exactly right.

**Asking for the mention.** In a channel, a plain reply is ignored while its
thread has no case (opening it failed, or was never tried). A reply there that
invites a resend (the `429`, the drain notice, a case that could not be opened)
therefore ends with "@mention me when you do." `run_turn_and_post` adds it where
it posts the failure of a turn, and the `app_mention` handler adds it to its reply
to a file that could not be read, which is sent before any turn. It is never added
in a thread with a case, in a 1:1 or in the side panel: a plain message is
answered there.

### 6.4a Tombstones — why an unlinked thread is not a forgotten one

Unlinking has to stop a thread routing to a case that isn't there. It must not
also erase the fact that the thread *was* ours, because that fact is the only
thing separating it from the ambient channel chatter the agent is required to
ignore. A hard `DELETE` erased it, and every surface then got the next message
wrong in its own way: a channel reply was dropped in silence, a 1:1 quietly
opened a fresh case and answered as though nothing had been said before it, and
a button click reported that the agent had "lost track".

**When the map itself is lost.** A tombstone is written when a turn 404s, so an
*absent* row cannot mean that — it means either a thread the agent never touched
or one it did whose record is gone, which is what an unpersisted
`CASE_STORE_PATH` volume (§10.1) produces on every restart. Slack still holds
the answer: in a channel the agent only ever posts after being summoned, so its
own message in the thread is proof the thread was an investigation.
Specifically, the agent **announced the case id** on the investigation's opening
reply (`rendering.build_turn_blocks`), and that message is still in the thread.
So `recover_lost_case` does not declare the conversation lost — it looks the case
up, re-links the thread (`put` + `mark_seeded`, since the case already holds that
history) and answers the reply as the ordinary follow-up it is. If that case is
gone too, the turn 404s and the tombstone path above takes over with the message
it was always going to give; recovery only removes the guessing.

The proof has to be the case **pointer**, not the agent's presence. The
placeholder goes up before `create_case`, and the unreadable-file decline and the
skipped-attachment note are posted instead of a case existing — so "the agent
spoke here" would adopt threads that never had an investigation and then tell
them a case they never had could not be found. And it matches *this* app's
messages, not any `bot_id`: an incident thread is usually full of other bots, and
one of them is generally what started it.

Three things keep the read off the firehose: it runs only for a reply that said
something, only on a thread with no row, and only once per thread per process —
a thread already found to be someone else's is remembered, and the key is
recorded only once the probe has *answered*, so a read that fails tries again
rather than spending that thread's one chance on an error. The whole branch runs
gated and offloaded like a turn, both because it can become one and because the
gate serialises it against an `@mention` opening a case in the same thread.

The store also logs a warning when it starts **empty** — emptiness, not a missing
table, since a volume can come back with the schema and none of the rows — which
is the moment the loss is diagnosable rather than the moment someone reports that
the bot stopped answering.

So `mark_unlinked` keeps the row and flags it (`store.py`). The one-time
channel notice is claimed with a conditional `UPDATE` (`claim_unlink_notice`)
rather than a read-then-write, because replies arrive in bursts and Bolt
dispatches them across a thread pool — the row is the lock — and the claim is
released if the post never lands, so a notice lost to a Slack failure is still
owed. Reads treat a
tombstoned thread as unmapped — `get`, `is_seeded` and the two turn markers all
filter it out, so a re-link starts genuinely from scratch, catch-up replay and
all — while `is_unlinked` preserves the memory:

| Surface | A message arrives on a tombstoned thread |
|---|---|
| Channel thread reply | Posts the notice **once** (`claim_unlink_notice`, a conditional `UPDATE` whose rowcount *is* the claim — replies arrive in bursts across Bolt's thread pool, so a read-then-write would let two of them both post), then leaves the thread alone. A war-room thread keeps talking after FaultMaven drops out of it; repeating this on every reply would turn one piece of bad news into a heckle. A content-free reply doesn't spend the notice. |
| `@mention` / **Ask** shortcut | The way back: opens a fresh case, and `put` clears the tombstone. Its first reply carries a note saying *why* it is a new case — owed via `restart_pending`, which is armed by `mark_unlinked` and retired by `mark_seeded` rather than by the write that opens the replacement, because the note travels on a reply and a restart whose first turn fails would otherwise continue on an empty case unexplained — a re-summons that arrives with an unfamiliar case id and no explanation reads as the agent having quietly forgotten the conversation, which is precisely what happened. |
| Assistant Chat / DM | Says it once, then **forgets** the thread. There is no `@mention` here to come back through, so a tombstone that outlived the telling would answer every later message the same way for good — and `CASE_NOT_FOUND` cannot tell a deleted case from a database reset or a restore that predates it. Having been told, the user's next message is a deliberate fresh start rather than a silent one. |
| Suggested-action button | Answers every time, with the same wording — including when the row is missing entirely rather than tombstoned, since "the case can't be found" is true either way. The buttons stay down: the decision one carries belongs to a case that isn't there, and re-arming it would land a stale choice on whatever case the thread opens next. |

---

## 7. Feature parity matrix — Copilot → Slack

| Copilot capability | Slack realization | Backend |
|---|---|---|
| Chat investigation session | Assistant thread **or** channel thread; `thread_ts` ↔ `case_id` | `POST /cases`, `POST /cases/{id}/turns` |
| Turn-based conversation | ping → one turn (scoped to the pinged message, §5.2); response streamed | `/cases/{id}/turns` |
| Suggested prompts | `assistant_thread_started` suggested prompts | static + FaultMaven hints |
| File upload (logs/configs/metrics) | native composer or modal `file_input`; **multiple per turn**; `url_private` download (§5.4) | `/cases/{id}/turns` multipart `files[]` |
| Page/DOM capture | *no DOM in Slack* → **message shortcut** captures existing content; **screenshots** → multimodal (§5.4) | `pasted_content` / multipart `files` |
| Pasted content | text snippet, modal text box, or shortcut body (message text is the `query`, a claim — §5.4) | `pasted_content` |
| Hypothesis tracker | Block Kit section + lifecycle rendered as `TaskUpdateChunk`s (pending→testing→validated/refuted) | `TurnResponse` hypotheses / `progress_transparency` |
| Suggested actions (DECIDE/RUN/EVIDENCE/FREE_SPEECH) | Interactive Block Kit buttons / prompt chips (§9.2) | `suggested_actions[]` |
| Knowledge/runbook lookup | Rendered inline with source links; deep-link to Dashboard KB | `/knowledge/...`, returned in turns |
| Data requests ("paste logs from X") | Prominent **EVIDENCE** call-to-action block | `suggested_actions[type=EVIDENCE]` |
| Case status lifecycle | Status pill in the thread reply; offer-to-close / auto-close (§6.2) | `case_state`, `closure_reason` |
| Reports (resolution/closure/runbook) | On terminal state: summary + "Generate runbook" / "Download" buttons; markdown posted or uploaded as a snippet | `/cases/{id}/report-recommendations`, `/cases/{id}/reports` |
| Post-closure Q&A | A closed case still answers questions about what was found; evidence and state changes are declined in plain language (§6.4). A new problem belongs in a new thread — terminal is never reopened | `/cases/{id}/turns` |
| Case list sidebar | **Deep-link to the Dashboard** (Slack doesn't reimplement the list, §4.5) | Dashboard |
| Auth / login | OAuth account-linking (§10) | `/auth/...` |

---

## 8. Backend integration contract (corrected)

> Verified against the live backend on 2026-06-22. The routes now live in the
> `faultmaven/modules/case/api/routes/` package (`create_case` in `cases.py`,
> `submit_turn` in `conversation.py`); `IntentType` is in
> `faultmaven/models/api_models.py`. Still confirm
> response-model field names against `api_models.py` before coding the client.

### 8.1 Case + turn lifecycle

1. **First ping in a Slack thread → create a case.**
   ```
   POST /api/v1/cases                          # JSON body (CaseCreateRequest), NOT query params
   { "title": null,                            # null → backend auto-titles (Case-MMDD-N)
     "initial_message": "<first user text>" }  # session_id intentionally omitted — see note
   → CaseSummary { case_id, title, state, ... }
   ```
   Persist `(team_id, channel_id, thread_ts) → case_id` (+ last-activity for the
   lifecycle job, §6.2) in our `thread→case` store; that local map is the source
   of truth for "which case is this thread."
   When this call fails (a timeout, a transport error, any 5xx, or an answer that
   cannot be used), no turn is sent. The reply says that the message was not added and to send it again, and
   quotes nothing of the API; the next summons creates the case.
   > **Do not pass the Slack `thread_ts` as `session_id`.** `create_case`
   > *validates* `session_id` against FaultMaven's session service
   > (`routes.py:647`) and rejects anything that isn't a live FaultMaven session.
   > We omit it and rely on our own thread→case map.

2. **Every turn (incl. the first) → submit a turn.**
   ```
   POST /api/v1/cases/{case_id}/turns          # multipart/form-data
     query=<text>                              # at least one of query / files /
     pasted_content=<text>                     #   pasted_content is REQUIRED (else 400)
     files=<file>...                           # optional, repeated
     input_type=file|page_capture|paste        # optional
     source_url=<url>                           # optional (shortcut/page capture)
     intent_type=conversation|status_transition|hypothesis_action|evidence_need|confirmation|greeting
     intent_data=<json>                         # for DECIDE/confirmation/hypothesis buttons
     query_source=chosen|generated              # who wrote query (15.18.0): a click / any query the agent
                                                #   writes (shortcut seed, summons, files-only text);
                                                #   absent = typed, the only query core searches for output
   → 200 TurnResponse   (or 202 + Location header → poll until ready)
   ```
   > Large `query` / `pasted_content` are size-guarded server-side against
   > `MAX_UPLOAD_SIZE_MB`; truncate or route very large pastes through `files`.
   > `intent_type=evidence_need` is **NOT_IMPLEMENTED** server-side today — do not
   > submit it (see §8.3).

3. **`TurnResponse` (render target):**
   ```
   { agent_response, turn_number,
     case_state: inquiry|investigating|resolved|closed,
     progress_made, milestones_completed[],
     attachments_processed[ {evidence_id, filename, data_type, processing_status} ],
     suggested_actions[ {label, type: DECIDE|RUN|EVIDENCE|FREE_SPEECH, payload?, intent?, ...} ],
     progress_transparency? { active, pending_milestone, milestone_description, repair_type } }
   ```

4. **Turn receipts (contract 12.2.0).** Every turn carries an `Idempotency-Key`
   header: the sha256 hex of the Slack identity of the thing that asked for it
   (`msg:team:channel:ts`, `click:team:channel:action_ts`,
   `shortcut:team:trigger_id`), so a redelivered event is the same turn and two
   messages or clicks never are. The backend replays it only when it sends the
   same bytes; `listeners._turn._turn_key` names the cases that do not. When an attempt's outcome is unknown (the client
   timed out after the attempt timeout, a gateway 502/504, a 500
   `TURN_OUTCOME_UNKNOWN` or uncoded, a connection dropped after sending), `FaultMavenClient.submit_turn` re-sends the same
   request under the same key: `200` (with `X-Idempotency-Replayed: true` when an
   earlier attempt committed) is the answer; `409 TURN_IN_PROGRESS` waits
   `Retry-After`, clamped to a 1–60 s poll interval; `409 CASE_VERSION_CONFLICT`
   is re-sent once (a claimless duplicate that lost to the first); `504
   REQUEST_TIMEOUT` (nothing committed; the input likely does it again) ends the
   turn at once with a "nothing was saved, try narrowing it" notice; `504
   LLM_TIMEOUT` (nothing committed; `Retry-After: 30`) is re-sent after that
   wait, twice at most, if a whole attempt still fits the bound (contract
   12.4.0; both surface as `FaultMavenNothingCommittedError`); a `500`
   labelled `TURN_OUTCOME_UNKNOWN`, or with no code, may have committed
   (contract 15.1.0: a COMMIT the database did not say it rolled back, a failure
   after the commit, or a failure outside the route), so it is re-sent after its
   `Retry-After`, twice at most, and then ends as the unknown outcome, never
   "nothing was saved"; a `500` with any other code committed nothing and, on a
   first attempt, is mapped like any coded refusal (while an earlier attempt may
   have committed it is no answer about that one, and is re-sent under the same
   cap); a `503` (every one
   the route answers commits nothing, `DATABASE_UNAVAILABLE` included), an
   uncoded 5xx or a 429 keeps the loop going (the backend is overloaded,
   restarting or without its database, which says nothing about the turn). Only answers about the turn itself end it with their own meaning —
   `409 IDEMPOTENCY_KEY_REUSE`, `409 IDEMPOTENCY_REPLAY_UNAVAILABLE`, a terminal
   case, a case being deleted, an archived case, a 404 `CASE_NOT_FOUND`, a second version conflict, a 401; any other refusal while
   recovering is reported as the unknown outcome it is. The loop is bounded by
   the recovery bound (3 attempts' worth, `FAULTMAVEN_TURN_RECOVERY_SECONDS` to
   pin; a policy bound) and ends at shutdown. The attempt timeout is the API's
   published `limits.turnResponseBoundSeconds` + 15 s, read from
   `GET /api/v1/meta/capabilities` and re-read every 5 min, falling back to
   150 s / 660 s (logged) when it is not published (docs/HOSTING.md). The
   thread's gate is held throughout, so follow-ups get ⏭️.
   A terminal case is recognised by `x-error-code: CASE_TERMINAL` (contract
   12.3.0); an unlabelled 409 is not one and gets the generic handling.
   Every attempt also carries `X-FaultMaven-Requester` when the turn has a
   Slack user (contract 15.6.0, faultmaven#2852): HMAC-SHA256, domain-separated,
   of `<namespace>:<context.user_id>` under the signing secret (http) or the app
   token (socket), hex, 32 characters; never the raw Slack id
   (`listeners._turn.requester_for`; the core client holds neither the key nor
   the raw id). The namespace is `context.enterprise_id`, else `context.team_id`,
   so an Enterprise Grid org-wide install gives one id per person on every
   surface. Core orders one service account's worker jobs by it, round-robin
   between that account's people, and authorizes nothing by it. Workspaces that
   share the process-wide default credential are one account, so their people
   rotate together. A key change gives everyone a new id. Core holds a
   per-requester stamp in memory while the account is busy; nothing persists
   it, here or there.

5. **Async turns.** A turn may return `202 Accepted` with a `Location` URL; poll
   it (exponential backoff, ~1.5×, cap ~10 s, ~5 min ceiling) until the
   `TurnResponse` is ready. This lives *behind* the Slack ack, so it is
   comfortable — we keep the user informed with `set_status` / streamed status.

### 8.2 Reports / knowledge

- `GET /api/v1/cases/{id}/report-recommendations` → which artifacts are
  available + runbook reuse/generate recommendation.
- `POST /api/v1/cases/{id}/reports` `{ report_types: [...] }` → generate
  `resolution_summary` / `closure_summary` / `runbook`.
- `GET /api/v1/cases/{id}/reports/{report_id}/download` → blob; in Slack we
  either post the markdown inline or `files.upload` it as a snippet, and link to
  the Dashboard for the canonical copy.
- Knowledge document deep-links resolve via the Dashboard URL.

### 8.3 Mapping Slack intents → FaultMaven intents

Button clicks become typed turns:

| Slack interaction | Turn intent |
|---|---|
| DECIDE button (e.g. "Transition to resolved" / "Close case") | `intent_type=status_transition`, `intent_data={to_state}` |
| Confirmation ("Yes, run it") | `intent_type=confirmation` |
| Hypothesis action (validate/refute) | `intent_type=hypothesis_action`, `intent_data={hypothesis_id, action}` |
| EVIDENCE button → user uploads/pastes | a normal `intent_type=conversation` turn with `files`/`pasted_content` — **not** `evidence_need` (NOT_IMPLEMENTED server-side) |
| Plain message / FREE_SPEECH chip | `intent_type=conversation` |

---

## 9. The reasoning timeline — our signature UX

This is where "Slack AI capabilities" and FaultMaven's depth meet, and where we
win the Design and Technological-Implementation criteria.

### 9.1 Milestones & hypotheses → `chat_stream` chunks

FaultMaven's investigation is milestone-based with a hypothesis lifecycle.
That maps directly onto the template's streaming primitives:

- `set_status("Investigating…", loading_messages=[...])` while the turn runs.
- Render `milestones_completed` + `progress_transparency.pending_milestone` as
  **`TaskUpdateChunk`s** on a `task_display_mode="timeline"` stream:
  `Triaging symptoms ✓ · Forming hypotheses ⟳ · Requesting evidence …`.
- Render each hypothesis as a task with status `pending|in_progress|complete`
  (testing → validated/refuted), so the user literally watches the diagnosis
  take shape.
- Stream `agent_response` markdown as **`MarkdownTextChunk`s**.
- Close the stream with the **suggested-action** and **feedback** blocks.

**v1 (pragmatic):** `/cases/{id}/turns` is request/response, so we synthesize the
timeline from `milestones_completed` + `progress_transparency` after the turn
returns, plus live `set_status` during it.
**v2 (true streaming, optional backend ask):** consume the backend's SSE agent
execution (`POST /cases/{id}/sessions/{sid}/execute`, events
`started/thinking/tool_call/response/completed`) and forward `tool_call` events
(`global_kb_qa`, `case_evidence_qa`, …) as live `TaskUpdateChunk`s. See §15.

### 9.2 Suggested actions → interactive Block Kit

| `type` | Slack rendering | On click |
|---|---|---|
| `DECIDE` | Primary button with the pre-composed label | Submit a typed turn (status_transition/confirmation) |
| `RUN` | Fenced code block + "Mark as run / paste output" affordance | Prompt the user for command output as the next data turn |
| `EVIDENCE` | Highlighted "FaultMaven needs…" block with acquisition hints | Open a file/paste flow for that data |
| `FREE_SPEECH` | Suggested-prompt chip | Pre-fill the next message |

> Slack bots cannot copy to a user's clipboard, so `RUN` renders the command as
> a selectable code block rather than a clipboard button — the honest Slack
> equivalent.

### 9.3 Honoring the soundness guarantees

FaultMaven guarantees **no incorrect conclusion** and **no collapse under
pressure**. The rendering layer enforces this:

- While `case_state == investigating` and `suggested_actions` include `EVIDENCE`,
  the agent surfaces the **missing data** prominently and does **not** render a
  resolution — even if a user pushes for one. "Name what's missing" is a feature,
  not a failure.
- Confidence and case state are always shown, so users never mistake an
  in-progress hypothesis for a verdict.
- Terminal summaries (resolution/closure) are only offered when the backend
  reports a terminal `case_state` — the Slack layer never fabricates closure.
- Ping-scoped context (§5.2) is itself a soundness measure: it keeps contradictory
  cross-talk out of the engine's input.

---

## 10. Auth & multi-tenancy (Cloud OAuth, multi-workspace)

Two OAuth flows, each doing a distinct job. Mapping (per **ADR-017 D6**):
**Slack workspace ↔ a FaultMaven Team** (the sharing unit); the customer's
**FaultMaven enterprise** is the tenant/isolation boundary that *groups* Teams.
There is **no Slack-user ↔ FaultMaven-user mapping** — individual Slack users
hold no FaultMaven account (only Copilot users do), and the server's principal
for every Slack turn is this agent's service account (§6.1). The opaque
requester key a turn carries (§8.1 item 4) orders admission between that
account's people; it maps no one to anything. A single-workspace
customer collapses enterprise and Team 1:1; a multi-workspace (Slack Grid)
customer is **one enterprise** containing several Teams (one per workspace).

The customer's **organization** appears nowhere in this mapping. Under ADR-017
D2 it answers "who pays for this account?" and decides nothing about who may
read a case, so the agent neither requires one at install nor reads the
`organization_id` claim its tokens may carry.

> **Naming collision — Slack `team_id` ≠ FaultMaven Team.** Slack's own
> `team_id` (and Bolt's `context.team_id`) identifies the **Slack workspace**, not
> a FaultMaven Team. Throughout this repo, `team_id` always means the Slack
> workspace; the FaultMaven Team it binds to is written out as "Team".
>
> **The same collision, one tier up.** Slack has an "enterprise" too: an
> **Enterprise Grid** id, sent with an install from a Grid. Throughout this repo
> `enterprise_id` is *that* — Slack's Grid id — and the FaultMaven isolation
> tenant is always written `fm_enterprise_id`, in the column, the field, the log
> line and the page label. They are unrelated identifiers: a workspace with no
> Grid still belongs to a FaultMaven enterprise.

### 10.1 Slack app installation (workspace-level)

- Standard Slack OAuth (`/slack/install` → `/slack/oauth_redirect`) using Bolt's
  `OAuthSettings` with a **Postgres-backed `InstallationStore`** and
  `OAuthStateStore` (the template's `FileInstallationStore` is dev-only).
- Yields the per-team bot token (`xoxb`), `team_id`, installer identity.
- The installing **admin links the workspace to a FaultMaven Team** (a one-time
  FaultMaven OAuth/admin step), establishing `team_id → faultmaven_team_id`
  inside the admin's own enterprise.

> **Link, never create.** The **enterprise** is a **precondition**, not something
> this flow provisions: it is the isolation tenant, and an account already has
> exactly one, derived from its verified email domain at sign-up (ADR-017 D3).
> The workspace is admitted to *the installer's* enterprise — there is no way to
> name a different one, which is what keeps this flow from binding a workspace
> into a tenant its installer does not belong to. FaultMaven deliberately has
> **no just-in-time tenant provisioning**, and a Slack install minting an
> enterprise would be that rejected pattern, driven by an admin who has not
> authenticated to FaultMaven at all. The **Team** is different: a Team is not a
> tenant, so find-or-create inside the installer's enterprise is legitimate, and
> mirrors what SSO already does for users.
>
> **Ordering (ADR-017 D6).** Enterprise (precondition, the installer's) → Team
> (find-or-create inside it) → the `slack` **service account**, anchored to that
> same enterprise → its **Team** membership, which is what makes
> `_auto_share_slack_case` resolve to anything at all. **No organization step**:
> an organization is a billing fact that an account need not have, and
> requiring one was the dead end ADR-017 D6 removes.

**What the service account is.** `users.account_kind='service'` with
`users.service_channel='slack'` — ADR-017 D6 retired `slack` as an account
*kind*; it is the channel a service account serves. Its username is **derived**
from the Slack workspace, never caller-supplied: `slack-<team id>`. That
derivation is the one this document leans on below (§10.1a): `users.username`
carries a global unique index, so "one FaultMaven service account per Slack
workspace" is a database guarantee, and taking a workspace that is not yours
means taking a username that is already spoken for. Its email is auto-generated
(`<username>@faultmaven.example`), non-routable, and never used to sign in.

**It cannot sign in, by construction.** No password, no SSO identity, no
interactive login in any deployment mode. The single-use rotating refresh
credential below is its only way to authenticate, which is also what makes
revocation simple: deactivating the account (`is_active=False`) refuses that
credential and writes a revocation watermark, and there is no second door to
close. That is the operator kill switch for a workspace.

**Where the credential lives.** Each bound workspace's FaultMaven refresh
credential is stored beside its installation, in `SLACK_DATABASE_URL`
(`workspace_credentials.py`) — not on a pod volume, because the binding is
per-install state shared across replicas, exactly like the bot token. Every turn
authenticates as its own workspace's credential (`FaultMavenClient` resolves it
from Bolt's `context.team_id`), so the case is owned in the right enterprise and
auto-shares to the right Team.

**Tenancy is carried only by the token.** Every request is scoped by the
`enterprise_id` claim of the bearer it presents; the account is anchored to an
enterprise server-side and `/auth/refresh` re-mints the claim from that row. Two
consequences the agent is built around:

1. Nothing needs to *send* a tenant id — holding the right credential is the
   whole mechanism.
2. A credential provisioned, restored or copied against the **wrong** enterprise
   is perfectly valid and completely wrong. So the binding records the
   enterprise it was provisioned for (`fm_enterprise_id`) and the client refuses
   any access token whose claim disagrees **or is absent**; otherwise the
   mistake stays invisible until a customer finds their incidents in another
   tenant.

The `organization_id` claim, when a token carries one, is read for nothing: it
is billing context (ADR-017 D2), an account need not have one at all, and
treating it as a tenant is exactly the confusion this design no longer has.

**An unbound workspace is refused, not absorbed.** With
`FAULTMAVEN_REQUIRE_WORKSPACE_BINDING=true` (**required against a multi-tenant
backend**) a turn from a workspace with no binding is declined in-thread rather
than answered as the process-wide default account — that account acts for some
particular enterprise, so answering would file one customer's incident inside
another tenant. The default account remains the right answer where there is
exactly one tenant to be wrong about: Socket Mode and self-hosted.

### 10.1a Install-time binding — joining two OAuth flows safely

Binding chains **two** OAuth flows: Slack's install, then FaultMaven's admin
consent. Neither is remarkable; the seam between them is where the risk lives.

**The attack the design exists to stop.** An attacker installs the app into
*their own* workspace — entirely legitimate — and gets a FaultMaven authorize
URL. They forward it to an admin in a **victim** enterprise. The dashboard's
consent screen renders the client name and a *caller-supplied* scope string, so
it names no workspace and nothing on it looks wrong; the victim approves. If the
callback trusted `state` alone, the attacker's workspace would be bound into the
victim's tenant — a service account on a Team inside their enterprise, carrying
the attacker's Slack traffic.

**What stops it.** A pending-bind record is addressed by **two independent
secrets**: `state`, which travels in the URL, and a record id in a `__Host-`
prefixed cookie, which exists only in the installing admin's browser. The
callback requires both to name the same live record. A forwarded URL carries one
and not the other. The `__Host-` prefix is load-bearing rather than decorative:
it forbids a `Domain` attribute, so no sibling host under `faultmaven.ai` can
toss us the cookie half.

Three supporting properties:

- **`slack_team_id` is read from the record, never from the request.** Taking it
  from a query parameter would hand the same attack straight back.
- **Single-use, including on failure.** The record is claimed by an atomic
  `UPDATE` before the exchange, so a refused bind cannot be retried against a
  record that is still redeemable.
- **The PKCE verifier never leaves the server** — not in the cookie, not in
  `state` — which is what makes a leaked code (an access log, a `Referer`)
  unredeemable by whoever it leaked to.

**The confirmation page comes before the FaultMaven leg, not after.** The consent
screen cannot describe this grant, so the agent names the workspace itself. Doing
it first also means the admin's bearer never survives a request boundary: it is
obtained, used once, and revoked inside a single handler.

**The admin's token is borrowed, not held.** Whether the account may connect a
workspace at all is the server's decision, taken from that token's own claims —
an admin the server refuses consents happily and is refused at the bind,
which is the *likeliest* path through this code and so the one the revocation
has to cover. Both tokens are revoked on every path, that one included. What is
persisted is only the workspace service account's own refresh token.

**The bind carries this agent's assertion.** The API binds a workspace id its
caller sends, so it accepts only one this agent vouches for: a compact JWS
(HS256, signed for one minute, accepted with 30 seconds' clock leeway either
side) over the admin's FaultMaven user id (the access token's `sub`) and the
record's workspace and Grid ids, signed with `SLACK_BIND_ASSERTION_KEY`, a
secret the agent and the API share (`binding.sign_bind_assertion`). Without the
key the bind is not offered.

**Slack-side authority is checked at install.** Both sides of the join have to
consent: FaultMaven's side by the admin authenticating and authorizing, Slack's
side by `installer_authority` (`users.info`, needing `users:read`), which offers
the bind only to a Workspace Owner or Admin — reading `enterprise_user` as well,
so a Slack Grid Org Owner qualifies. Without it, anyone Slack permits to install
apps could bind a workspace into *their* enterprise, and the globally unique
service-account username would lock the rightful enterprise out until an
operator intervened. It **fails closed**: any `users.info` failure is reported as
unknown and refuses, so a deployment whose Slack app configuration predates
`users:read` binds nothing until the manifest is pushed. What it does not
establish is that the Slack admin and the FaultMaven admin are the same person —
two colluding-or-mistaken admins, one on each side, can still connect a
workspace.

**Uninstall tears the binding down.** `app_uninstalled`, and a `tokens_revoked`
carrying a *bot* token (a `tokens.oauth`-only payload is one user disconnecting
their account, with the app still installed), remove the workspace's row, revoke
its service-account credential server-side, and drop the cached copy — then run
the SDK's own installation teardown. The workspace's **cases are unaffected**:
they belong to the service account inside the customer's enterprise, not to the
Slack installation, so a reinstall re-binds to the same derived account and the
history is still there. Slack delivers the event to one replica; the others
discard the credential at their next rotation, because the UPDATE-only
`put_refresh_token` finds no row.

**Not covered: Slack Enterprise Grid.** An org-wide install
(`is_enterprise_install`) carries no `team_id` at install time — its workspaces
surface at first event, when no admin is present to authorize a binding. Binding
must therefore also be possible lazily. The credential table needs no change for
it: it is keyed on the workspace alone and records Slack's Grid id beside the
row, matching the server's binding key, so a workspace keeps its binding when it
joins or leaves a Grid. The lazy-binding flow itself is out of scope here.

### 10.2 FaultMaven account linking (per user)

Reuses the Copilot's proven PKCE flow (`client_id=faultmaven-copilot`, scopes
`openid profile email cases:read cases:write knowledge:read evidence:read`):

1. First time a Slack user invokes the agent without a linked token, the agent
   posts an **ephemeral "Connect your FaultMaven account"** button.
2. Button opens the FaultMaven authorize URL → user logs in/consents →
   redirect to our public callback → exchange `code + code_verifier` for
   access/refresh tokens.
3. Store tokens **per `(team_id, slack_user_id)`**; refresh ahead of expiry
   (mirror the Copilot's `TokenManager`, ~5-min early refresh).
4. Turns made by that user attach **their** FaultMaven bearer token, for
   attribution and per-user KB.

**The two rosters are unrelated, and are never synchronised.** The FaultMaven
team a workspace binds to and the Slack workspace itself share a *name* and
nothing else. Who belongs to the team is decided entirely inside FaultMaven, by
invitation and consent; being in the Slack workspace neither creates a FaultMaven
membership nor grants or removes one, and nothing flows in the other direction
either. No sync exists and none is wanted: the systems are isolated, and joining
the rosters would quietly make Slack's membership an authorization input in
FaultMaven.

**Every turn today runs under the workspace service identity.** Per-user linking
is not built, so no user is linked: every turn — side panel, war room, shortcut —
authenticates as the **workspace service identity** (the workspace→Team binding,
resolving to the owning enterprise), attributed to the Slack user in metadata.
That stays the design for *unlinked* users once linking exists, because in a
shared incident thread requiring every participant to link before the agent
responds would stall the room. The *case* always lives in the bound enterprise —
never cross-tenant.

> **⚠️ Unsettled: "attributed to the Slack user in metadata."** The backend does
> not do this, and ADR-012 D2 deliberately says it should not — `case_messages.
> author_external_ref` was dropped for the structural reason in §6.1 above, not
> deferred. The requester key (§8.1 item 4) is not that attribution: core
> orders admission by it and stores it with nothing. Today the agent sends `query=text` with no speaker label at all, so a
> FaultMaven reader of a multi-person thread cannot tell participants apart in
> the transcript body.
>
> Note this is a question about **message content**, not principals: nothing here
> would make a Slack user a FaultMaven identity, and `author_id` stays the service
> account either way. It is worth settling only if transcript readability for
> multi-person threads proves to matter in practice — the same conversation is
> fully attributed in Slack, where it happened. Left as an open product call
> rather than an implied requirement.

> **Gate destructive/global actions on a personal token.** The service identity
> is fine for read + investigate turns, but mutations with blast radius beyond
> the case — modifying the global/team knowledge base, deleting reports,
> reclassifying evidence — **require an authenticated personal user token**.

### 10.3 Tenant isolation

- Every FaultMaven call carries a token scoped to the bound enterprise; the
  tenant is derived from the token's `enterprise_id` claim server-side (never
  passed by us).
- Our stores (installations, tokens, thread→case map) are keyed by `team_id`
  (the Slack workspace); no cross-workspace reads.
- This rides FaultMaven's multi-tenant RLS model (ADR-017 D2: the **enterprise**
  is the RLS tenant boundary; the workspace resolves to a **Team** within it).

---

## 11. Privacy & security posture

- **Summon-to-create, then owned-thread only — never ambient.** We subscribe to
  `app_mention`, `assistant_thread_*`, `message.im` (the 1:1 assistant DM),
  `message.channels`/`message.groups`, shortcuts, and commands. The channel
  message events power **in-thread continuity**, but every one is gated by a
  `store` ownership lookup: the agent acts only on threads it was explicitly
  summoned into (§5.2). No background ingestion of channel chatter.
- **Least-privilege scopes (core):** `app_mentions:read`, `assistant:write`,
  `chat:write`, `commands`, `reactions:write` (mark a skipped message ⏭️, §5.3),
  `files:read` (download attached evidence), and `channels:history`/`groups:history`/
  `im:history` (read a thread for the one-time catch-up on first summons, §5.2,
  and receive the thread-reply events that drive continuity).
- **Request authenticity** handled by Bolt (signing secret + timestamp/replay).
- **Secrets** via env/secret store; never logged. Evidence is forwarded to
  FaultMaven (which already runs Presidio PII redaction + the preprocessing
  pipeline) — the Slack agent does not persist evidence content itself.
- **The catch-up read** (the one place we call `conversations.replies`, a
  Tier-3 method) is cached keyed by
  `(channel, thread_ts, latest_ts)` and fetches only messages since the last
  cached `ts`, to stay under rate limits during a busy outage.
- **`not_in_channel`** → reply with a clear `/invite @FaultMaven` prompt instead
  of failing silently.

---

## 12. Project structure (rebuilt on Bolt)

```text
faultmaven-slack-agent/
├── app.py                      # Bolt App builder (dual transport) + Socket Mode loop; register listeners
├── web.py                      # FastAPI HTTP transport: /slack/{events,install,oauth_redirect} + /health
├── oauth_store.py              # SQLAlchemy InstallationStore + OAuthStateStore (Postgres/SQLite)
├── manifest.json               # scopes, events, assistant_view, shortcut
├── config.py                   # settings (kept, extended): lifecycle windows, etc.
├── listeners/
│   ├── assistant.py            # thread_started (suggested prompts) · user_message (turn)
│   ├── events.py               # app_mention + thread-reply auto-continue
│   ├── shortcuts.py            # "Ask FaultMaven" message shortcut
│   ├── actions.py              # suggested-action buttons (incl. close) · feedback
│   ├── _turn.py                # shared pipeline: drop-if-busy gate → turn → post (§5.3)
│   └── views/                  # (future) modals; App Home landing card (§4.5)
├── rendering/
│   ├── timeline.py             # TurnResponse → chat_stream task/plan chunks
│   └── blocks.py               # hypotheses, suggested actions, status, reports → Block Kit
├── faultmaven/
│   ├── client.py               # async REST: cases, turns (multipart), reports, knowledge
│   ├── oauth.py                # FaultMaven PKCE account-linking + token refresh
│   └── mapping.py              # thread → case lookup/create
├── store/
│   ├── installations.py        # Postgres InstallationStore + OAuthStateStore
│   ├── tokens.py               # per-(team,user) FaultMaven token store
│   └── cases.py                # (team,channel,thread_ts) → case_id + last_activity
│                               # (the drop-if-busy gate is in-process, in listeners/_turn.py, §5.3)
├── lifecycle/
│   └── reaper.py               # background auto-close-on-inactivity job (§6.2)
├── requirements.txt            # slack-bolt, slack-sdk, fastapi, httpx, sqlalchemy, redis
└── docs/design.md              # this file
```

`utils/security.py` from the skeleton is largely **subsumed by Bolt**; we retain
only any replay/observability extras Bolt doesn't already give us.

---

## 13. Positioning

What differentiates FaultMaven-for-Slack from alerting bots and generic chat
assistants:

- **A real investigation, not a Q&A bot.** A full Slack AI-App experience
  (Assistant container, `chat_stream` reasoning timeline, `set_status`, feedback)
  over a multi-provider RAG investigation engine — it forms hypotheses, requests
  the specific evidence that confirms or rules each out, and drives to a verified
  root cause.
- **UX that makes AI watchable.** The reasoning timeline turns opaque AI into a
  diagnosis you can follow; suggested-action buttons make the next step one click;
  summon-then-auto-continue keeps channels quiet while a thread reads as an
  ordered Q&A (drop-if-busy + replier `@mention`).
- **Impact that compounds.** Faster resolution where incidents already live, plus
  the knowledge flywheel — every resolved case can become a reusable runbook (the
  lifecycle drivers in §6.2 are what make it actually turn).
- **Trustworthy by construction.** A human-in-the-loop, deliberately-invoked
  copilot (not an autopilot, not an ambient chatbot) with explicit soundness
  guarantees and a privacy-first posture — it names the missing data rather than
  fabricating an answer.

---

## 14. Optional Slack tech — considered and deferred

- **MCP server.** FaultMaven already exposes agent tools internally
  (`global_kb_qa`, `case_evidence_qa`, …). Wrapping them as MCP is attractive for
  reuse, **but the Slack agent's business value rides the REST `/turns` path**,
  which carries the case state machine, evidence pipeline, and milestone
  semantics that a raw MCP tool call would bypass. **Deferred.**
- **Real-Time Search API.** Searching prior incidents across the workspace is
  appealing for "catch-me-up," but it **widens the privacy surface** beyond the
  ping-only posture and overlaps FaultMaven's own RAG over its curated KB.
  **Deferred** until the privacy trade-off is explicitly reviewed.

Anchoring on **Slack AI capabilities** keeps the design optimal for the business
requirement without widening the privacy surface.

---

## 15. Open questions / backend asks

1. **Streaming turn endpoint.** A token-streaming variant of `/cases/{id}/turns`
   (or a documented way to drive the SSE `…/execute` path through the case state
   machine) would let us stream real tokens + tool calls into `chat_stream`
   instead of synthesizing the timeline post-hoc. Confirms §9.1 v2.
2. **Workspace→Team binding API — answered (ADR-017 D6), and built.** *Asked:
   the cleanest FaultMaven call to bind a Slack `team_id` to a FaultMaven
   **Team** at install time — admin OAuth, service token, or a provisioning
   endpoint?* The answer is one composite call,
   `POST /api/v1/admin/integrations/slack/workspaces`, authorized by the
   installing admin's own bearer: the server creates the Team, the service
   account and the memberships in one operation and returns the account's first
   refresh credential. The enterprise is read from the admin's own claim and
   cannot be named by the caller. The question's "(and its owning Org)" was the
   wrong half of it — **no organization is involved**, at install or after.
   Driven from this repo in §10.1a.
3. **Service identity — answered; it was never an either/or.** *Asked: is there a
   first-class service-account token type, or do we mint a per-workspace
   technical user?* It is one thing. A `users` row per workspace with
   `account_kind='service'` and `service_channel='slack'` — an ordinary principal
   that the backend's isolation already covers, holding no password and no SSO
   identity — authenticating solely by a single-use rotating refresh credential.
   There is no separate token *type* to ask for, because the account itself is
   the identity (§10.1, §10.2).
4. **Collaborative case ownership — answered: single owner, plus auto-share.**
   *Asked: how to represent a team/thread-owned case against a
   single-`user_id`-owned case model?* The case is owned by the workspace's
   service account and auto-shared to every Team that account belongs to, which
   is the workspace's Team. Nothing fights the single-owner model, and
   attribution stays faithful because the owner *is* the principal that made the
   request (§6.1); no participant list is invented.
5. **Exact `TurnResponse` / `CaseCreate` schemas.** Confirm field names against
   `faultmaven/models/api_models.py` before coding the client.

---

## 16. Phased roadmap

1. **P0 — Foundation.** Bolt app on FastAPI adapter; manifest; Postgres
   installation/state stores; `/health`; correct `faultmaven/client.py` (case +
   multipart turns); thread→case map. *Exit: `@FaultMaven` in a thread runs one
   real turn end-to-end.*
2. **P1 — Assistant container.** `assistant_thread_started` prompts;
   `user_message` turn; `set_status`; result blocks + feedback. *Exit: side-panel
   investigation works.*
3. **P2 — Reasoning timeline + actions.** `chat_stream` task/plan rendering from
   milestones/hypotheses; suggested-action buttons → typed intents; EVIDENCE/RUN
   flows. *Exit: signature UX demoable.*
4. **P3 — Flagship entry + evidence + concurrency.** The **"Ask FaultMaven"
   message shortcut** as the universal case-opener; **auto-continue** in owned
   threads; **one-turn-per-thread drop-if-busy** with ⏭️ + replier `@mention`
   (§5.3); evidence consumption — files (`url_private`), paste, screenshots
   (multimodal), shortcut-existing-content (§5.4). *(Built.)*
5. **P4 — Case lifecycle + reports.** Offer-to-close / auto-close-on-inactivity /
   the gone/concluded replies (§6.4, built); terminal-state report generation; deep-link to the
   Dashboard for the case portfolio (no in-Slack case list, §4.5).
6. **P5 — Multi-tenant OAuth hardening + war-room entry.** Per-user account
   linking + refresh; workspace→Team binding *(built, §10.1a)*; war-room
   fallback; `not_in_channel`; the `@mention` catch-up read (the one
   history-scope feature, §5.2).
7. **P6 — Launch polish.** Architecture diagram, README/setup, product
   walkthrough.
```
