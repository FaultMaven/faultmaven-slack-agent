"""Shared turn pipeline: find-or-create case, submit a turn, post to Slack.

Every channel surface (mention, message reply, shortcut, button) resolves to the
same operation, so it lives here once: ``run_turn`` advances the case and
``run_turn_and_post`` wraps it with the placeholder→update→error-recovery flow.

Concurrency model (a Slack thread is N:1 — many people, one case):
the backend is linear (a turn advances the case version by one, guarded by
optimistic concurrency), so two turns on the same thread must not overlap.
Instead of queuing overlaps — which would answer a message its sender wrote
*before* seeing FaultMaven's reply, against newer state — we **run the first
message and skip the rest**: while a thread is busy, a new message is dropped and
marked ⏭️ so its sender knows to resend after the reply lands. Callers reserve the
thread with :func:`try_begin_turn` and release it with :func:`end_turn`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from faultmaven import (
    CaseArchivedError,
    CaseArchiveInProgressError,
    CaseDeleteInProgressError,
    CaseNotFoundError,
    CaseTerminalError,
    CaseVersionConflictError,
    FaultMavenAPIError,
    FaultMavenClient,
    FaultMavenCredentialError,
    FaultMavenError,
    FaultMavenNothingCommittedError,
    FaultMavenRateLimitError,
    FaultMavenTimeoutError,
    FaultMavenWorkspaceUnlinkedError,
    IdempotencyKeyReuseError,
    IdempotencyReplayUnavailableError,
    TurnCapExceededError,
    TurnResult,
)
from rendering import build_turn_blocks
from slack_mrkdwn import escape_mrkdwn, to_mrkdwn
from store import CaseStore

logger = logging.getLogger(__name__)

# Set by app.py at the start of shutdown: in-flight turns that fail from the
# teardown itself (closed store/client) must not blame the turn or advise a
# retry the user can't evaluate.
_shutting_down = threading.Event()


def begin_shutdown() -> None:
    """Mark the process as shutting down (affects in-flight error messages)."""

    _shutting_down.set()

#: What the thread shows while a turn is in flight.
#:
#: NOT "Investigating…". INVESTIGATING is a formal case state, so that word
#: asserted a transition that had not happened — on every turn, including the
#: ones the engine deliberately keeps in INQUIRY (a greeting, a how-to
#: question, a case that never becomes an investigation at all). The ``:mag:``
#: magnifier carried the same claim.
#:
#: "Working" is true of every turn type, which is the only property a
#: placeholder needs. Matches the Copilot, which said "Thinking…".
WORKING_PLACEHOLDER = ":hourglass_flowing_sand: Working…"
TURN_ERROR_TEXT = (
    ":warning: FaultMaven hit an error on that turn. Please try again or "
    "@mention me."
)
# Shown only once the recovery loop has run out on an UNKNOWN outcome (FAULTMAVEN_TURN_RECOVERY_SECONDS):
# until then the turn is re-sent under its own key and its answer, when it
# comes, is posted instead. The turn may have committed, so this points at the
# case rather than at a re-send: a re-send is a NEW message with a new key, so
# it would run the turn a second time against state the user never saw. Worded
# so that it never asserts a commit that didn't happen. A timeout while the case
# was being opened is not one of these: see CASE_NOT_OPENED_TEXT.
TURN_TIMEOUT_TEXT = (
    ":hourglass: I stopped waiting on the backend — that turn may still have "
    "gone through. Check the case before sending it again: a re-send runs as a "
    "new turn, and would repeat it if it did."
)
# The backend answered 500 and the re-sends under the turn's key did not settle
# it: a TURN_OUTCOME_UNKNOWN or uncoded 500 may have committed (contract
# 15.1.0), so as with the timeout this
# points at the case, never at a re-send. Not "I stopped waiting": the backend
# answered, with a failure.
TURN_SERVER_ERROR_TEXT = (
    ":warning: FaultMaven hit an error on that turn, and I couldn't confirm "
    "whether it was saved. Check the case before sending it again: a re-send "
    "runs as a new turn, and would repeat it if it did."
)
# The backend ran the turn out of time and committed NOTHING (a labelled 504,
# contract 12.4.0), so a retry is safe: it carries a new key and repeats nothing.
NOTHING_COMMITTED_TEXT = (
    ":hourglass: FaultMaven ran out of time on that turn, and nothing was "
    "saved. You can try again."
)
# REQUEST_TIMEOUT: the turn used its whole time allowance on this input, so the
# same request is likely to again.
NOTHING_COMMITTED_NARROW_TEXT = (
    ":hourglass: FaultMaven ran out of time on that turn, and nothing was "
    "saved. You can try again, but the same request may time out again, so "
    "try narrowing it first (a more specific question, or a smaller file or "
    "snippet)."
)
#: What the thread shows, once, when a turn's first attempt went unanswered and
#: the agent is waiting on it under its key. "Working", not "investigating", for
#: the reason :data:`WORKING_PLACEHOLDER` gives.
STILL_WORKING_TEXT = (
    ":hourglass_flowing_sand: Still working — this turn is taking longer than "
    "usual…"
)
# The turn COMMITTED; only its reply was lost (the backend can no longer replay
# it). So nothing here invites a re-send, which would run it twice: the case has
# the turn, and a follow-up continues from it.
REPLAY_UNAVAILABLE_TEXT = (
    ":white_check_mark: That turn was saved to the case, but I couldn't fetch "
    "its reply. Ask a follow-up and I'll pick up from there."
)
# The backend refused the turn's key as already used for a different turn. Every
# key comes from one Slack message, click or shortcut, so this is a fault on our
# side, never the user's — and one we cannot see past: the turn the key DID
# commit may be this one, sent with different bytes. So this points at the case,
# as the timeout text does, rather than inviting a re-send.
KEY_REUSE_TEXT = (
    ":warning: FaultMaven refused that turn: its key was already used for "
    "another turn (a fault on my side, not yours). Check the case before "
    "re-sending."
)
#: How a thread starts over once its case is gone, by surface. Slack marks a
#: 1:1 conversation with a ``D`` channel-id prefix; this is the one thing that
#: rides on it, and a wrong guess costs a wrong sentence, never a wrong action.
_RESTART_HINT_CHANNEL = "@mention me in this thread to start a fresh investigation"
_RESTART_HINT_DM = "start a new chat with me to open a fresh investigation"


def is_dm_channel(channel_id: str) -> bool:
    """True for a 1:1 conversation (Slack IM channel ids begin with ``D``)."""

    return channel_id.startswith("D")


def case_gone_text(channel_id: str) -> str:
    """What a thread is told when its case can't be found.

    Says the case could not be FOUND rather than that it was deleted: a 404 is
    all we know, and "deleted" asserts a cause (and an intent) we have no
    evidence for — a restored-from-backup backend and a wiped thread map look
    identical from here.

    The refusal is the point. The message the user just sent was written into a
    conversation that had a history behind it, and that history is what has gone
    missing — so answering it on a blank new case would not be continuing their
    investigation, it would be answering a question stripped of everything that
    gave it meaning. Starting over is left to them, as a deliberate act.
    """

    hint = _RESTART_HINT_DM if is_dm_channel(channel_id) else _RESTART_HINT_CHANNEL
    return (
        ":card_index_dividers: I couldn't find this investigation's case, so I "
        "can't pick this up where we left off — the context behind your message "
        f"is gone. When you're ready, {hint}. (This conversation stays in Slack "
        "either way.)"
    )


#: Shown on the first reply of an investigation that REPLACES one whose case
#: went missing. A re-summons is the one place opening a new case is right — the
#: user asked for it — but the reply would otherwise arrive carrying a case id
#: they never saw created, answering as though the thread had no history. It
#: says which of those two things happened.
RESTARTED_AFTER_MISSING_CASE = (
    ":card_index_dividers: I couldn't find the earlier case for this thread, so "
    "this is a new investigation — anything FaultMaven had worked out before is "
    "gone, though the thread itself is all still here."
)
# The case concluded and is read-only, but it still EXISTS and is still online:
# the backend answers text-only questions about it and refuses only evidence and
# state changes. So this says what still works, rather than reading as a fault.
CASE_CLOSED_TEXT = (
    ":white_check_mark: This investigation is closed, so I can't take new "
    "data or change its status. I can still answer questions about what we "
    "found — for anything new, start a fresh thread and @mention me."
)
# A delete of the case is running; nothing of the turn ran. No restart hint: the
# thread is not unlinked, so the next message here reaches the same case —
# refused again while the delete runs, told the case is gone once it is, or
# answered if the delete failed and kept it.
CASE_DELETING_TEXT = (
    ":wastebasket: This investigation's case is being deleted, so I didn't add "
    "your message. Give it a moment and write here again: I'll pick it up if "
    "the delete didn't go through, or tell you it's gone."
)
#: ``Settings.faultmaven_dashboard_url``, installed once by ``register_listeners``.
_dashboard_url = ""


def configure_dashboard_url(url: str) -> None:
    """Install the dashboard's origin, for :func:`case_archived_text`'s link."""

    global _dashboard_url
    _dashboard_url = url.strip().rstrip("/")


def case_archived_text(case_id: str, channel_id: str) -> str:
    """What a thread is told when its case is archived.

    Not :func:`case_gone_text`: the case is there to read, and the thread stays
    on it, so an @mention in this thread would meet the same refusal.
    """

    record = (
        f"Read its record: <{_dashboard_url}/cases/{case_id}>."
        if _dashboard_url
        else f"Its record is in the FaultMaven dashboard, case {case_id}."
    )
    restart = (
        "start a new chat with me"
        if is_dm_channel(channel_id)
        else "start a new thread and @mention me"
    )
    return (
        "This investigation is archived and read-only, so I didn't add your "
        f"message. {record} For anything new, {restart}."
    )


# Archiving holds the case and nothing of the turn ran. The next message here is
# answered, or finds the case archived.
CASE_ARCHIVING_TEXT = (
    "This investigation is being archived, so I didn't add your message. "
    "Nothing was saved. Write here again in a minute."
)
# Opening the thread's case failed, so the message was never sent. Whether the
# case was opened is not known, and does not matter: at worst it is empty.
CASE_NOT_OPENED_TEXT = (
    ":warning: FaultMaven couldn't open an investigation, so your message was "
    "not added. Please send it again."
)
# The turn did NOT commit (another writer advanced the case first), so this is
# the one 409 where re-sending is the right advice. Kept distinct from
# CASE_CLOSED_TEXT: telling someone their live case is closed would be wrong,
# and telling them a transient conflict is permanent would strand them.
CASE_BUSY_TEXT = (
    ":arrows_counterclockwise: The case moved on while I was working on that "
    "turn, so I didn't apply it. Send it again and I'll pick it up."
)
# The agent's own credential is dead (ADR-012 D10). Nothing the user does fixes
# it, and retrying just reproduces it — point at the operator without leaking
# what the credential is or why it failed.
CREDENTIAL_ERROR_TEXT = (
    ":warning: I can't sign in to FaultMaven right now, so I can't work on "
    "this. This needs an admin to restore my access — retrying won't help."
)
# This workspace has no FaultMaven credential bound to it (ADR-017 D6), so there
# is no enterprise its cases could correctly belong to. Deliberately says
# "isn't connected" rather than reporting a fault: nothing is broken, the install
# is simply not finished, and the fix belongs to a FaultMaven admin rather than
# to whoever is standing in the channel.
WORKSPACE_UNLINKED_TEXT = (
    ":link: This Slack workspace isn't connected to FaultMaven yet, so I can't "
    "open an investigation here. A FaultMaven admin needs to finish linking it."
)
# The failure came from our own teardown, not the turn: say so.
RESTARTING_TEXT = (
    ":arrows_counterclockwise: I'm restarting and couldn't finish that turn — "
    "please resend it in a minute."
)
# Shared decline for a message whose only content was undownloadable files.
#: What a bare ``@FaultMaven`` (no text, no readable file) sends when the thread
#: is not yet a seeded investigation: a summons to open one from the thread's
#: discussion. Also the fallback when a backend older than contract 2.8.0
#: refuses the EMPTY turn a seeded thread sends (see ``run_turn_and_post``).
SUMMONS_TEXT = "Please investigate this thread."
#: The summons as a turn's ``(query, query_source)``: this agent's text.
SUMMONS_QUERY = (SUMMONS_TEXT, "generated")
#: The query of a message that carries only files (:func:`resolve_query`).
FILES_ONLY_QUERY = "Please investigate the attached file(s)."

UNREADABLE_FILES_TEXT = (
    ":information_source: I couldn't read the attached file(s) (too large, or "
    "I lack access). Put the key part in a text snippet and I'll take it from "
    "there."
)

#: How to make a Slack text snippet, as the user does it. Slack's own help
#: (slack.com/help/articles/204145658) documents the composer's *+* menu entry;
#: it does not document a long paste converting on its own, so nothing here
#: claims one does.
SNIPPET_HOW_TO = "the *+* in the message box → *Create a text snippet*"

#: Where data goes, said once per thread, on the reply that opens its case (see
#: ``run_turn_and_post``). FaultMaven reads message text as the user's CLAIMS;
#: only submitted data — a file, or a snippet, which ``slack_files`` forwards as
#: ``pasted_content`` — is EVIDENCE. The message text goes as ``query``, code
#: blocks included, so a log pasted there is a claim, and nothing on screen says
#: so unless this does. Agent chrome: it rides in its own context block, never
#: inside the engine's reply text.
DATA_CHANNEL_HINT = (
    ":page_facing_up: Share logs, command output or config as a *text snippet* "
    f"({SNIPPET_HOW_TO}) or an attached file. I read the message text itself — "
    "code blocks included — as your description of the problem, not as data."
)


def skipped_files_note(skipped: list[str]) -> str:
    """User-facing note for attachments beyond the one-file-per-turn limit.

    The backend ingests one file per turn; extra attachments on a single
    Slack message are not downloaded (see ``download_message_content``).
    Say so instead of dropping them silently — the fix is in the user's
    hands (send each in its own message).
    """

    names = ", ".join(f"`{n}`" for n in skipped)
    return (
        f":information_source: I can take one file per message — I kept the "
        f"first and skipped {names}. Send each in its own message and I'll "
        "ingest them."
    )


def _humanize_seconds(seconds: int) -> str:
    """A wait a person can act on: "45 seconds", "3 minutes", "about an hour"."""

    if seconds < 90:
        return f"{max(seconds, 1)} seconds"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} minutes"
    hours = seconds / 3600
    return "about an hour" if hours < 1.5 else f"about {round(hours)} hours"


def _rate_limited_text(retry_after: int | None) -> str:
    """The user-facing message for backend backpressure.

    Says *rate limited* rather than "hit an error": the turn was refused
    deliberately and nothing is broken, so an error framing sends people to
    check the wrong things.

    Without a stated wait it advises "in a little while" rather than naming a
    number — inventing one earns the user a second refusal.
    """

    if retry_after is None:
        return (
            ":hourglass_flowing_sand: FaultMaven is rate-limiting requests right "
            "now, so I didn't run that turn. Send it again in a little while."
        )
    return (
        f":hourglass_flowing_sand: FaultMaven is rate-limiting requests right "
        f"now, so I didn't run that turn. Send it again in "
        f"{_humanize_seconds(retry_after)}."
    )


def _turn_cap_text(cap: TurnCapExceededError) -> str:
    """Why the daily turn cap stopped a turn: the backend's own message.

    That message is written for the person who sent the turn (the limit, and
    when it resets, in UTC), so it is quoted rather than reworded. Without one,
    the reset is quoted from ``Retry-After``.
    """

    if cap.detail:
        return escape_mrkdwn(cap.detail[:300])
    text = "This workspace has used its FaultMaven turns for today."
    if cap.retry_after is not None:
        text += f" They reset in {_humanize_seconds(cap.retry_after)}."
    return text


class CaseNotOpenedError(FaultMavenError):
    """:func:`run_turn` could not open the thread's case, so its message was
    never sent. Raised from the failure, which the log keeps."""


def turn_error_text(exc: Exception, channel_id: str = "") -> str:
    """The user-facing message for a failed turn, by failure class.

    ``channel_id`` only picks the wording of the "start over" hint in the
    case-not-found and archived branches (see :func:`case_gone_text`,
    :func:`case_archived_text`); every other branch reads the same on every
    surface. :func:`_mention_hint` adds what a channel thread without a case
    needs.

    One generic "try again" for everything actively misleads: a 4xx reproduces
    identically on retry, and a timeout's turn may have committed — only
    transient transport/5xx failures deserve the retry advice.
    """

    # "Indeterminate — the backend may have committed this turn" is checked
    # BEFORE the shutdown override: a commit-then-fail during drain must still
    # warn against a blind re-send, not tell the user to resend in a minute. This
    # is a single class — the client already maps a client-side read timeout AND
    # an unlabelled gateway 502/504 to FaultMavenTimeoutError, so this layer
    # never inspects a status code to recognize it. Everything else (a genuine
    # 404, a 4xx, a teardown-induced error) prefers the shutdown message during
    # drain, matching the original ordering.
    if isinstance(exc, FaultMavenTimeoutError):
        if exc.turn_cap is not None:
            # Recovery gave up because the daily cap refused the re-check: the
            # turn may still have gone through, AND a new message cannot run
            # until the cap resets. Both are said.
            return (
                ":hourglass: I couldn't confirm whether that turn went through: "
                f"FaultMaven refused my re-check. {_turn_cap_text(exc.turn_cap)} "
                "Check the case before sending it again: a re-send runs as a new "
                "turn, and would repeat it if it did."
            )
        if exc.server_error:
            return TURN_SERVER_ERROR_TEXT
        return TURN_TIMEOUT_TEXT
    # Above the shutdown override: the turn committed, which a restart does not
    # undo, so "resend it in a minute" would run it twice.
    if isinstance(exc, IdempotencyReplayUnavailableError):
        return REPLAY_UNAVAILABLE_TEXT
    # Above it for the same reason: whatever that key committed is still
    # committed after a restart.
    if isinstance(exc, IdempotencyKeyReuseError):
        return KEY_REUSE_TEXT
    # Also checked before the shutdown override: a dead credential outlives the
    # restart the shutdown message promises, so "resend in a minute" would be a
    # false promise.
    if isinstance(exc, FaultMavenCredentialError):
        return CREDENTIAL_ERROR_TEXT
    # Above the shutdown override for the same reason as the credential rule: an
    # unbound workspace stays unbound across our restart, so "resend in a minute"
    # would be a false promise. Refusing is the designed behavior, not a fault —
    # answering as the default account would file this workspace's case inside
    # another tenant.
    if isinstance(exc, FaultMavenWorkspaceUnlinkedError):
        return WORKSPACE_UNLINKED_TEXT
    # Also above the override, and for the same reason. A case the backend can't
    # find will not be there after the restart either, and the thread has just
    # been tombstoned — so the resend the drain notice invites gets the
    # case-not-found reply anyway. Better to say that now than a minute from now.
    if isinstance(exc, CaseNotFoundError):
        return case_gone_text(channel_id)
    # Above the shutdown override for the credential rule's reason: a concluded
    # case is PERMANENT, so "resend it in a minute" is a promise the restart
    # cannot keep — the resend fails identically, forever. The missing case
    # above it qualifies on the same ground; what separates the two is only
    # what the user is left able to do, and each message says which.
    if isinstance(exc, CaseTerminalError):
        return CASE_CLOSED_TEXT
    # Above the override too: a restart does not undo a delete that succeeds, so
    # "resend it in a minute" would be a promise about a case that may be gone.
    if isinstance(exc, CaseDeleteInProgressError):
        return CASE_DELETING_TEXT
    # Above the override for the same reason: a restart undoes neither.
    if isinstance(exc, CaseArchivedError):
        return case_archived_text(exc.case_id, channel_id)
    if isinstance(exc, CaseArchiveInProgressError):
        return CASE_ARCHIVING_TEXT
    # Above the override too: the cap resets at a fixed time that our restart
    # does not bring forward, so "resend it in a minute" would be refused. Above
    # the rate-limit branch below, whose "rate-limiting right now" misnames a
    # daily allowance.
    if isinstance(exc, TurnCapExceededError):
        return (
            f":no_entry: I didn't run that turn. {_turn_cap_text(exc)} "
            "Send it again once it has reset."
        )
    if _shutting_down.is_set():
        return RESTARTING_TEXT
    # Below the override: no turn was sent, so sending it after the restart is safe.
    if isinstance(exc, CaseNotOpenedError):
        return CASE_NOT_OPENED_TEXT
    # Transient — the turn never committed — so this one stays BELOW the
    # shutdown override, where "resend in a minute" is exactly right. It sits
    # above the generic 4xx branch, whose "re-sending the same input won't help"
    # is the opposite of the truth here. Neither 409 shows an HTTP status:
    # neither is a malfunction.
    if isinstance(exc, CaseVersionConflictError):
        return CASE_BUSY_TEXT
    # A labelled 504: the backend ran the turn and committed nothing, so unlike
    # the timeout class above a retry is exactly right (below the override for
    # the same reason as the version conflict).
    if isinstance(exc, FaultMavenNothingCommittedError):
        if exc.kind == "request_timeout":
            return NOTHING_COMMITTED_NARROW_TEXT
        return NOTHING_COMMITTED_TEXT
    # Backend backpressure. Transient, so it must NOT get the generic 4xx
    # "re-sending won't help" — but TURN_ERROR_TEXT's bare "please try again"
    # was no better: it dropped both the reason and the wait, so the user
    # retried immediately and was refused again. The wait is the only actionable
    # part of a 429, and it varies by two orders of magnitude across the
    # backend's buckets (~60s for the per-minute ones, up to an hour for the
    # hourly), so it is quoted rather than guessed at. Kept above the generic
    # 4xx branch below.
    if isinstance(exc, FaultMavenRateLimitError):
        return _rate_limited_text(exc.retry_after)
    if isinstance(exc, FaultMavenAPIError) and 400 <= exc.status_code < 500:
        if exc.status_code == 429:
            # A 429 that did not arrive as FaultMavenRateLimitError — only
            # possible from a caller constructing FaultMavenAPIError directly.
            return _rate_limited_text(None)
        detail = escape_mrkdwn(exc.detail[:200]) if exc.detail else ""
        suffix = f": _{detail}_" if detail else "."
        return (
            f":warning: FaultMaven rejected that turn "
            f"(HTTP {exc.status_code}){suffix} "
            "Re-sending the same input won't help."
        )
    # A turn's coded 5xx other than a 500 is the app's own answer and commits
    # nothing, so nothing was saved and a retry is safe. Its detail is a sentence
    # written for the user ("The AI provider could not process this request."),
    # so it is shown; an uncoded 5xx may be a proxy's page, and keeps the generic
    # text. A 500 keeps it too: one that may have committed
    # (``TURN_OUTCOME_UNKNOWN`` or uncoded, contract 15.1.0) arrives as the
    # unknown outcome, and the detail of any other says only that it failed.
    if isinstance(exc, FaultMavenAPIError) and exc.status_code > 500 and exc.code:
        detail = escape_mrkdwn(exc.detail[:200]) if exc.detail else ""
        suffix = f": _{detail}_" if detail else "."
        return (
            f":warning: FaultMaven couldn't complete that turn{suffix} "
            "Nothing was saved, so please try again."
        )
    return TURN_ERROR_TEXT


def retry_may_help(exc: Exception) -> bool:
    """Does :func:`turn_error_text` invite the user to send that turn again?

    The companion to ``turn_error_text``: that function *words* the advice, this
    one answers the same question in a form a caller can act on — a Slack button
    is only worth re-arming when a re-click can actually succeed. **Keep the two
    in sync**; if they disagree, the message and the buttons tell the user
    opposite things.

    False for the whole "don't re-send" family, each for its own reason:
    a timeout's turn may have COMMITTED (a labelled 504's did not, and re-arms), an unreplayable one DID, and a reused
    key's may have (a re-click double-submits it against state the user never
    saw), a dead credential and
    a concluded or archived case reproduce identically forever, a 4xx rejects the same input every time, and a missing
    case has already been unlinked — its retry wouldn't repeat the failure, it
    would land the stale decision on whatever fresh case the thread opens next,
    which is worse than refusing it.

    True for a case being deleted, draining or not: a re-click is refused again
    while the delete runs, refused by the 404 path (which tombstones) once the
    case is gone, and applied if the delete failed and kept it (on a case the
    agent still drives) — safe in every outcome outside core's accepted lease
    residuals (see ``faultmaven.client._DEFINITIVE_WHILE_RECOVERING``), and what
    the reply's "write here again" asks for.
    """

    if isinstance(
        exc,
        (
            FaultMavenTimeoutError,
            IdempotencyReplayUnavailableError,
            IdempotencyKeyReuseError,
            FaultMavenCredentialError,
            FaultMavenWorkspaceUnlinkedError,
            CaseTerminalError,
            CaseArchivedError,
            CaseNotFoundError,
        ),
    ):
        return False
    if _shutting_down.is_set():
        return True  # RESTARTING_TEXT: "please resend it in a minute"
    if isinstance(
        exc,
        (
            CaseVersionConflictError,
            CaseDeleteInProgressError,  # refused, tombstoned or applied: safe
            FaultMavenRateLimitError,
            FaultMavenNothingCommittedError,  # nothing committed: a re-click is safe
        ),
    ):
        return True
    if isinstance(exc, FaultMavenAPIError) and 400 <= exc.status_code < 500:
        return exc.status_code == 429  # a 429 is backpressure, not a bad request
    return True  # transient transport/5xx — TURN_ERROR_TEXT's "please try again"


def _mention_hint(
    text: str, exc: Exception, store: CaseStore, team_id: str, channel: str, thread_ts: str
) -> str:
    """What to add to ``text``, the reply to the failure ``exc``.

    In a channel, a plain reply is ignored while its thread has no case. So a
    reply there that invites the user to send the message again also asks for an
    ``@mention``, unless it does already.
    """

    if is_dm_channel(channel) or not retry_may_help(exc) or "@mention" in text:
        return ""
    try:
        has_case = store.get(team_id, channel, thread_ts) is not None
    except Exception as store_exc:  # noqa: BLE001 — a store closed at shutdown must not cost the reply
        logger.warning("store read failed in %s: %s", channel, store_exc)
        return ""
    return "" if has_case else " @mention me when you do."


def notification_text(result: TurnResult) -> str:
    """The short ``text=`` fallback accompanying a blocks post, neutralized."""

    return escape_mrkdwn(str(result.agent_response))[:300]


def plain_fallback(agent_response: str) -> str:
    """Plain-text degradation of a committed turn's reply.

    Runs through :func:`to_mrkdwn` so the degraded path keeps BOTH properties
    of the blocks path: untrusted entities stay neutralized (a raw
    ``agent_response`` here would re-open the ``<!channel>`` injection exactly
    when blocks fail) and Markdown still renders. ``str()`` guards schema
    drift — this function must never raise.
    """

    text = to_mrkdwn(str(agent_response))
    if len(text) > 3500:
        text = text[:3500] + "…\n_(reply truncated — full analysis is on the case)_"
    return text


def stripped_blocks(message: dict) -> tuple[list[dict], str]:
    """The message's blocks without the ``actions`` block, plus fallback text.

    Defensive: if the surface delivered a thinner message whose blocks carry no
    section (so removing the ``actions`` block would leave the question blank),
    rebuild a section from the message's fallback ``text`` — the question must
    never vanish, leaving only the echoed choice with nothing it answered.
    """

    text = message.get("text") or "FaultMaven"
    kept = [b for b in message.get("blocks", []) if b.get("type") != "actions"]
    if not any(b.get("type") == "section" for b in kept):
        kept.insert(0, {"type": "section", "text": {"type": "mrkdwn", "text": text}})
    return kept, text


def has_actions_blocks(blocks: list[dict] | None) -> bool:
    """True if the blocks contain interactive button actions."""

    return bool(blocks and any(b.get("type") == "actions" for b in blocks))


def disable_previous_actions(
    client: WebClient,
    store: CaseStore,
    team_id: str,
    channel: str,
    thread_ts: str,
) -> None:
    """Strip choice buttons off any previous turn message in this thread.

    Call this only once the conversation has *actually* advanced — after the
    new turn committed — so a turn that failed never takes down a question the
    user can still answer. Best-effort: never raises.
    """

    last_action_ts = None
    try:
        last_action_ts = store.get_last_action_ts(team_id, channel, thread_ts)
        if not last_action_ts:
            return
        resp = client.conversations_replies(
            channel=channel,
            ts=thread_ts,
            latest=last_action_ts,
            oldest=last_action_ts,
            inclusive=True,
            # conversations.replies always returns the thread parent first, so
            # limit=1 can come back as the parent alone and match nothing.
            limit=2,
        )
        for msg in resp.get("messages", []):
            if msg.get("ts") != last_action_ts:
                continue
            if has_actions_blocks(msg.get("blocks")):
                kept, text = stripped_blocks(msg)
                client.chat_update(
                    channel=channel,
                    ts=last_action_ts,
                    blocks=kept,
                    text=text,
                )
            # Only now that the buttons are provably down: forgetting them
            # while they are still on screen would leave them live with
            # nothing tracking them.
            store.clear_last_action_ts(team_id, channel, thread_ts)
            break
    except Exception as exc:  # noqa: BLE001 — disabling old buttons is best-effort
        logger.warning(
            "could not disable previous action buttons in %s (ts=%s): %s",
            channel,
            last_action_ts or "?",
            exc,
        )


def record_posted_turn(
    store: CaseStore,
    team_id: str,
    channel: str,
    thread_ts: str,
    ts: str | None,
    blocks: list[dict] | None,
) -> None:
    """Record the turn just posted: which message is current, and whether it
    carries live choice buttons.

    ``ts`` is the message the turn landed on (``None`` if no post survived, in
    which case the previously recorded turn stands — see
    :meth:`CaseStore.record_turn`). Runs after the backend committed the turn
    and the reply went out, so a store-write failure here must NOT sink the
    reply and mislabel it a turn error (the same rule :func:`run_turn` applies
    to ``mark_seeded``); the only cost of a missed record is a stale-click
    guard still pointing at the previous turn.
    """

    try:
        store.record_turn(
            team_id,
            channel,
            thread_ts,
            turn_ts=ts,
            action_ts=ts if has_actions_blocks(blocks) else None,
        )
    except Exception as exc:  # noqa: BLE001 — never lose a committed turn to a store write
        logger.warning(
            "could not record turn message %s in %s (committed turn kept): %s",
            ts or "?", channel, exc,
        )


def deliver_turn_result(
    post,
    result: TurnResult,
    *,
    case_id: str | None = None,
    decorate=None,
) -> list[dict] | None:
    """Render and post a COMMITTED turn via ``post(text, blocks) -> bool``.

    ``post`` must be guarded (log-and-return-False, never raise). The backend
    already advanced the case, so every degradation step here — rendering
    failure, blocks rejected, plain retry — avoids "try again"; the last
    resort is a plain-text reply, and total posting failure is the caller's
    logs, never a retry prompt. ``decorate`` may mutate the built blocks
    (addressing, intro notes) and is guarded with the rendering. Returns the
    delivered blocks on success, or None on degradation.
    """

    blocks = None
    try:
        blocks = build_turn_blocks(result, case_id=case_id)
        if decorate is not None:
            decorate(blocks)
    except Exception as exc:  # noqa: BLE001 — rendering must not eat a committed turn
        logger.exception("rendering turn result failed: %s", exc)
    if blocks is not None and post(notification_text(result), blocks):
        return blocks
    post(plain_fallback(result.agent_response), None)
    return None


def unlink_stale_case(
    store: CaseStore, team_id: str, channel: str, thread_ts: str, case_id: str
) -> None:
    """Tombstone the thread whose case the backend could not find.

    Not a DELETE: the thread stops routing to the missing case either way, but
    the tombstone is what lets the next reply here be answered instead of
    silently dropped as chatter in a thread we don't know (see
    :meth:`CaseStore.mark_unlinked`).
    """

    store.mark_unlinked(team_id, channel, thread_ts)
    logger.warning(
        "Case %s could not be found; unlinked thread %s", case_id, thread_ts
    )


# Reaction added to a message that was skipped because the thread was busy.
SKIPPED_REACTION = "track_next"  # ⏭️
# One-time etiquette note on the first reply in a channel thread.
_INTRO_WARNING = (
    ":bulb: I take these one at a time — wait for my reply before sending the "
    "next, or it'll be skipped (:track_next:) and you can resend it."
)


class Dedup:
    """Thread-safe, bounded guard against duplicate event delivery.

    Bolt dispatches listeners across a thread pool, so the check-and-record must
    be atomic; eviction drops the oldest key (LRU) rather than flushing the whole
    set, so a recently-seen retry can't slip through right after an overflow.
    """

    def __init__(self, maxsize: int = 5000) -> None:
        self._seen: "OrderedDict[str, None]" = OrderedDict()
        self._max = maxsize
        self._lock = threading.Lock()

    def seen(self, key: str) -> bool:
        """Has this key been recorded? Recording nothing either way.

        For a caller whose work can fail: ``is_duplicate`` answers and records
        in one step, which is right for event delivery (the event arrived, and
        that is the whole fact) but wrong when the key stands for a conclusion
        the caller has not reached yet. Marking such a key up front spends it on
        an attempt that never produced an answer.
        """

        with self._lock:
            return bool(key) and key in self._seen

    def is_duplicate(self, key: str) -> bool:
        with self._lock:
            if not key:
                return False
            if key in self._seen:
                self._seen.move_to_end(key)
                return True
            self._seen[key] = None
            if len(self._seen) > self._max:
                self._seen.popitem(last=False)  # drop oldest
            return False


class _ThreadGate:
    """One 'busy' slot per Slack thread — the basis of drop-if-busy.

    ``try_enter`` marks a thread busy and returns True if it was idle, or False if
    a turn is already running for it. ``release`` frees it. The busy set only ever
    holds *currently-running* threads (released in the caller's ``finally``), so it
    stays small without any eviction bookkeeping.
    """

    def __init__(self) -> None:
        self._busy: set[str] = set()
        self._guard = threading.Lock()

    def try_enter(self, key: str) -> bool:
        with self._guard:
            if key in self._busy:
                return False
            self._busy.add(key)
            return True

    def is_busy(self, key: str) -> bool:
        with self._guard:
            return key in self._busy

    def release(self, key: str) -> None:
        with self._guard:
            self._busy.discard(key)


_gate = _ThreadGate()

# Turn worker threads currently in flight, so shutdown can drain them (a
# daemon thread killed mid-turn strands its placeholder at "Working…").
_active_turns: set[threading.Thread] = set()
_active_turns_lock = threading.Lock()


def _thread_key(team_id: str, channel: str, thread_ts: str) -> str:
    return "\x00".join((team_id, channel, thread_ts))


def is_thread_busy(team_id: str, channel: str, thread_ts: str) -> bool:
    """True while a turn is running for this thread (gate held)."""

    return _gate.is_busy(_thread_key(team_id, channel, thread_ts))


def mark_skipped(client: WebClient, channel: str, ts: str) -> None:
    """Mark a dropped message ⏭️ so its sender knows to resend. Never raises."""

    try:
        client.reactions_add(
            channel=channel, timestamp=ts, name=SKIPPED_REACTION
        )
    except Exception as exc:  # noqa: BLE001 — reacting must never raise on the drop path
        # e.g. reactions:write not (re)consented → the skip has no visible
        # signal; log it loudly so the missing scope is diagnosable.
        logger.warning(
            "Could not mark a skipped message in %s (%s) — is reactions:write "
            "granted? The message was dropped with no ⏭️.",
            channel,
            exc,
        )


def try_begin_turn(
    client: WebClient,
    *,
    team_id: str,
    channel: str,
    thread_ts: str,
    skip_ts: str | None = None,
) -> bool:
    """Reserve a thread for a turn (drop-if-busy).

    Returns True if the thread was idle — the caller now owns it and MUST call
    :func:`end_turn` when done. Returns False if a turn is already running; the
    caller should stop. When ``skip_ts`` is given, the skipped message is marked
    :data:`SKIPPED_REACTION` so its sender knows it was ignored and can resend.
    """

    if _gate.try_enter(_thread_key(team_id, channel, thread_ts)):
        return True
    if skip_ts:
        mark_skipped(client, channel, skip_ts)
    return False


def end_turn(team_id: str, channel: str, thread_ts: str) -> None:
    """Release a thread reserved by :func:`try_begin_turn` (call in ``finally``)."""

    _gate.release(_thread_key(team_id, channel, thread_ts))


def offload_turn(work, *, team_id: str, channel: str, thread_ts: str) -> None:
    """Run ``work()`` on a tracked background daemon, releasing the gate after.

    The caller must already hold the thread gate (:func:`try_begin_turn`). The
    thread is registered so :func:`drain_turns` can wait for it at shutdown.
    """

    def runner() -> None:
        try:
            work()
        except Exception as exc:  # noqa: BLE001 — last line of defense for a bg turn
            logger.exception("gated turn failed in %s: %s", channel, exc)
        finally:
            end_turn(team_id, channel, thread_ts)
            with _active_turns_lock:
                _active_turns.discard(threading.current_thread())

    thread = threading.Thread(target=runner, daemon=True)
    with _active_turns_lock:
        _active_turns.add(thread)
    try:
        thread.start()
    except BaseException:
        # start() can fail under resource exhaustion ("can't start new
        # thread"); the runner's finally never runs then, so undo its work
        # here — otherwise the gate stays held forever (a permanently
        # ⏭️-wedged Slack thread) and drain_turns would later join() a
        # never-started Thread, which raises.
        with _active_turns_lock:
            _active_turns.discard(thread)
        end_turn(team_id, channel, thread_ts)
        raise


def drain_turns(timeout: float) -> None:
    """Give in-flight turns up to ``timeout`` seconds to finish (at shutdown)."""

    deadline = time.monotonic() + timeout
    with _active_turns_lock:
        pending = list(_active_turns)
    for thread in pending:
        try:
            thread.join(max(0.0, deadline - time.monotonic()))
        except Exception as exc:  # noqa: BLE001 — drain must never abort shutdown cleanup
            logger.warning("drain join failed for %s: %s", thread.name, exc)
    leftover = sum(1 for t in pending if t.is_alive())
    if leftover:
        logger.warning(
            "Shutting down with %d turn(s) still in flight after %.0fs grace",
            leftover,
            timeout,
        )


def run_gated(
    client: WebClient,
    *,
    team_id: str,
    channel: str,
    thread_ts: str,
    skip_ts: str | None,
    work,
) -> bool:
    """Reserve the thread and run ``work()`` on a background daemon.

    Returns True and offloads ``work`` (releasing the thread when it finishes) if
    the thread was idle; the Bolt listener thread returns immediately, so a long
    turn never pins a Socket Mode worker or delays the envelope ack. Returns False
    if a turn is already running — the caller decides how to signal that; when
    ``skip_ts`` is given the busy message is marked ⏭️ automatically.
    """

    if not try_begin_turn(
        client, team_id=team_id, channel=channel, thread_ts=thread_ts,
        skip_ts=skip_ts,
    ):
        return False
    offload_turn(work, team_id=team_id, channel=channel, thread_ts=thread_ts)
    return True


def resolve_query(
    raw_text: str | None, *, downloaded_files: bool
) -> tuple[str, str | None] | None:
    """The turn's ``(query, query_source)``, or ``None`` if there's nothing to
    investigate.

    ``raw_text`` may be missing/``None`` (Slack sends ``text: null`` on some
    file-share messages) or whitespace. Returns ``None`` only when there is no
    text *and* no ingestible file, so a caller can decline (tell the user)
    instead of opening a blank case with an empty query the backend rejects.
    The user's own text has no source (core reads it as typed); the query this
    agent writes for a files-only message is ``generated``.
    """

    text = (raw_text or "").strip()
    if text:
        return text, None
    if downloaded_files:
        return FILES_ONLY_QUERY, "generated"
    return None


def message_turn_key(team_id: str, channel: str, ts: str | None) -> str:
    """The ``Idempotency-Key`` of a turn asked for by one Slack message."""

    return _turn_key("msg", ts, team_id, channel)


def click_turn_key(team_id: str, channel: str, action_ts: str | None) -> str:
    """The ``Idempotency-Key`` of a turn asked for by one button click."""

    return _turn_key("click", action_ts, team_id, channel)


def shortcut_turn_key(team_id: str, trigger_id: str | None) -> str:
    """The ``Idempotency-Key`` of a turn asked for by one shortcut invocation."""

    return _turn_key("shortcut", trigger_id, team_id)


def view_turn_key(team_id: str, view_id: str | None) -> str:
    """The ``Idempotency-Key`` of a turn asked for by one modal submission."""

    return _turn_key("view", view_id, team_id)


def _turn_key(namespace: str, distinguishing: str | None, *scope: str) -> str:
    """The ``Idempotency-Key`` for one logical turn, from Slack's own identity.

    ``namespace:team:channel:ts`` for a message (``msg``), the same on the
    click's ``action_ts`` (``click``), ``shortcut:team:trigger_id``, and
    ``view:team:view_id`` for a data-box submission (one modal, one paste). The
    message ts and the trigger_id are what this agent already dedupes Slack's
    redeliveries on, so a redelivered event (even to a restarted process, whose
    in-memory dedup is empty) is the same turn to the backend too, as long as
    it sends the same bytes: one redelivered across a release that changed
    what the turn sends (``query_source``, faultmaven#2717) is refused as a
    key reuse (:data:`KEY_REUSE_TEXT`) rather than replayed, and so is a
    mention or thread reply whose first delivery seeded the thread: its
    redelivery reads the thread as seeded, so its summons and catch-up differ
    (pre-existing; FaultMaven/faultmaven#3072). An action_ts names one click.
    The namespace keeps them apart: a click's action_ts and a message's ts are
    both Slack timestamps and could coincide.

    sha256 hex: deterministic, 64 characters, and inside the header's published
    grammar (8–255 of ``[A-Za-z0-9_-]``) whatever the identity contains — a
    Slack ts carries a dot, which the grammar refuses. Not truncated; it fits.

    Only the ``distinguishing`` part — the one that names THIS message, click
    or invocation — decides the fallback. Without it every such turn would
    share one key and the second would be refused as a reuse, so the turn gets
    a fresh random key instead: it still recovers within this process, it only
    loses the redelivery match. An empty scope part is no reason to: an
    org-wide (Grid) install can arrive with no ``team_id``, and the
    distinguishing part still names one turn.
    """

    if not distinguishing:
        logger.warning(
            "no %s identity for this turn; using a one-off Idempotency-Key", namespace
        )
        return secrets.token_hex(32)
    identity = ":".join((namespace, *(part or "" for part in scope), distinguishing))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


#: Domain separation: the key is a Slack secret with a use of its own (the
#: signing secret signs Slack's requests), so the id is never a value computed
#: for that use.
_REQUESTER_DOMAIN = b"faultmaven-requester\0"
#: ``Settings.requester_key``, installed once by ``register_listeners``.
_requester_key = ""


def configure_requester_key(key: str) -> None:
    """Install the HMAC key of :func:`requester_for` (``Settings.requester_key``:
    the signing secret under http, the app token under socket)."""

    global _requester_key
    _requester_key = key


def requester_for(context) -> str | None:
    """The turn's opaque requester id, from Bolt's ``context``, or None.

    ``HMAC-SHA256(key, b"faultmaven-requester\\0" + b"<namespace>:<user>")``,
    hex, cut to 32 characters: inside core's ``[A-Za-z0-9_-]{16,64}``. The user
    is ``context.user_id`` on every surface. The namespace is
    ``context.enterprise_id``, else ``context.team_id``: on an Enterprise Grid
    org-wide install an event arrives with no team while a click carries the
    workspace's, so keying on the team would give one person two ids.

    It is an ordering key and nothing more: core orders one service account's
    worker jobs between the people behind it, and authorizes nothing by it.
    Workspaces that share the process-wide default credential are one account,
    so their people rotate together. It is not stable (a rotated key gives
    everyone a new id) and not an identity. Core holds a per-requester stamp in
    memory while the account is busy; nothing persists it. None, so no header,
    when there is no user or no key.
    """

    user = getattr(context, "user_id", None)
    if not _requester_key or not user:
        return None
    namespace = getattr(context, "enterprise_id", None) or getattr(context, "team_id", None)
    message = _REQUESTER_DOMAIN + f"{namespace or ''}:{user}".encode("utf-8")
    return hmac.new(_requester_key.encode("utf-8"), message, hashlib.sha256).hexdigest()[:32]


def slack_ts_to_iso(ts: str | None) -> str | None:
    """Slack's ``"1754336177.123456"`` → an ISO-8601 UTC instant, or None.

    Slack timestamps are epoch seconds with a microsecond suffix. This is the
    only place the conversion happens, so a malformed ts degrades to None (no
    observation time) rather than propagating a bogus instant — the engine
    treats a missing observation time as *unknown*, which is honest; a wrong one
    would be worse than none.

    The exception list is wider than it looks like it needs to be, and
    deliberately so. ``float("inf")`` and ``1e20`` raise ``OverflowError``, and
    out-of-range values raise ``OSError`` on some platforms — neither is a
    ``ValueError``. The only call site runs inside ``work()`` AFTER the
    placeholder is posted and outside any try, so an escaping exception is not
    "a bad timestamp is ignored", it is ":hourglass_flowing_sand: Working…" left in the
    channel forever with no reply.
    """

    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        logger.warning("un-parseable Slack ts %r; sending no observation time", ts)
        return None


def run_turn(
    fm: FaultMavenClient,
    store: CaseStore,
    *,
    team_id: str,
    channel_id: str,
    thread_ts: str,
    text: str,
    idempotency_key: str,
    requester: str | None,
    pasted_content: str | None = None,
    source_url: str | None = None,
    observed_at: str | None = None,
    prior_context: str | None = None,
    files: list[tuple[str, bytes, str]] | None = None,
    query_source: str | None = None,
    on_waiting=None,
) -> TurnResult:
    """Find-or-create the case for this thread and advance it by one turn.

    Concurrency is the caller's responsibility (:func:`try_begin_turn`): only one
    turn runs per thread at a time, so there is no case-version race here.

    - ``text`` is always the turn's ``query`` (never seeded as the case
      ``initial_message``, so it isn't recorded twice or bound by the 4000-char
      limit).
    - ``pasted_content`` is *this turn's* evidence (e.g. a shortcut's selected
      message) and is sent on **every** turn, new case or existing.
    - ``files`` are *this turn's* attachments (already-downloaded
      ``(name, bytes, content_type)`` tuples), forwarded as multipart evidence.
    - ``prior_context`` is the one-time catch-up (the prior thread discussion
      on an ``@mention``); it is merged into the evidence whenever provided.
      Callers pass it only while the thread is not yet **seeded**
      (``store.is_seeded``) — i.e. until a first turn actually lands — so a
      failed opening turn re-delivers it instead of silently losing it.
    - ``source_url`` (e.g. a permalink to the alert) is passed through for case
      provenance.
    - ``observed_at`` is when the pasted evidence was *observed* — for the
      shortcut, when the selected alert was posted, which is routinely hours
      before this turn. It travels as structured metadata, never as text
      prepended to ``pasted_content``: the engine must not be able to tell a
      Slack-forwarded alert from the same alert pasted into the Copilot.
    - ``idempotency_key`` names this logical turn (:func:`message_turn_key` of
      the message that asked for it, or :func:`shortcut_turn_key`) and
      ``on_waiting`` is the surface's "still working" notice; both go to :meth:`FaultMavenClient.submit_turn`,
      whose recovery loop holds the thread's gate for as long as it waits.
    - ``requester`` is the turn's opaque ordering key (:func:`requester_for`),
      for :meth:`FaultMavenClient.submit_turn`; None sends none. Required, as
      the key is, so a new surface cannot forget it silently.
    - ``query_source`` says who wrote ``text``
      (:data:`~faultmaven.client.QUERY_SOURCES`): ``generated`` for text this
      agent wrote (the shortcut's seed, the summons, a files-only message's
      query). None, a message the user typed, sends no field, which core
      reads as typed.
    """

    # ``team_id`` selects which FaultMaven service account owns this case and,
    # through that account's Team membership, who the case auto-shares to
    # (ADR-013 D3) — so it is passed on every call, not just used as a store key.
    case_id = store.get(team_id, channel_id, thread_ts)
    if case_id is None:
        try:
            case_id = fm.create_case(title=None, team_id=team_id)
        except Exception as exc:
            # A refusal has words of its own. Any other failure would read as
            # one of a turn, which may have been saved, and no turn was sent.
            refused = isinstance(
                exc, (FaultMavenCredentialError, FaultMavenWorkspaceUnlinkedError)
            ) or (isinstance(exc, FaultMavenAPIError) and exc.status_code < 500)
            if refused:
                raise
            raise CaseNotOpenedError(f"no case opened: {exc}") from exc
        # Map the thread immediately (unseeded) so the thread stays linked
        # even if this first submit fails: in-thread retries keep routing to
        # the case, and a timed-out-but-committed first turn stays reachable.
        # The seed isn't lost either — the row stays unseeded until a turn
        # lands, and callers re-fetch/re-send prior_context while unseeded.
        store.put(team_id, channel_id, thread_ts, case_id)
        logger.info("Opened case %s for thread %s", case_id, thread_ts)

    if prior_context:
        pasted_content = (
            f"{prior_context}\n\n{pasted_content}"
            if pasted_content
            else prior_context
        )
        # A replayed thread spans many messages and many times, so no single
        # instant describes the merged blob. Withhold rather than mis-stamp it:
        # unknown is honest, a precise-looking wrong answer is not.
        observed_at = None

    try:
        if pasted_content or source_url or files:
            result = fm.submit_turn(
                case_id,
                idempotency_key=idempotency_key,
                # A paste with no text (the data box) is a paste-only turn,
                # as the Copilot sends one: no query, rather than an empty one.
                query=text or None,
                pasted_content=pasted_content or None,
                source_url=source_url,
                observed_at=observed_at,
                files=files or None,
                input_type="paste" if pasted_content else None,
                query_source=query_source,
                team_id=team_id,
                requester=requester,
                on_waiting=on_waiting,
            )
        else:
            result = fm.submit_turn(
                case_id,
                idempotency_key=idempotency_key,
                query=text,
                query_source=query_source,
                team_id=team_id,
                requester=requester,
                on_waiting=on_waiting,
            )
    except CaseNotFoundError:
        # The case is gone server-side (deleted from the dashboard, a DB reset,
        # a restore that predates it) — tombstone the mapping so this thread
        # stops routing to a case that isn't there, while still remembering it
        # was ours, which is what lets the next reply get an explanation.
        unlink_stale_case(store, team_id, channel_id, thread_ts, case_id)
        raise
    except IdempotencyReplayUnavailableError:
        # The turn committed; only its reply is gone. The case has it, so the
        # thread is seeded exactly as if the reply had arrived: re-sending the
        # catch-up context next turn would hand the case its own history again.
        _mark_seeded(store, team_id, channel_id, thread_ts)
        raise

    _mark_seeded(store, team_id, channel_id, thread_ts)
    return result


def _mark_seeded(store: CaseStore, team_id: str, channel_id: str, thread_ts: str) -> None:
    """Record that the thread's case has a turn. Never raises.

    The turn is committed. A store-write failure here (a closed DB during a
    shutdown/drain race, a lock, a full disk) must NOT sink the reply and
    mislabel it a turn error — the only cost of a missed seed is that the
    one-time catch-up context is re-sent next turn.
    """

    try:
        store.mark_seeded(team_id, channel_id, thread_ts)
    except Exception as exc:  # noqa: BLE001 — never lose a committed turn to a store write
        logger.warning(
            "mark_seeded failed for thread %s (committed turn kept): %s",
            thread_ts, exc,
        )


def post_placeholder(
    client: WebClient, channel: str, thread_ts: str
) -> str | None:
    """Post the "Working…" placeholder and return its ``ts``.

    Returns ``None`` (with actionable logging) if the bot can't post — e.g. it
    isn't in the channel — so callers stop rather than crash. Posting this
    *before* any slow pre-work (like downloading attachments) is what keeps the
    feedback instant.
    """

    try:
        resp = client.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=WORKING_PLACEHOLDER
        )
    except SlackApiError as exc:
        error = exc.response.get("error", "")
        if error in ("not_in_channel", "channel_not_found"):
            logger.warning(
                "Cannot post in channel %s (%s) — is FaultMaven invited? "
                "Try /invite @FaultMaven",
                channel,
                error,
            )
        else:
            # Rate limits, restrictions, transient API failures — do NOT
            # misdiagnose these as a missing invite.
            logger.warning(
                "Placeholder post failed in channel %s (%s)", channel, error
            )
        return None
    except Exception as exc:  # noqa: BLE001 — transport failure: Slack is unreachable
        logger.warning(
            "Placeholder post failed in channel %s (transport: %s)", channel, exc
        )
        return None
    return resp["ts"]


def _context_note(text: str) -> dict:
    """A one-line agent note, set apart from the engine's reply as a context block."""

    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def _address(blocks: list[dict], user_id: str) -> None:
    """Prefix the reply's first section with an @mention of the addressed user."""

    for block in blocks:
        if block.get("type") == "section" and isinstance(block.get("text"), dict):
            block["text"]["text"] = f"<@{user_id}> {block['text']['text']}"
            return


def run_turn_and_post(
    client: WebClient,
    fm: FaultMavenClient,
    store: CaseStore,
    *,
    channel: str,
    thread_ts: str,
    team_id: str,
    text: str,
    idempotency_key: str,
    requester: str | None,
    pasted_content: str | None = None,
    source_url: str | None = None,
    observed_at: str | None = None,
    prior_context: str | None = None,
    files: list[tuple[str, bytes, str]] | None = None,
    placeholder_ts: str | None = None,
    mention_user: str | None = None,
    intro_note: str | None = None,
    empty_turn_fallback: tuple[str, str | None] | None = None,
    query_source: str | None = None,
) -> None:
    """Post a placeholder, run one turn, and update it in place.

    ``empty_turn_fallback``: when ``text`` is ``""`` (an EMPTY turn, which the
    backend answers with an orientation from contract 2.8.0) and the backend
    refuses it with HTTP 400 — a deployment older than that contract — the turn
    is re-sent once as this ``(query, query_source)`` instead (the caller's
    :data:`SUMMONS_QUERY`), so a mixed-version deployment gets the pre-2.8.0
    behaviour rather than an error.

    The caller holds the per-thread gate (:func:`try_begin_turn`), so no two turns
    overlap here. ``mention_user`` addresses the reply to the person whose message
    it answers (channels), and the first reply in a thread carries a one-time
    etiquette note about the one-at-a-time behavior (``intro_note`` overrides that
    note for surfaces with different etiquette, e.g. the plain DM). Every
    surface's first reply also carries :data:`DATA_CHANNEL_HINT`. "First reply"
    is the reply to the turn that OPENS the thread's case (no live case mapped
    when the turn began), the same reply that carries the case pointer: a
    continuing turn never repeats it, and a re-summoned thread whose case went
    missing gets it again with its new case.
    ``placeholder_ts`` reuses a placeholder a caller already posted (e.g. before a
    slow file download). ``idempotency_key`` is the turn's key
    (:func:`message_turn_key` or :func:`shortcut_turn_key`); while the client
    waits on a slow turn under it, the placeholder is updated once to
    :data:`STILL_WORKING_TEXT`. ``requester`` is the turn's opaque ordering
    key (:func:`requester_for`), passed to :func:`run_turn`, as is
    ``query_source`` (who wrote ``text``; None for a typed message).

    Failure discipline: "the turn failed" and "the turn succeeded but Slack
    wouldn't take the reply" are different failures. Only the former may advise
    a retry — after the backend committed the turn, a retry runs a duplicate
    turn against state the user never saw, so the post-side fallback degrades
    to plain text instead.
    """

    if placeholder_ts is None:
        placeholder_ts = post_placeholder(client, channel, thread_ts)
        if placeholder_ts is None:
            return

    def update(text_: str, blocks_: list[dict] | None = None) -> bool:
        """chat_update that reports failure instead of raising (never strands
        the placeholder by letting an exception skip later recovery)."""

        try:
            if blocks_ is None:
                client.chat_update(channel=channel, ts=placeholder_ts, text=text_)
            else:
                client.chat_update(
                    channel=channel, ts=placeholder_ts, text=text_, blocks=blocks_
                )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("chat_update failed in %s: %s", channel, exc)
            return False

    try:
        first_turn = store.get(team_id, channel, thread_ts) is None

        def _run(text_: str, query_source_: str | None):
            return run_turn(
                fm,
                store,
                team_id=team_id,
                channel_id=channel,
                thread_ts=thread_ts,
                text=text_,
                pasted_content=pasted_content,
                source_url=source_url,
                observed_at=observed_at,
                prior_context=prior_context,
                files=files,
                # The same key on the fallback re-send too: the backend refused
                # the first with a 400, so nothing committed under it.
                idempotency_key=idempotency_key,
                requester=requester,
                query_source=query_source_,
                on_waiting=lambda: update(STILL_WORKING_TEXT),
            )

        try:
            result = _run(text, query_source)
        except FaultMavenAPIError as exc:
            if text == "" and exc.status_code == 400 and empty_turn_fallback:
                logger.info(
                    "backend refused the empty turn (pre-2.8.0 contract) in %s; "
                    "re-sending the summons",
                    channel,
                )
                result = _run(*empty_turn_fallback)
            else:
                raise
    except Exception as exc:  # noqa: BLE001 — last line of defense for a bg turn
        logger.exception("turn failed in %s: %s", channel, exc)
        reply = turn_error_text(exc, channel)
        update(reply + _mention_hint(reply, exc, store, team_id, channel, thread_ts))
        return

    # The turn is committed backend-side; deliver_turn_result owns the
    # never-say-try-again degradation ladder from here.
    # Stamp the case pointer only on the opening reply (thread = case).
    opening_case_id = store.get(team_id, channel, thread_ts) if first_turn else None

    def decorate(blocks: list[dict]) -> None:
        if mention_user:
            _address(blocks, mention_user)
        if first_turn and (intro_note or mention_user):
            blocks.append(_context_note(intro_note or _INTRO_WARNING))
        if first_turn:
            # Owed once per case-opening reply on every surface that opens one
            # here (mention, DM summons, shortcut); a continuing turn, whose
            # thread already has a case, never repeats it.
            blocks.append(_context_note(DATA_CHANNEL_HINT))

    # The conversation has genuinely advanced now, so the previous turn's
    # choice buttons can come down.
    disable_previous_actions(client, store, team_id, channel, thread_ts)

    delivered_blocks = deliver_turn_result(
        update, result, case_id=opening_case_id, decorate=decorate
    )
    record_posted_turn(
        store, team_id, channel, thread_ts, placeholder_ts, delivered_blocks
    )
