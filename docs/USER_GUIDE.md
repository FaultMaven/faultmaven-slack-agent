# FaultMaven for Slack — install & use

FaultMaven is an AI troubleshooting copilot that runs the investigation right
inside your Slack thread. `@mention` it on an incident — or run **Ask
FaultMaven** on any alert — and it triages the symptom, forms hypotheses, asks
for the specific data that confirms or rules each one out, and keeps going
until the root cause is found and the fix is verified. You approve and execute;
it never acts on its own.

This guide covers installing the app and using every surface. For the design and
backend contract, see [design.md](design.md); for self-hosting the server, see
[HOSTING.md](HOSTING.md).

---

## 1. Install

**FaultMaven's hosted app:** ask in the FaultMaven Community Slack — see
[README.md § Getting it](README.md#getting-it) for the invite — and a
Workspace Owner or Admin can connect your workspace. That's two steps: they
install the Slack app itself, reviewing the requested permissions (see
[§6](#6-permissions--why)) and clicking **Allow**; then they sign in on the
FaultMaven dashboard to complete the binding. See [README.md § Getting
it](README.md#getting-it) ("How a workspace is bound") for exactly what that
involves.

**Running your own deployment?** [HOSTING.md](HOSTING.md) documents how
FaultMaven's own hosted Slack app is deployed and operated. Adapt its hosts and
URLs to your own deployment — your install flow is served at
`https://<your host>/slack/install`.

**Invite it to a channel.** Like any Slack app, FaultMaven can only post in
channels it belongs to. In any channel you'll use it in, run:

```
/invite @FaultMaven
```

---

## 2. The four ways to summon it

FaultMaven is **summon-only** — it acts only in threads you explicitly invite it
into, and never reads background channel chatter. There are four entry points;
all run the same investigation engine.

### A. Assistant side panel — a focused 1:1 session
Open **FaultMaven** from the right-hand **Assistant** rail (or send it a direct
message). Describe the problem and it opens a private investigation with live
status and suggested next steps. Best for working a problem on your own.

### B. `@mention` in a channel thread — the war room
In an incident channel, post the symptom and add `@FaultMaven can you
investigate this?`. It opens a case and replies **in that thread**, so the
channel stays quiet. On the first mention it reads the existing thread for
context.

**Then just reply — no re-mention.** Once FaultMaven owns a thread, plain
replies keep the investigation going. Attach a log to a reply, as a file or a
text snippet, and it's ingested as data ([§3](#3-working-an-investigation)).
(Replies in threads it was *not* summoned into are ignored.)

### C. "Ask FaultMaven" — open a case from any message
On **any** message — a Datadog/PagerDuty/Grafana alert, a pasted stack trace, a
teammate's note — hover, open the **⋮ More actions** menu, and choose **Ask
FaultMaven**. The case opens seeded with that message (and any attached log) as
the first data on the case, and the investigation starts threaded under it.
This is the fastest way to go from "an alert fired" to "an investigation is
running". Here the message's own text does count as data (unlike a message
you send FaultMaven, see [§3](#3-working-an-investigation)): you picked that
message as the thing to investigate.

### D. Direct message — a quick private start
Message FaultMaven directly to open a case without a channel. Same engine as the
Assistant panel.

---

## 3. Working an investigation

Once a case is open, FaultMaven drives a real diagnostic loop and you
collaborate in the thread:

- **It asks for specific data.** Rather than guessing, it names the exact
  log, config, or metric that would confirm or eliminate a hypothesis. Send it
  in a reply as a text snippet or an attached file (logs, configs, screenshots
  — up to 8 MiB each) and it's ingested as data — see below.
- **It shows suggested-action buttons.** When there's a decision to make or a
  next step to run, FaultMaven renders buttons — click one to advance the case
  instead of retyping.
- **It shows live status** while it works ("Working…"), then edits its
  reply in place with the result — a brief flash-then-update is the healthy
  signal.
- **It names its runbooks.** A small "Sources" line under a reply gives the titles
  of the runbooks it used, or found for your question (the first three, then how
  many more). No line means the reply cites none. An investigation started in
  Slack leaves out the runbooks that ship with FaultMaven unless whoever runs
  FaultMaven turned them on. Asking what the knowledge base holds still finds them.

### Sharing data: a snippet or a file, not the message text

FaultMaven keeps two things apart: what you **say** about the problem, and the
**data** you hand it. The text of your message is what you say — a code block in
it included — so a log pasted into the message is read as your description, not
analyzed as evidence. Data goes in:

- **A text snippet** — click the **+** in the message box and choose **Create a
  text snippet**, then paste the log, command output or config into it. Slack's
  help also lists **⌘ Shift Enter** (Mac) / **Ctrl Shift Enter** (Windows/Linux)
  to turn text you've already typed into a snippet.
- **An attached file** — drag it in or use the paperclip.

Your message can carry both: a sentence saying what you see, and the snippet or
file holding the output. FaultMaven says this once, on its first reply in each
thread (in the Assistant panel, in its greeting).

If output does end up in your message anyway, FaultMaven offers to take it as
data. Its reply says so in a short note and leads with two buttons:

- **Yes, save it as data** — the output, exactly as you typed it, is saved as
  data and FaultMaven reads it on the same turn.
- **Not exactly, let me re-submit** — opens a box holding that output, so you
  can correct it (trim a line of your own, restore one you left out) and send
  it as data.

When you only *report* a state ("it's stable now"), the reply may carry
**Submit the output**, which opens the same box empty, naming the output that
would show it. Either way, posting a snippet in the thread works too. There is
no "no" button: ignore the offer and your message stays what you said.

When the root cause is found and the fix is verified, FaultMaven posts a
**resolution summary**, and the case can be **captured as a runbook** — so the
next time this happens, the investigation starts from what this one learned.

---

## 4. How it behaves (worth knowing)

- **One Slack thread = one investigation.** Each thread maps to its own case;
  separate threads stay separate. Re-summoning in a thread that already has a
  case continues it — it never opens a duplicate.
- **One turn at a time.** The engine works a case linearly. If several people
  reply at once, FaultMaven answers the first (and `@mention`s that person) and
  marks the others with a ⏭️ reaction — just resend after it replies.
- **A slow turn is waited for, not dropped.** If the backend takes longer than
  usual, the reply changes to "Still working…" and FaultMaven keeps asking for
  that same turn (never running it twice) for up to about 11 minutes. The
  thread stays busy for that whole wait, so other messages still get ⏭️. Only if
  it runs out does it say it stopped waiting — then check the case before
  re-sending, because a re-send is a new turn.
- **An archived investigation is read-only.** FaultMaven doesn't add your
  message to it. It replies with a link to the investigation's record on the
  Dashboard. For anything new, start a new thread and `@mention` it, or start a
  new chat with it in a direct message.
- **It won't fabricate a root cause.** While a case is still open, FaultMaven
  tells you what data it needs rather than posting a confident, made-up
  answer to look decisive. When data is inadequate, it keeps engaging and names
  the gap.
- **It only acts where you invite it.** No ambient listening, no reading channel
  history it wasn't summoned into.
- **You stay in command.** It suggests; you approve and execute.

---

## 5. Tips & limits

- **Seed it with real signal.** The richer the first data — the actual error,
  the alert payload, the config, in a snippet or a file, or the alert itself via
  **Ask FaultMaven** — the faster it converges.
- **Keep uploaded files ≤ 8 MiB.** Larger files are skipped; put the key
  section in a text snippet instead.
- **Deep artifacts live in the Dashboard.** Full reports, the knowledge base,
  and case browsing are on the FaultMaven Dashboard; Slack owns the in-flow
  investigation and links out for the rest.
- **Workspace identity.** Investigations run as the workspace's bound service
  account, or the deployment's default principal if the workspace isn't bound
  — never as your personal FaultMaven account (per-user account linking is on
  the roadmap). See [README.md § Getting it](README.md#getting-it) ("How a
  workspace is bound") for how that's decided.

---

## 6. Permissions & why

FaultMaven requests least-privilege scopes, each tied to a capability:

| Scope | Why |
|---|---|
| `assistant:write` | the Assistant side-panel surface |
| `chat:write` | post replies and the "Working…" placeholder |
| `app_mentions:read` | receive `@FaultMaven` summons |
| `commands` | register the **Ask FaultMaven** message shortcut |
| `files:read` | download attached logs/configs/screenshots for analysis |
| `reactions:write` | mark a skipped message ⏭️ when busy |
| `channels:history` / `groups:history` / `im:history` | read a thread for catch-up on first summons, and receive the reply events that drive auto-continue |

It does **not** request a broad message-read scope over your channels — it never
subscribes to a channel firehose. The FaultMaven backend never sees your Slack
tokens or message payloads; the agent is the only bridge.

---

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| FaultMaven doesn't respond in a channel | Invite it: `/invite @FaultMaven` (it can only post where it's a member). |
| The **Ask FaultMaven** shortcut isn't in the ⋮ menu | The workspace admin may need to reinstall the app; confirm you're in a workspace where it's installed. |
| A reply in a thread is ignored | FaultMaven only continues threads it was summoned into. `@mention` it (or use the shortcut) to open the case first. |
| "Couldn't read that file" | The file is over 8 MiB or in a channel the bot can't access — put the key text in a text snippet instead. In a channel thread that has no investigation yet, `@mention` it with the snippet. |
| FaultMaven treats a log you pasted as a description, not data | Text in the message, code blocks included, is read as what you say. Click **Yes, save it as data** under the reply if it offers one, or re-send the log as a text snippet (**+** → **Create a text snippet**) or a file. |
| Your message got a ⏭️ reaction | It arrived while FaultMaven was answering someone else. Resend it after its reply lands. |
| "FaultMaven couldn't open an investigation" | Your message was not added. Send it again; in a channel, `@mention` it again. |
| "I stopped waiting on the backend" | The turn may still have gone through. Check the case (Dashboard) before re-sending: a re-send runs as a new turn. |

---

*FaultMaven honors two guarantees in every reply: it never presents an incorrect
conclusion, and it never collapses under pressure — when the data isn't enough,
it names what's missing and keeps working the problem.*
