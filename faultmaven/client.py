"""Synchronous client for FaultMaven's core investigation API.

The Slack agent is a thin translation layer: a Slack thread becomes a FaultMaven
*case*, each message becomes a *turn*, and the structured ``TurnResponse`` is
rendered back into Slack. This module owns that boundary.

Contract (verified on 2026-06-22 against what is now the
``faultmaven/modules/case/api/routes/`` package: ``create_case`` in ``cases.py``,
``submit_turn`` in ``conversation.py``):

* **Create a case** — ``POST /api/v1/cases`` with a JSON ``CaseCreateRequest``
  body. We pass only ``title`` (null → backend auto-titles ``Case-MMDD-N``); we
  do *not* seed ``initial_message`` — the user's text is delivered by the first
  *turn* instead, so it isn't recorded twice and isn't bound by the 4000-char
  ``initial_message`` limit. We also never pass the Slack ``thread_ts`` as
  ``session_id`` (the backend validates that against its session service); the
  thread→case mapping lives in :mod:`store`.
* **Submit a turn** — ``POST /api/v1/cases/{case_id}/turns`` as
  ``multipart/form-data``. At least one of ``query`` / ``files`` /
  ``pasted_content`` is required.

Auth is lazy and self-healing: the token is acquired on first use, re-acquired
once on a 401, and never fatal at startup — so the agent boots even when the
backend is briefly down. Three credential shapes are supported, in precedence
order:

1. **Refresh grant** (``FAULTMAVEN_REFRESH_TOKEN`` / persisted credential) — the
   cloud path (ADR-012 D10). Under ``AUTH_MODE=oauth`` dev-login 404s, so the
   agent holds a provisioned refresh token and mints its own access tokens. Each
   renewal *rotates* the refresh token, so the new one is persisted before it is
   relied on and renewals are single-flighted.
2. **Preset access token** (``FAULTMAVEN_API_TOKEN``) — a static bearer that
   cannot be renewed.
3. **Dev-login** (``FAULTMAVEN_DEV_LOGIN_USERNAME``) — local auth mode only.

Kept synchronous to match Bolt's synchronous listener model.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable

import httpx

logger = logging.getLogger(__name__)

# Renew an access token this many seconds before it actually expires, so a turn
# never starts with a token that dies mid-request.
_ACCESS_EXPIRY_SKEW_SECONDS = 60.0
# How often the keepalive thread wakes to consider sliding the refresh window.
_KEEPALIVE_INTERVAL_SECONDS = 3600.0
# Renew when the refresh credential is within this long of expiring. The window
# is sliding but not infinite: an agent idle past the server's
# JWT_REFRESH_TOKEN_EXPIRY (default 7 days) would otherwise wake up locked out,
# needing an operator. A quiet weekend must not cost a re-bootstrap.
_REFRESH_RENEW_MARGIN_SECONDS = 2 * 24 * 3600.0
# Fallback cadence when the refresh token's expiry can't be read.
_REFRESH_BLIND_RENEW_SECONDS = 24 * 3600.0
# How long past the request timeout ``close()`` waits for ONE credential's
# in-flight renewal. Named rather than inlined so the per-credential budget is
# testable without a five-second test.
_CLOSE_DRAIN_HEADROOM_SECONDS = 5.0


def _jwt_claims(token: str) -> dict[str, Any] | None:
    """A JWT's claims, or None if it isn't a decodable JWT.

    Decode only — no signature check, and none is wanted: this reads claims off
    a token we already hold, to decide *when* to renew it and to check that the
    backend minted it for the tenant we expect. The backend remains the only
    authority on whether it is valid. Hand-rolled rather than pulling in a JWT
    library for two claims.
    """

    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)  # restore base64url padding
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, binascii.Error):
        return None
    return claims if isinstance(claims, dict) else None


def _enterprise_claim(token: str) -> str:
    """The ``enterprise_id`` claim of a JWT — the ISOLATION claim — or ``""``.

    ``""`` for anything that is not a decodable JWT carrying a string claim, so
    every caller reads "this token names no tenant" from one place rather than
    inventing its own idea of an absent claim. Deliberately the isolation claim
    and not the billing one: under ADR-017 the organization claim is context,
    optional, and an account need not have one — reading it as a tenant is the
    mistake this rename exists to make impossible.
    """

    claims = _jwt_claims(token)
    value = claims.get("enterprise_id") if claims else None
    return value if isinstance(value, str) else ""


def _jwt_expiry(token: str) -> float | None:
    """The ``exp`` claim of a JWT as a POSIX timestamp, or None."""

    claims = _jwt_claims(token)
    exp = claims.get("exp") if claims else None
    return float(exp) if isinstance(exp, (int, float)) else None


def _monotonic_at(when: datetime | None) -> float:
    """A monotonic stamp corresponding to a wall-clock instant in the past.

    Credential ages are compared against ``time.monotonic()`` (immune to clock
    steps), but a credential loaded from storage knows only when it was written.
    Projecting that wall-clock age back onto the monotonic clock keeps a
    restored credential's age honest. A future or missing timestamp yields
    "now", which is the conservative direction — it renews sooner, never later.
    """

    if when is None:
        return time.monotonic()
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - when).total_seconds()
    return time.monotonic() - max(age, 0.0)


def _as_list(value: Any) -> list:
    """A list from a tolerated field, or ``[]`` — never ``list(scalar)`` (which
    would ``TypeError`` on schema drift past a committed-turn boundary)."""

    return list(value) if isinstance(value, list) else []


def _as_turn(value: Any) -> int | None:
    """A turn count from a tolerated field, or ``None``.

    Only a non-negative ``int`` is a turn count. ``bool`` is excluded although
    it subclasses ``int`` (``True`` is not turn 1); a string, a float or a
    negative is schema drift, and degrades to "no count" rather than reaching
    the rendered text.
    """

    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


# The backend's ``x-error-code`` marking a 409 as an optimistic-concurrency
# version conflict, as opposed to the terminal-case rejection (``CASE_TERMINAL``)
# that shares the status. Sent alongside x-expected-version / x-actual-version.
_VERSION_CONFLICT_CODE = "CASE_VERSION_CONFLICT"
# The label the core puts on every terminal-case 409 (contract 12.3.0,
# faultmaven#1908). It is the only signal: an unlabelled 409 is not a terminal
# case.
_CASE_TERMINAL_CODE = "CASE_TERMINAL"
# A delete of the case is running, and nothing of the turn ran (contract
# 14.14.0, faultmaven#2096). No ``Retry-After``: the case is gone once the
# delete succeeds.
_CASE_DELETE_IN_PROGRESS_CODE = "CASE_DELETE_IN_PROGRESS"
# 409: the case is archived and read-only for good (contract 19.9.0,
# faultmaven#3576). 503: it is being archived, and nothing ran (19.12.0).
_CASE_ARCHIVED_CODE = "CASE_ARCHIVED"
_CASE_ARCHIVE_IN_PROGRESS_CODE = "CASE_ARCHIVE_IN_PROGRESS"
# The case's own 404 (contract 15.0.0, faultmaven#2806): absent, deleted or
# unreadable. Only it means the case is gone; a 404 for anything else (inside
# the case, or a proxy's) is unlabelled, and must not unlink a live thread.
_CASE_NOT_FOUND_CODE = "CASE_NOT_FOUND"

# The turn receipt's answers (contract 12.2.0, faultmaven#1888). A turn sent with
# an ``Idempotency-Key`` commits a receipt with it, so a retry under the same key
# is answered with the committed turn instead of running it again.
#: 409: a request under this key is still running; retry after ``Retry-After``.
_TURN_IN_PROGRESS_CODE = "TURN_IN_PROGRESS"
#: 409: this key was already used for a DIFFERENT turn on this case.
_KEY_REUSE_CODE = "IDEMPOTENCY_KEY_REUSE"
#: 409: the turn committed, but its stored response no longer replays.
_REPLAY_UNAVAILABLE_CODE = "IDEMPOTENCY_REPLAY_UNAVAILABLE"
#: 504 from the app itself: the turn ran out of time and NOTHING committed. A
#: gateway's 502/504 carries no label and may front a turn that did commit.
_REQUEST_TIMEOUT_CODE = "REQUEST_TIMEOUT"
#: 504 from the app itself: a transient provider timeout. Like REQUEST_TIMEOUT it
#: commits nothing (contract 12.4.0); unlike it, it says "ask again" with a
#: ``Retry-After`` (30 s), so the loop honours that within its bound.
_LLM_TIMEOUT_CODE = "LLM_TIMEOUT"
#: 500 from the turn route: the turn may have committed (contract 15.1.0,
#: faultmaven#2813). Its COMMIT failed without the database saying it rolled
#: back, or answering it failed after the commit. A 500 with any other code
#: committed nothing; one with no code failed outside the route and says nothing.
_TURN_OUTCOME_UNKNOWN_CODE = "TURN_OUTCOME_UNKNOWN"
#: 429 from the turn route: the account's daily turn allowance is used up. Its
#: ``Retry-After`` is the seconds until the allowance resets (UTC midnight).
_TURN_CAP_CODE = "TENANT_TURN_CAP_EXCEEDED"
#: Set ``true`` on a 200 that replays a committed turn.
_REPLAYED_HEADER = "x-idempotency-replayed"

# --- Sizing the turn's timeouts from the backend (contract 12.4.0) -------------
#: The path that publishes ``limits.turnResponseBoundSeconds`` (public, no
#: auth). Typed as ``BackendCapabilities`` in ``api_generated``; read here
#: tolerantly, one field, so an unrelated change to the document cannot cost a
#: turn its sizing.
_CAPABILITIES_PATH = "/api/v1/meta/capabilities"
#: What the published bound leaves out and an attempt must still cover: the
#: network round trip, the case and receipt lookups before the API's deadline
#: starts, and the commit's actual duration (the bound is nominal).
TURN_NETWORK_MARGIN_SECONDS = 15.0
#: The recovery bound as a multiple of one attempt: the first attempt, a re-send
#: after a doubtful outcome, and one more for a re-send that waits out a
#: TURN_IN_PROGRESS claim or an LLM_TIMEOUT.
TURN_RECOVERY_ATTEMPTS = 3
#: When the backend publishes nothing usable: the numbers this client used
#: before the bound was published (the old defaults). A 150 s attempt covers
#: the API's default 120 s ceiling plus its 18.5 s after-ceiling work.
FALLBACK_ATTEMPT_SECONDS = 150.0
FALLBACK_RECOVERY_SECONDS = 660.0
#: The published bound moves when an operator switches the chat provider, so
#: it is re-read: a success is trusted this long, a failure only briefly (so a
#: backend without the field costs one cheap probe per interval, not per turn).
_TIMING_TTL_SECONDS = 300.0
_TIMING_RETRY_SECONDS = 30.0
#: The capabilities probe is a side request: it must not stall a turn.
_TIMING_PROBE_TIMEOUT_SECONDS = 5.0
#: A published bound must be finite and within this range, or it is treated as
#: unusable, not obeyed (NaN and infinity fail the comparison). The backend's
#: real range is about 48.5-618.5 s.
_TIMING_MIN_BOUND_SECONDS = 30.0
_TIMING_MAX_BOUND_SECONDS = 1200.0
#: Re-sends allowed after a labelled 504 (nothing committed), per message. Each
#: one is a fresh, charged run of the turn. REQUEST_TIMEOUT gets none: the same
#: input likely exhausts the ceiling again, which would spend a second
#: full-ceiling run and double the user's wait, so the user decides whether to
#: retry. LLM_TIMEOUT is transient and gets two, after its Retry-After.
_REQUEST_TIMEOUT_RESENDS = 0
_LLM_TIMEOUT_RESENDS = 2
#: Re-sends allowed after a 500 that may have committed the turn, per message:
#: ``TURN_OUTCOME_UNKNOWN`` (contract 15.1.0) or a 500 with no code, which failed
#: outside the route and says nothing about the turn. It is re-sent under its
#: key, where a committed turn is answered from its receipt. One that did
#: not commit runs again, charged, and a failure that repeats on every run is
#: not worth the user's wait to the bound: after these, the turn ends as the
#: unknown outcome it is. (While the database is down, a re-send is refused 503
#: before it runs, which does not count here.)
_SERVER_ERROR_RESENDS = 2

# How long to wait before re-polling a TURN_IN_PROGRESS key. ``Retry-After`` is
# the remaining TTL of the first request's claim, which is an UPPER bound: the
# claim outlives its turn by up to ~48.5 s of margin. So the clamp is a poll
# interval, not a schedule. Polling sooner is cheap (each poll is answered from
# the claim or the receipt, never by running the turn) and correct.
_IN_PROGRESS_POLL_MIN_SECONDS = 1.0
_IN_PROGRESS_POLL_MAX_SECONDS = 60.0
# Backoff before re-sending after an attempt whose outcome is unknown (a client
# timeout, a gateway 502/504, a dropped connection). Without it, a gateway that
# fails fast would be re-POSTed in a tight loop for the whole recovery bound.
_RECOVERY_BACKOFF_FIRST_SECONDS = 1.0
_RECOVERY_BACKOFF_MAX_SECONDS = 30.0
# Kept back from a wait that would run to the recovery bound, for one last ask:
# a turn that committed during the wait is then answered by its replay instead
# of reported as unknown. A replay or a claim's answer needs only the case and
# receipt lookups and the round trip.
_LAST_ASK_SECONDS = 10.0


def _next_backoff(seconds: float) -> float:
    """The wait after ``seconds``: doubled, up to the cap."""

    return min(seconds * 2, _RECOVERY_BACKOFF_MAX_SECONDS)


def _in_progress_poll_seconds(retry_after: int | None) -> float:
    """How long to wait on a TURN_IN_PROGRESS before asking again.

    ``Retry-After`` clamped to the poll interval. Absent or unreadable, the
    shortest poll: asking early costs one cheap 409, waiting too long costs the
    user the wait.
    """

    if retry_after is None:
        return _IN_PROGRESS_POLL_MIN_SECONDS
    return float(
        min(max(retry_after, _IN_PROGRESS_POLL_MIN_SECONDS), _IN_PROGRESS_POLL_MAX_SECONDS)
    )


def _resend_wait(retry_after: int | None, backoff: float) -> tuple[float, float]:
    """The wait before a re-send the backend paced, and the backoff after it.

    The backend's ``Retry-After`` clamped to a poll interval when it sent one
    (the backoff is left as it was); otherwise the backoff, which then doubles.
    """

    if retry_after is None:
        return backoff, _next_backoff(backoff)
    return _in_progress_poll_seconds(retry_after), backoff


def _notify_waiting(on_waiting: Callable[[], None]) -> None:
    """Run a surface's "still working" callback. Never raises: it is cosmetic,
    and the turn it reports on is still in flight."""

    try:
        on_waiting()
    except Exception as exc:  # noqa: BLE001 — a notice must never cost the turn
        logger.warning("could not show the still-working notice: %s", exc)


class FaultMavenError(Exception):
    """Raised when the FaultMaven API cannot service a request."""


class FaultMavenAPIError(FaultMavenError):
    """An HTTP error response from the backend, with its status and detail.

    ``detail`` carries the backend's (truncated) error body — the Pydantic
    ``detail`` explaining *why* — so callers can log it and show a 4xx-specific
    message instead of a generic "try again" that would just reproduce the
    same rejection.

    ``code`` is the response's ``x-error-code``, or ``None`` when it had none.
    A coded response is the app's own answer; an uncoded 5xx may be a proxy's.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        detail: str = "",
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail
        self.code = code


class FaultMavenRateLimitError(FaultMavenAPIError):
    """The backend refused this request as backpressure (429).

    Distinguished from a generic 4xx because the advice is the opposite one: a
    429 reproduces on an *immediate* retry and succeeds on a later one, so
    "re-sending the same input won't help" is false and "try again" with no
    interval is useless — the wait is the only actionable part.

    ``retry_after`` is that wait in seconds, or ``None`` when the backend did
    not say. It is read from the ``Retry-After`` header first: that is the
    protocol-level value the limiter computes per caller, and it is present on
    every 429 the protection middleware sends, including the ones whose body is
    not JSON at all. The body's ``retry_after`` mirrors it and is the fallback.

    The distinction is not cosmetic. The per-account limits have
    very different windows — a per-minute one refuses for ~60s, an hourly one
    for up to an hour — so a fixed "try again in a minute" would be a false
    promise on exactly the refusal a user is most likely to hit twice.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 429,
        detail: str = "",
        retry_after: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, detail=detail, code=code)
        self.retry_after = retry_after


class TurnCapExceededError(FaultMavenRateLimitError):
    """The account has used its daily turn allowance (429
    ``TENANT_TURN_CAP_EXCEEDED``, ADR-016 D5.3).

    A 429, but not backpressure: it means "come back tomorrow", not "slow
    down". ``detail`` is the backend's message for the person who sent the turn
    (the limit, and when it resets, in UTC); ``retry_after`` is the seconds
    until it resets, often hours.
    """


class CaseNotFoundError(FaultMavenAPIError):
    """The case behind a thread no longer exists server-side (404).

    Distinguished so callers can evict the stale thread→case mapping — without
    that, every retry the generic error message suggests routes straight back
    to the same dead case_id and the thread is stuck forever.
    """


class CaseTerminalError(FaultMavenAPIError):
    """The case is terminal (``resolved``/``closed``) and refused this turn (409).

    A terminal case is read-only but still *online* (ADR-005's two axes: the
    workflow axis is done, the data tier is unchanged), so the backend still
    answers text-only questions about it — it rejects only evidence, state
    transitions, and file reclassification. Distinguished so a thread whose
    investigation has concluded gets an explanation of what it can still do,
    rather than a raw ``HTTP 409`` and "re-sending won't help", which reads as a
    malfunction when it is the case working as designed.

    NOT raised for the other 409 on this endpoint — an optimistic-concurrency
    version conflict, which is transient and genuinely worth retrying. See
    :data:`_VERSION_CONFLICT_CODE`.
    """


class CaseDeleteInProgressError(FaultMavenAPIError):
    """A delete of the case is running and refused this turn (409
    ``CASE_DELETE_IN_PROGRESS``, contract 14.14.0).

    Nothing of the turn ran. Distinguished so the thread is told the case is
    being deleted, not handed the generic "re-sending won't help", nor, during
    a drain, a "resend in a minute" for a case about to be gone. The thread is
    not unlinked: the delete can still fail and keep the case.
    """


class CaseArchivedError(FaultMavenAPIError):
    """The case is archived and refused this turn (409 ``CASE_ARCHIVED``).

    Nothing ran, and no retry succeeds. ``case_id`` names the case whose record
    the thread is pointed to. The thread is not unlinked: an operator can undo
    the archiving, and the thread then goes on with the same case.
    """

    def __init__(self, message: str, *, case_id: str, detail: str = "") -> None:
        super().__init__(
            message, status_code=409, detail=detail, code=_CASE_ARCHIVED_CODE
        )
        self.case_id = case_id


class CaseArchiveInProgressError(FaultMavenAPIError):
    """The case is being archived and refused this turn (503
    ``CASE_ARCHIVE_IN_PROGRESS``). Nothing ran and nothing was saved; a later
    message goes on, or finds the case archived."""


class CaseVersionConflictError(FaultMavenAPIError):
    """Another writer advanced the case mid-turn (409, OCC).

    The backend deliberately does not silently retry — an LLM turn is expensive
    and non-idempotent — so it surfaces the conflict for the client to decide.
    For us the turn did NOT commit, so unlike every other 409 a re-send is the
    correct advice.
    """


class IdempotencyKeyReuseError(FaultMavenAPIError):
    """The turn's ``Idempotency-Key`` was already used for a different turn (409).

    Only reachable through a bug of ours: every key is derived from one Slack
    message, button click or shortcut invocation, and re-sent only with the
    bytes it was first sent with. Typed so it is not mistaken for a terminal
    case (a labelled 409) and so nobody is told to re-send it.
    """


class IdempotencyReplayUnavailableError(FaultMavenAPIError):
    """The turn COMMITTED, but its stored reply can no longer be replayed (409).

    A deploy changed the response schema between the commit and the retry. The
    case has the turn; only the reply text is lost. Running it again is the one
    wrong answer, so callers record the turn as landed and say so.
    """


class FaultMavenCredentialError(FaultMavenError):
    """The refresh credential is dead; only an operator can restore service.

    Raised when the backend rejects the refresh token outright (expired past the
    sliding window, or revoked because a rotation was lost). Retrying cannot
    help — recovery is re-running the backend provisioning step and giving the
    agent the new token. Distinguished from a transient auth failure so that
    shows up in the logs as an operator action, not as noise.
    """


class _CredentialRejected(FaultMavenCredentialError):
    """The backend itself rejected the refresh token.

    Internal to the client: it separates "this credential is not accepted"
    (where trying a freshly provisioned seed can help) from every other
    credential failure, such as being unable to persist a rotation (where a
    retry would hit the same broken storage and consume the seed for nothing).
    Callers only ever see :class:`FaultMavenCredentialError`.
    """


class BindStage(Enum):
    """How far a failed bind got in FaultMaven, which the page's footer reports."""

    #: FaultMaven changed nothing: the bind was refused or never sent.
    BEFORE_BIND = "before_bind"
    #: FaultMaven created the workspace; the agent failed after it answered.
    AFTER_BIND = "after_bind"
    #: Either could be true: sent with no answer, a server error, or an answer
    #: that is not the route's own.
    UNKNOWN = "unknown"

    def footer(self, *, retryable: bool) -> str:
        """The page's footer for a failure at this stage.

        After the bind, the one failure a re-run recovers is a credential the
        agent could not store: a re-run issues a fresh one.
        """

        if self is BindStage.UNKNOWN:
            return (
                "FaultMaven may or may not have connected the workspace. "
                "Re-running the installation is safe: it either finishes the "
                "connection or says what is in the way."
            )
        if self is BindStage.AFTER_BIND:
            if retryable:
                return (
                    "The workspace was created in FaultMaven. Once the agent can "
                    "store credentials again, re-run the installation: it issues "
                    "a fresh credential."
                )
            return (
                "The workspace was created in FaultMaven, so re-running the "
                "installation will not fix this."
            )
        if retryable:
            return "Nothing was changed in FaultMaven. Re-run the installation to try again."
        return (
            "Nothing was changed in FaultMaven. Re-running the installation won't "
            "change this until it's fixed."
        )


_ASK_FOR_LOGS = "Ask a FaultMaven administrator to check the server logs for the reason."
_UNAVAILABLE = (
    "FaultMaven is unavailable right now. Try again in a few minutes; if it "
    "keeps failing, ask your FaultMaven administrator."
)


class BindFailureReason(Enum):
    """Why a bind failed: the one table of its stage, whether a re-run can help,
    and what the admin is told. The page shows only this, never a status or
    backend text."""

    UNREACHABLE = (
        BindStage.BEFORE_BIND,
        True,
        "FaultMaven could not be reached. Try again in a few minutes; if it keeps "
        "failing, ask your FaultMaven administrator to check that FaultMaven is up.",
    )
    SIGN_IN_REFUSED = (
        BindStage.BEFORE_BIND,
        True,
        "FaultMaven did not accept the sign-in for this connection. Re-run the "
        "installation to sign in again.",
    )
    UNAVAILABLE = (BindStage.BEFORE_BIND, True, _UNAVAILABLE)
    #: A 503 from the bind POST with no published code: a gateway can answer
    #: it after it forwarded the request, so the bind may have been written.
    UNAVAILABLE_AT_BIND = (BindStage.UNKNOWN, True, _UNAVAILABLE)
    NOT_SET_UP = (
        BindStage.BEFORE_BIND,
        False,
        "This FaultMaven deployment is not set up to connect Slack workspaces yet. "
        "Ask your FaultMaven administrator to finish its setup.",
    )
    FORBIDDEN = (
        BindStage.BEFORE_BIND,
        False,
        f"FaultMaven refused to let your account connect this workspace. {_ASK_FOR_LOGS}",
    )
    BOUND_UNDER_OTHER_NAME = (
        BindStage.BEFORE_BIND,
        False,
        "This Slack workspace is already connected to one of your FaultMaven teams, "
        "under a different name. Rename that team to match, or disconnect it, then "
        "re-run the installation.",
    )
    BOUND_TO_TEAM_NOT_ADMINISTERED = (
        BindStage.BEFORE_BIND,
        False,
        "This Slack workspace is already connected to a FaultMaven team you don't "
        "administer. Ask that team's administrator to change it.",
    )
    NAME_TAKEN = (
        BindStage.BEFORE_BIND,
        False,
        "FaultMaven already has a team or account with the name this workspace "
        "needs. Ask a FaultMaven administrator to free the name.",
    )
    #: Neutral on purpose: FaultMaven does not confirm another tenant holds it.
    NOT_BINDABLE_HERE = (
        BindStage.BEFORE_BIND,
        False,
        f"This workspace can't be connected here. {_ASK_FOR_LOGS}",
    )
    OTHER_REFUSAL = (
        BindStage.BEFORE_BIND,
        False,
        f"FaultMaven could not connect this workspace. {_ASK_FOR_LOGS}",
    )
    INTERRUPTED = (
        BindStage.UNKNOWN,
        True,
        "The connection to FaultMaven was interrupted before it finished.",
    )
    SERVER_ERROR = (
        BindStage.UNKNOWN,
        True,
        "FaultMaven hit an error while connecting this workspace.",
    )
    CREDENTIAL_NOT_STORED = (
        BindStage.AFTER_BIND,
        True,
        "This workspace was connected in FaultMaven, but the agent could not store "
        "its credential, so it can't be used yet.",
    )
    RESPONSE_UNUSABLE = (
        BindStage.AFTER_BIND,
        False,
        "This workspace was connected in FaultMaven, but the agent could not keep "
        "its credential, so it can't be used yet. Ask a FaultMaven administrator "
        "to re-issue the workspace credential.",
    )
    #: An answer that is not the route's own (a redirect, or a 2xx no route
    #: would send), or an exception other than a bind failure.
    UNEXPLAINED = (
        BindStage.UNKNOWN,
        True,
        "Something went wrong finishing the connection to FaultMaven.",
    )

    def __init__(self, stage: BindStage, retryable: bool, message: str) -> None:
        self.stage = stage
        self.retryable = retryable
        self.message = message

    @property
    def footer(self) -> str:
        return self.stage.footer(retryable=self.retryable)


#: The bind route's published ``x-error-code`` values, each at its status. A
#: code missing here, or none, falls to its status's row, which makes no
#: specific claim: such a response may not have come from the route at all.
_BIND_ERROR_CODES: dict[tuple[int, str], BindFailureReason] = {
    (403, "INSTALLER_NOT_IN_ENTERPRISE"): BindFailureReason.FORBIDDEN,
    # The Cloud API did not accept this agent's assertion (faultmaven-cloud#83).
    # Not FORBIDDEN, whose text blames the admin's account.
    (403, "SLACK_WORKSPACE_NOT_PROVEN"): BindFailureReason.OTHER_REFUSAL,
    (409, "WORKSPACE_BOUND_UNDER_OTHER_TEAM_NAME"): BindFailureReason.BOUND_UNDER_OTHER_NAME,
    (409, "NOT_ADMIN_OF_BOUND_TEAM"): BindFailureReason.BOUND_TO_TEAM_NOT_ADMINISTERED,
    (409, "TEAM_NAME_TAKEN"): BindFailureReason.NAME_TAKEN,
    (409, "WORKSPACE_NOT_BINDABLE_HERE"): BindFailureReason.NOT_BINDABLE_HERE,
    (500, "CREDENTIAL_NOT_MINTED"): BindFailureReason.SERVER_ERROR,
    (500, "TEAM_MEMBERSHIP_NOT_WRITTEN"): BindFailureReason.SERVER_ERROR,
    (500, "BIND_AUDIT_NOT_WRITTEN"): BindFailureReason.SERVER_ERROR,
    (500, "BIND_FAILED"): BindFailureReason.SERVER_ERROR,
    (503, "MULTI_TENANCY_NOT_ENABLED"): BindFailureReason.NOT_SET_UP,
    (503, "USER_STORE_NOT_CONFIGURED"): BindFailureReason.NOT_SET_UP,
    (503, "OAUTH_NOT_CONFIGURED"): BindFailureReason.NOT_SET_UP,
    (503, "SLACK_BIND_NOT_CONFIGURED"): BindFailureReason.NOT_SET_UP,
}


#: The transport failures that prove the request never reached FaultMaven.
_NEVER_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.UnsupportedProtocol,
    httpx.ProxyError,
)


def _bind_refusal(status: int, code: str | None) -> BindFailureReason:
    """The reason for a bind POST's error status, from its code where known."""

    known = _BIND_ERROR_CODES.get((status, code or ""))
    if known is not None:
        return known
    if status == 403:
        return BindFailureReason.FORBIDDEN
    if status == 503:
        return BindFailureReason.UNAVAILABLE_AT_BIND
    if status == 429:
        return BindFailureReason.UNAVAILABLE
    if status >= 500:
        # The bind may have been written before the error: a gateway's 502 or
        # 504 says nothing of what happened behind it.
        return BindFailureReason.SERVER_ERROR
    return BindFailureReason.OTHER_REFUSAL


class WorkspaceBindError(FaultMavenError):
    """The workspace could not be bound to a FaultMaven Team.

    ``reason`` is declared by the raise site, never inferred from a status or a
    message: the page's advice and footer come from it alone, and ``retryable``
    is the reason's. ``str()`` is the full message, for the log only: it may
    carry backend or library text.

    ``issued`` is the ``(access, refresh)`` a refused code exchange parsed, for
    ``complete_bind`` to revoke; it clears them once read. It is kept out of
    ``args``, so neither ``str()`` nor ``repr()`` shows it.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: BindFailureReason,
        status_code: int = 0,
        issued: tuple[str, str] = ("", ""),
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code
        self.issued = issued

    @property
    def retryable(self) -> bool:
        return self.reason.retryable


@dataclass(frozen=True, slots=True)
class WorkspaceBinding:
    """What the server created for a workspace, as the agent needs it."""

    slack_team_id: str
    #: The FaultMaven enterprise the workspace was admitted to — the isolation
    #: boundary (ADR-017 D6), read off the issued credential's own claim.
    fm_enterprise_id: str
    team_id: str
    team_name: str
    service_account_username: str
    refresh_token: str = field(repr=False)
    account_created: bool = False
    team_created: bool = False


class FaultMavenWorkspaceUnlinkedError(FaultMavenError):
    """This Slack workspace has no FaultMaven credential bound to it.

    Under a multi-tenant (cloud) backend this is a **refusal, not a fallback**.
    A workspace's cases are owned by *its* ``slack`` service account, and the
    enterprise those cases land in is whatever that account's tokens claim
    (ADR-017 D6). So answering an unbound workspace on the process-wide default
    credential would not degrade gracefully — it would file one customer's
    incident inside whatever enterprise that credential happens to act for.
    Refusing is the only safe direction; the fix is to bind the workspace.

    The process-wide default credential stays legitimate where there is exactly
    one tenant to be wrong about: Socket Mode and self-hosted deployments.
    """


class FaultMavenTimeoutError(FaultMavenError):
    """The turn ended without an answer: usually the client gave up waiting and
    the backend may still complete it.

    Raised only for a genuine unknown outcome: a client-side timeout, a dropped
    connection, an unlabelled gateway 502/504, a ``TURN_OUTCOME_UNKNOWN`` or
    uncoded 500 (contract 15.1.0) or a claim still held. A labelled 504 commits nothing (contract 12.4.0) and is
    :class:`FaultMavenNothingCommittedError` instead.

    Distinguished so the user-facing message can warn against blind re-sends
    (a resent message runs a duplicate turn against state the user never saw).

    From :meth:`FaultMavenClient.submit_turn` it means the recovery loop has
    already re-sent the turn under its own key for as long as it was allowed
    to, so "the agent gave up" is final for this message: a re-send is a NEW
    message, a new key, and a second turn if the first one committed.

    ``turn_cap`` is set when the loop gave up because a re-send met the daily
    turn cap until past its bound: the outcome is still unknown, and a new
    message cannot run until the cap resets either.

    ``server_error`` is set when the last unknown outcome was the backend's own
    500 rather than a wait that ran out: the client did not stop waiting, the
    backend failed in a way that may have committed the turn.
    """

    def __init__(
        self,
        message: str,
        *,
        turn_cap: TurnCapExceededError | None = None,
        server_error: bool = False,
    ) -> None:
        super().__init__(message)
        self.turn_cap = turn_cap
        self.server_error = server_error


class FaultMavenNothingCommittedError(FaultMavenError):
    """The backend answered a labelled 504 (contract 12.4.0): it ran the turn and
    COMMITTED NOTHING, so the user may simply try again (a new message, a new key).

    Raised once the re-sends allowed for it are spent, or would not fit in the
    recovery bound. ``kind`` says which: ``"request_timeout"`` (the turn used its
    whole ceiling on this input, so the same request may time out again),
    ``"llm_timeout"`` (a transient provider timeout) or ``"coded_504"`` (a 504
    label this client does not model; the contract says no 504 commits).
    """

    def __init__(self, message: str, *, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


def _unknown_outcome(message: str, cause: BaseException) -> FaultMavenTimeoutError:
    """The "may have committed" error for an attempt, chained to its cause."""

    error = FaultMavenTimeoutError(message)
    error.__cause__ = cause
    return error


#: While a turn is being recovered, the answers that settle it. Each says
#: something about the turn itself — it is this one (a reused key), it
#: committed (an unreplayable receipt), the case refuses it (terminal, gone,
#: being deleted, archived), or nothing of it committed (a second version conflict) — or
#: that no attempt can be made at all (a refused credential, raised before this
#: is consulted). A delete's refusal settles it because a committed turn's key
#: is replayed before the case's lease is taken, and a running attempt holds
#: that lease, so no delete can start under it, and a delete already running
#: refuses the attempt at the attempt's own tombstone read. Three of core's
#: accepted residuals let a delete and a running attempt overlap: a turn whose
#: lease write or tombstone read failed runs unguarded, a holder stalled past
#: the lease TTL loses its lease, and a member lost from Redis is missing until
#: the holder's next successful renewal (10 s). Under any of them the refusal
#: of a re-send is reported as definitive although attempt 1 may still commit.
#: An archived case answers ahead of the replay, but it had no user turn for 90
#: days, so no attempt being recovered can have committed to it.
_DEFINITIVE_WHILE_RECOVERING = (
    IdempotencyKeyReuseError,
    IdempotencyReplayUnavailableError,
    CaseTerminalError,
    CaseDeleteInProgressError,
    CaseArchivedError,
    CaseNotFoundError,
    CaseVersionConflictError,
)


def _is_definitive(error: FaultMavenError) -> bool:
    """Does ``error`` end a recovery, rather than leave the turn unknown?"""

    if isinstance(error, _DEFINITIVE_WHILE_RECOVERING):
        return True
    return isinstance(error, FaultMavenAPIError) and error.status_code == 401


@dataclass(slots=True)
class TurnResult:
    """Normalized turn response, ready to render into Block Kit.

    Only fields the backend's ``TurnResponse`` actually provides are modeled
    here. (Hypotheses and confidence are *not* part of the turn response — they
    live on the case and surface via the P2 reasoning timeline — so they are
    deliberately absent rather than parsed as perpetually dead ``None``s.)
    """

    agent_response: str
    case_state: str | None = None
    #: The MESSAGE clock: every persisted exchange advances it, out-of-band
    #: asides included (small talk, trivia, questions about FaultMaven itself).
    #: Use it to ADDRESS a turn; prefer ``investigation_turn`` to DISPLAY one.
    turn_number: int | None = None
    #: How many of the case's turns so far were investigation work: an aside
    #: advances ``turn_number`` and leaves this alone. ``None`` when the server
    #: predates the field, and a display then falls back to ``turn_number``.
    investigation_turn: int | None = None
    progress_made: bool = False
    milestones_completed: list[str] = field(default_factory=list)
    suggested_actions: list[dict[str, Any]] = field(default_factory=list)
    #: The runbook sections the reply cites (contract 19.13.2), checked against
    #: this agent's own account. The reply's text does not name them.
    sources: list[dict[str, Any]] = field(default_factory=list)
    # Engine-derived assurance grade behind the case's identified cause
    # (no_root | mechanistic | confirmed). Present whenever a cause has been
    # stated. The narration in ``agent_response`` may voice that cause with
    # more certainty than it holds; this is the #572/INV-28 read-time label the
    # renderer places beside it so Slack never forwards the claim bare.
    cause_assurance: str | None = None
    cause_overclaim: bool | None = None
    #: True when the backend answered from the turn receipt
    #: (``X-Idempotency-Replayed: true``): the turn committed on an earlier
    #: attempt whose reply never arrived, and this is that turn.
    replayed: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Credential:
    """One principal's credential, and the access token it is currently good for.

    A hosted deployment holds one of these **per Slack workspace**: ADR-017 D6
    anchors a workspace to the installer's FaultMaven enterprise and makes it a
    team inside it, and the agent authenticates as that workspace's ``slack``
    service account so its cases are owned there and auto-share to that team.

    Only the *credential* is per-workspace. The HTTP connection pool and the
    keepalive scheduler are shared, because neither is tenanted — giving every
    workspace its own client would multiply threads and pools by the number of
    installs, and would need an eviction policy whose every eviction races the
    rotation below.

    Both locks are per-credential, preserving the disciplines the single-client
    version established while letting two *different* workspaces renew in
    parallel:

    * ``renew_lock`` is held ACROSS the refresh exchange. Presenting a refresh
      token consumes it, so two concurrent renewals of the SAME credential would
      each revoke the other's and lock this workspace out. It also owns
      ``refresh_token`` and ``unpersisted``: both change only under it, and
      every write of a rotated token to the store happens under it, so an
      older token's write can never land after a newer rotation's.
    * ``token_lock`` guards only the read-modify-write of the cached access
      token, so a racing thread can never observe a transiently blank bearer.
    """

    #: The Slack workspace (Bolt's ``team_id``) this credential authenticates
    #: as. ``""`` is the process-wide default: Socket Mode, self-hosted, and any
    #: deployment that has not bound per-workspace credentials.
    key: str = ""
    refresh_token: str = ""
    #: The configured one-time seed, kept for the documented lockout recovery —
    #: an operator who re-runs provisioning and restarts must not be defeated by
    #: the dead token still sitting in the store. See :meth:`_renew`.
    bootstrap_refresh_token: str = ""
    token: str = ""
    token_is_preset: bool = False
    dev_login_username: str = ""
    #: The FaultMaven **enterprise** this credential is expected to act within,
    #: recorded when the workspace was bound. A token says which tenant it acts
    #: for, but not which one this workspace was bound to — this is the one
    #: place that can. See :meth:`FaultMavenClient._assert_expected_enterprise`.
    #:
    #: Empty ONLY on the process-wide default principal, which has no binding
    #: (``key`` is empty there too). On a workspace credential it is always the
    #: bound enterprise: the store refuses to write a row without one, and the
    #: assertion refuses the credential outright rather than trusting it.
    fm_enterprise_id: str = ""
    access_expires_at: float = 0.0
    #: When the credential we hold was obtained, for the keepalive's fallback
    #: cadence when a token's expiry can't be read.
    obtained_at: float = field(default_factory=time.monotonic)
    #: True when the live credential is newer than what is stored (a write
    #: failed). The keepalive retries the write, so a transient volume problem
    #: heals instead of becoming a restart-time lockout.
    unpersisted: bool = False
    renew_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    token_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def label(self) -> str:
        """How this credential is named in an operator-facing log line."""

        return f"workspace {self.key}" if self.key else "the default credential"


#: The turn header naming who asked (contract 15.6.0): an opaque per-person
#: ordering key (``listeners._turn.requester_for``). Core trusts it only from a
#: Slack service account and orders that account's own worker jobs by it.
REQUESTER_HEADER = "X-FaultMaven-Requester"

#: Who wrote a turn's ``query`` (contract 15.18.0, FaultMaven/faultmaven#2717),
#: sent as the ``query_source`` form field: ``typed`` by the user, ``chosen``
#: from a button the engine offered, or ``generated`` by this agent. Core
#: searches only a typed query for system output to offer back as data; absent
#: means typed. A core older than 15.18.0 ignores the unknown form field.
QUERY_SOURCES = frozenset({"typed", "chosen", "generated"})


class FaultMavenClient:
    """Sync facade over the FaultMaven core API."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str = "",
        dev_login_username: str = "",
        timeout: float = FALLBACK_ATTEMPT_SECONDS,
        turn_recovery_seconds: float = FALLBACK_RECOVERY_SECONDS,
        derive_attempt_timeout: bool = False,
        derive_recovery_seconds: bool = False,
        refresh_token: str = "",
        credential_store: Any = None,
        oauth_client_id: str = "faultmaven-slack-agent",
        workspace_credentials: Any = None,
        require_workspace_binding: bool = False,
    ) -> None:
        # --- refresh-grant credential (ADR-012 D10) ---------------------------
        # The persisted credential wins over the configured one: rotation makes
        # the configured value a one-time seed that is revoked the moment it is
        # first used, so after the first renewal only the store is current.
        # ``bootstrap_refresh_token`` is kept so that an operator who re-runs
        # provisioning (the documented lockout recovery) and restarts the agent
        # is not defeated by the dead token still sitting in the store — see
        # :meth:`_renew`.
        self._credential_store = credential_store
        stored = credential_store.get() if credential_store is not None else None
        self._oauth_client_id = oauth_client_id
        self._keepalive_stop = threading.Event()
        self._keepalive: threading.Thread | None = None

        default_refresh = stored or refresh_token
        if default_refresh and credential_store is not None and not stored:
            # Seed the store from config on first boot, so the next restart
            # reads the rotated credential rather than the revoked seed.
            credential_store.put(default_refresh)

        # The process-wide default principal. In Socket Mode and self-hosted
        # deployments it is the only one; in a hosted multi-workspace deployment
        # it is the pre-binding fallback, and ``require_workspace_binding``
        # withdraws even that (see :class:`FaultMavenWorkspaceUnlinkedError`).
        self._default = _Credential(
            key="",
            refresh_token=default_refresh,
            bootstrap_refresh_token=refresh_token,
            # A preset token can't be re-acquired: never wipe it on a 401 (a
            # transient auth blip would otherwise discard it and every later
            # request would fail into a misleading dev-login error). Under the
            # refresh grant the access token IS re-acquirable, so it is not
            # preset.
            token="" if default_refresh else token,
            token_is_preset=bool(token) and not default_refresh,
            dev_login_username=dev_login_username,
        )

        # --- per-workspace credentials (ADR-013 D3) --------------------------
        # ``workspace_credentials`` is the durable binding store; ``_workspaces``
        # is only its in-process cache, so a credential's rotation state (and
        # its renew lock) has one home per process. Guarded because turns for
        # different workspaces land on different threads.
        self._workspace_credentials = workspace_credentials
        self._require_workspace_binding = require_workspace_binding
        self._workspaces: dict[str, _Credential] = {}
        self._workspaces_lock = threading.Lock()
        # Workspaces already warned about falling back to the default principal,
        # so a busy unbound workspace says it once rather than once per turn.
        self._warned_unbound: set[str] = set()

        # ``timeout`` serves every request that is not a turn (renewals,
        # create_case), and is the per-attempt cap for a turn unless
        # ``derive_attempt_timeout`` sizes it from the backend's published bound
        # (see :meth:`turn_timing`); then it is the fallback.
        self._timeout = timeout
        # The whole wait for ONE turn, every attempt included (see
        # :meth:`submit_turn`). Likewise the fallback under
        # ``derive_recovery_seconds``.
        self._turn_recovery_seconds = turn_recovery_seconds
        self._derive_attempt = derive_attempt_timeout
        self._derive_recovery = derive_recovery_seconds
        # The cache behind :meth:`turn_timing`, in two parts. ``_bound`` is the
        # last published bound read successfully (None until one is), and a
        # failed read never clears it: a probe failure is no news about the
        # bound, and the fallback can sit below the live one (150 s against
        # Cloud's 258.5 s), so every long turn would time out and be re-sent.
        # ``_timing`` is (did the last read succeed, when it was made on
        # ``_clock``), which picks the re-read interval. ``_longest_attempt`` is
        # the largest attempt timeout handed out, which is what a shutdown
        # drain must outlast.
        self._bound: float | None = None
        self._timing: tuple[bool, float] | None = None
        self._timing_lock = threading.Lock()
        self._longest_attempt = timeout
        self._http = httpx.Client(base_url=base_url, timeout=timeout)
        # Set at shutdown: a turn in its recovery loop stops re-sending at the
        # next attempt boundary, and a wait between attempts ends at once.
        self._stopping = threading.Event()
        # The recovery loop's clock and its interruptible sleep. Attributes so a
        # test can drive the loop on a fake clock instead of wall time.
        self._clock = time.monotonic
        self._wait = self._stopping.wait

    # -- lifecycle ----------------------------------------------------------
    def startup(self) -> None:
        """Best-effort token bootstrap — never fatal.

        If a token can't be obtained now (backend down, or not in local auth
        mode), we log and move on; the first turn re-attempts lazily. Runs on a
        background daemon (see web.py), so it must swallow EVERYTHING: e.g. if
        shutdown closes the shared httpx client mid-login the request raises a
        bare ``RuntimeError`` (not a FaultMavenError), which would otherwise
        surface as an uncaught traceback in the daemon.
        """

        # Per-workspace credentials are refresh-grant by construction, so a
        # hosted deployment needs the keepalive even when the default principal
        # is a dev-login or has no credential at all.
        if self._default.refresh_token or self._workspace_credentials is not None:
            self._start_keepalive()
        if self._default.token:
            return
        if (
            self._workspace_credentials is not None
            and not self._default.refresh_token
            and not self._default.dev_login_username
        ):
            # Hosted, per-workspace-only: there is no default principal to
            # bootstrap, and that is the intended posture — not a failure.
            # Conditioned on the workspace store: WITHOUT it, no credential at
            # all is a misconfiguration, and swallowing it here would boot the
            # process silently and surface the problem as a generic error in
            # front of the first user.
            return
        try:
            self._ensure_token()
            logger.info(
                "Bootstrapped FaultMaven token via %s",
                "refresh grant" if self._default.refresh_token else "dev-login",
            )
        except Exception as exc:  # noqa: BLE001 — best-effort bootstrap, never fatal
            logger.warning("FaultMaven auth deferred: %s", exc)

    def begin_shutdown(self) -> None:
        """Stop turns from starting new attempts, first ones included.

        Called at the start of the shutdown drain, BEFORE :meth:`close`: a turn
        mid-attempt still finishes that attempt (and posts its reply if it gets
        one), but none re-sends after it and a wait between attempts ends at
        once. The turn then reports the timeout, so its thread is told it may
        have gone through rather than left at "Working…". A turn that has not
        sent its first attempt yet sends nothing and opens no case: it is
        refused, and its thread is told to resend in a minute
        (:meth:`_refuse_if_stopping`).

        It also stops the credential keepalive, so no renewal it would start
        can run into the drain: a rotation SIGKILLed after the grace period
        loses the rotated token, and the presented one is already revoked. A
        renewal already in flight is not interrupted — it holds the
        credential's renew lock, and :meth:`close` waits for it. No join here:
        the drain must not wait on the keepalive.
        """

        self._stopping.set()
        self._keepalive_stop.set()

    def close(self) -> None:
        self._stopping.set()
        self._keepalive_stop.set()
        keepalive = self._keepalive
        if keepalive is not None:
            # Bounded, but not a drain: the thread may be inside a renewal
            # (one request, under the credential's renew lock), which setting
            # the stop event does not interrupt. The lock wait below is what
            # outlasts that renewal; this join only gives an idle thread a
            # chance to exit.
            keepalive.join(timeout=5.0)

        # Wait out an in-flight renewal (or a pending write's retry, which takes
        # the same lock) before tearing down what it is using.
        # Closing the http client or the SQLite connection underneath one would
        # lose the rotated token — the presented one is already revoked, so that
        # is a lockout. A renewal is one request, bounded by the request
        # timeout; the keepalive join is not (it can be mid-request when the
        # stop event is set), which is why this waits separately.
        # Every credential renews independently, so every one of them has to be
        # drained — a rotation lost on one workspace locks out that workspace.
        with self._workspaces_lock:
            credentials = [self._default, *self._workspaces.values()]
        # Per credential, NOT one shared deadline: a renewal is one request, and
        # each credential's is independent. Sharing a budget means the first slow
        # renewal spends it and every later credential gets acquire(timeout=0.0)
        # — which returns False immediately on a held lock — so the HTTP client
        # is closed underneath their in-flight rotations. The presented token is
        # already revoked by then, so that is a lockout per workspace.
        budget = self._timeout + _CLOSE_DRAIN_HEADROOM_SECONDS
        held = []
        try:
            for cred in credentials:
                if cred.renew_lock.acquire(timeout=budget):
                    held.append(cred)
                else:
                    logger.warning(
                        "Closing the FaultMaven client with a renewal still in "
                        "flight for %s; a rotated credential may be lost",
                        cred.label,
                    )
            self._http.close()
            if self._credential_store is not None:
                self._credential_store.close()
            if self._workspace_credentials is not None:
                self._workspace_credentials.close()
        finally:
            for cred in held:
                cred.renew_lock.release()

    @property
    def authenticates_per_workspace(self) -> bool:
        """True when turns authenticate as per-workspace credentials only.

        A predicate rather than a string comparison against :attr:`auth_mode`,
        which is a human-readable diagnostic label: rewording it must not
        silently change what preflight checks.
        """

        if self._workspace_credentials is None:
            return False
        if self._require_workspace_binding:
            return True
        default = self._default
        return not (
            default.refresh_token or default.token or default.dev_login_username
        )

    @property
    def auth_mode(self) -> str:
        """How the default principal authenticates, for diagnostics.

        Read off the client's own state rather than re-derived from settings:
        the steady state after bootstrap is a persisted credential with the
        one-time seed cleared, which settings alone cannot distinguish from
        having no credential at all.
        """

        if self.authenticates_per_workspace:
            return "per-workspace refresh grants"
        cred = self._default
        if cred.refresh_token:
            return "refresh grant"
        if cred.token_is_preset:
            return "preset token"
        if cred.dev_login_username:
            return "dev-login bootstrap"
        return "no credential configured"

    def _published_bound(self) -> float | None:
        """``limits.turnResponseBoundSeconds``, cached; ``None`` when no read
        has ever succeeded.

        A read fails on any failure to read a usable number: the request fails,
        the status is not 2xx, the body is not JSON (a same-origin proxy answers
        an SPA page), or the field is absent, non-numeric or outside
        ``[30, 1200]`` s. A failed read keeps the last good bound, if there is
        one, and is retried after :data:`_TIMING_RETRY_SECONDS`; only with none
        does the caller keep the configured fallback. Either way it says so
        once per probe.
        """

        with self._timing_lock:
            now = self._clock()
            if self._timing is not None:
                read_ok, read_at = self._timing
                ttl = _TIMING_TTL_SECONDS if read_ok else _TIMING_RETRY_SECONDS
                if now - read_at < ttl:
                    return self._bound
            bound = None
            try:
                resp = self._http.get(
                    _CAPABILITIES_PATH, timeout=_TIMING_PROBE_TIMEOUT_SECONDS
                )
                resp.raise_for_status()
                value = resp.json()["limits"]["turnResponseBoundSeconds"]
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not (
                        _TIMING_MIN_BOUND_SECONDS <= value <= _TIMING_MAX_BOUND_SECONDS
                    )
                ):
                    raise ValueError(f"unusable turnResponseBoundSeconds {value!r}")
                bound = float(value)
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                if self._bound is not None:
                    logger.warning(
                        "Could not read the backend's published turn bound from "
                        "%s (%s); keeping the last one read (%.1fs)",
                        _CAPABILITIES_PATH, exc, self._bound,
                    )
                else:
                    logger.warning(
                        "Could not read the backend's published turn bound from "
                        "%s (%s); sizing turns from the fallback (attempt %.0fs, "
                        "recovery %.0fs)",
                        _CAPABILITIES_PATH, exc,
                        self._timeout, self._turn_recovery_seconds,
                    )
            else:
                if self._bound != bound:
                    logger.info(
                        "Backend turn bound is %.1fs (attempt timeout %.1fs)",
                        bound, bound + TURN_NETWORK_MARGIN_SECONDS,
                    )
                self._bound = bound
            self._timing = (bound is not None, now)
            return self._bound

    def turn_timing(self) -> tuple[float, float]:
        """``(attempt timeout, recovery bound)`` for the next turn, in seconds.

        Each is the configured fallback, or — when the client was built to
        derive it — computed from the bound the backend publishes:

        - attempt = ``turnResponseBoundSeconds`` + :data:`TURN_NETWORK_MARGIN_SECONDS`
        - recovery = :data:`TURN_RECOVERY_ATTEMPTS` x the larger of the attempt in
          force and the bound + margin (a short attempt pin does not shorten it)

        The published bound is the nominal time to the API's answer (ceiling +
        commit reserve + auto-title). An attempt shorter than that abandons a
        turn the API is still running; its 504 then releases the claim and the
        next re-send runs the turn again, so one input could be run several
        times against one ceiling.
        """

        attempt = self._timeout
        recovery = self._turn_recovery_seconds
        if self._derive_attempt or self._derive_recovery:
            bound = self._published_bound()
            if bound is not None:
                if self._derive_attempt:
                    attempt = bound + TURN_NETWORK_MARGIN_SECONDS
                if self._derive_recovery:
                    # From the BACKEND's bound, never below it: an attempt pin
                    # shorter than the bound must not shrink the time a thread
                    # waits for a turn the backend legitimately takes that long on.
                    recovery = TURN_RECOVERY_ATTEMPTS * max(
                        attempt, bound + TURN_NETWORK_MARGIN_SECONDS
                    )
        self._longest_attempt = max(self._longest_attempt, attempt)
        return attempt, recovery

    @property
    def longest_attempt_seconds(self) -> float:
        """The longest per-attempt timeout this client has used or may use.

        What a shutdown drain has to outlast. It reads no network (shutdown must
        not probe the backend): the configured timeout, or the largest derived
        attempt so far if that is bigger.
        """

        return self._longest_attempt

    def health(self) -> dict[str, Any]:
        """Probe the backend's top-level ``/health`` liveness endpoint.

        Used by the preflight doctor to confirm the API is reachable *before*
        the agent connects to Slack. It's public (no token) and side-effect free
        (creates no case), so it's safe to call on every startup check. We probe
        the app-wide ``/health`` (broad liveness — DB/LLM components) rather than
        the narrower case-service ``/api/v1/cases/health``.
        """

        try:
            resp = self._http.get("/health")
            resp.raise_for_status()
            body = resp.json()
        except httpx.HTTPError as exc:
            raise FaultMavenError(f"health check failed: {exc}") from exc
        except ValueError as exc:  # non-JSON 200 (proxy / login page / wrong host)
            raise FaultMavenError(
                f"health endpoint returned non-JSON (is FAULTMAVEN_API_URL "
                f"pointing at the API?): {exc}"
            ) from exc
        if not isinstance(body, dict):
            raise FaultMavenError(
                f"health endpoint returned {type(body).__name__}, not an object "
                "(is FAULTMAVEN_API_URL pointing at the API?)"
            )
        return body

    def verify_auth(self, team_id: str | None = None) -> None:
        """Confirm a principal's bearer token is actually accepted by the backend.

        ``_ensure_token`` only *obtains* a token (and short-circuits entirely
        when one is preset), so it can't catch a stale or wrong
        ``FAULTMAVEN_API_TOKEN`` — that surfaces as a 401 on the first real turn.
        This makes one authenticated call (``GET /api/v1/auth/me``) so preflight
        can fail fast instead. Raises :class:`FaultMavenError`; a message
        containing ``401`` means the token was rejected, any other status means
        the check was inconclusive (e.g. the endpoint isn't present).

        ``team_id`` checks one workspace's credential; omitted, it checks the
        default principal. Preflight iterates the bound workspaces, because a
        hosted deployment's default principal may be the one credential that is
        never used.
        """

        # The default principal is addressed directly rather than through
        # ``_credential_for``: for a *turn* an absent team_id is a refusal under
        # require_workspace_binding, but for a diagnostic it means "check the
        # default", which is a question preflight is entitled to ask.
        cred = self._credential_for(team_id) if team_id else self._default
        token = self._current_token(cred)
        try:
            resp = self._http.get(
                "/api/v1/auth/me", headers=self._auth_header(token)
            )
        except httpx.HTTPError as exc:
            raise FaultMavenError(f"auth check request failed: {exc}") from exc
        if resp.status_code == 401:
            raise FaultMavenError("token rejected (401): the bearer token is invalid")
        if resp.status_code != 200:
            raise FaultMavenError(
                f"auth check inconclusive (HTTP {resp.status_code} from /auth/me)"
            )

    # -- principals ---------------------------------------------------------
    def bound_workspaces(self) -> list[str]:
        """The Slack workspaces that have a FaultMaven credential bound.

        For preflight and diagnostics; reads the durable store, not the cache.
        """

        if self._workspace_credentials is None:
            return []
        return list(self._workspace_credentials.team_ids())

    def _credential_for(self, team_id: str | None) -> _Credential:
        """Resolve the principal a turn from ``team_id`` must authenticate as.

        Falls back to the process-wide default when the workspace has no binding
        — except under ``require_workspace_binding``, where an unbound workspace
        is refused rather than answered as the wrong tenant. See
        :class:`FaultMavenWorkspaceUnlinkedError` for why that is the safe
        direction and not an over-strict one.
        """

        if self._workspace_credentials is None:
            return self._default

        if not team_id:
            # Slack sent no workspace id (every listener derives
            # ``context.team_id or ""``, and an Enterprise Grid org-wide install
            # is the case that really produces it). An unidentifiable workspace
            # cannot be checked against a binding, so under
            # require_workspace_binding it is refused for exactly the reason a
            # *known* unbound workspace is: serving it on the default account
            # would file the case in whatever tenant that account carries. This
            # arm must stay ABOVE the fallback below — reversing them is a
            # silent bypass of the guard.
            if self._require_workspace_binding:
                raise FaultMavenWorkspaceUnlinkedError(
                    "Slack sent no workspace id for this turn, so it cannot be "
                    "matched to a FaultMaven enterprise"
                )
            return self._default

        with self._workspaces_lock:
            cached = self._workspaces.get(team_id)
            if cached is not None:
                return cached

        # Read outside the lock (it's I/O), then commit under it so two threads
        # racing a cold workspace still end up sharing ONE credential object —
        # two would mean two renew locks, which is the double-rotation lockout.
        record = self._workspace_credentials.get(team_id)

        with self._workspaces_lock:
            cached = self._workspaces.get(team_id)
            if cached is not None:
                return cached
            if record is None:
                if self._require_workspace_binding:
                    raise FaultMavenWorkspaceUnlinkedError(
                        f"Slack workspace {team_id} is not linked to a FaultMaven "
                        "enterprise"
                    )
                if team_id not in self._warned_unbound:
                    self._warned_unbound.add(team_id)
                    logger.warning(
                        "Slack workspace %s has no FaultMaven credential bound; "
                        "answering it as the default service account. Against a "
                        "multi-tenant backend this files the workspace's cases "
                        "in whatever enterprise that account acts for — bind "
                        "the workspace, and set "
                        "FAULTMAVEN_REQUIRE_WORKSPACE_BINDING=true to refuse "
                        "instead of guessing.",
                        team_id,
                    )
                return self._default
            cred = _Credential(
                key=team_id,
                refresh_token=record.refresh_token,
                fm_enterprise_id=record.fm_enterprise_id,
                # Aged from when the token was STORED, not from now. The blind
                # renew cadence (used when a token's expiry can't be read) is
                # measured from this, so stamping it at cache time would restart
                # the clock on every process restart and cache miss — a
                # redeployed-daily agent would never reach the threshold and its
                # opaque credentials would age out to expiry unrenewed.
                obtained_at=_monotonic_at(record.updated_at),
            )
            self._workspaces[team_id] = cred
            return cred

    def _persist(self, cred: _Credential, refresh_token: str) -> None:
        """Commit a rotated refresh token to the store that owns it."""

        if cred.key:
            if self._workspace_credentials is not None:
                self._workspace_credentials.put_refresh_token(cred.key, refresh_token)
            return
        if self._credential_store is not None:
            self._credential_store.put(refresh_token)

    def _stored_refresh_token(self, cred: _Credential) -> str | None:
        """Whatever the durable store holds for this credential right now.

        For a workspace credential this also **reconciles the binding**: the
        cached ``_Credential`` outlives a re-bind, and its stale
        ``fm_enterprise_id`` would then make
        :meth:`_assert_expected_enterprise` reject the very token the re-bind
        provisioned — failing every turn until the process restarted, while
        blaming the backend for minting the wrong tenant. The store is the
        source of truth for a binding, so a changed enterprise is adopted here
        rather than fought.
        """

        if not cred.key:
            if self._credential_store is None:
                return None
            return self._credential_store.get()

        if self._workspace_credentials is None:
            return None
        record = self._workspace_credentials.get(cred.key)
        if record is None:
            # The binding is gone (uninstall). Nothing to fall back to, and the
            # caller must not keep serving this workspace off a cached token.
            self.forget_workspace(cred.key)
            return None
        if record.fm_enterprise_id != cred.fm_enterprise_id:
            logger.warning(
                "Workspace %s was re-bound from enterprise %s to %s; adopting "
                "the stored binding",
                cred.key,
                cred.fm_enterprise_id or "(none)",
                record.fm_enterprise_id,
            )
            cred.fm_enterprise_id = record.fm_enterprise_id
        return record.refresh_token

    def forget_workspace(self, team_id: str) -> None:
        """Drop a workspace's cached credential, so the next turn re-resolves it.

        The cache exists to give a workspace ONE renew lock per process; it is
        not a source of truth. An uninstall or a re-bind changes the binding
        underneath it, and continuing to serve turns from the cached copy would
        outlive the binding that authorized them.
        """

        with self._workspaces_lock:
            self._workspaces.pop(team_id, None)
        self._warned_unbound.discard(team_id)

    # -- auth ---------------------------------------------------------------
    def _ensure_token(self) -> None:
        """Acquire a token for the default principal (idempotent, thread-safe)."""

        self._current_token(self._default)

    def _current_token(self, cred: _Credential) -> str:
        """The bearer token, renewing or acquiring one as the mode requires."""

        if cred.refresh_token:
            return self._access_token_via_refresh_grant(cred)
        return self._dev_login_token(cred)

    # -- refresh grant (ADR-012 D10) ----------------------------------------
    def _access_token_via_refresh_grant(self, cred: _Credential) -> str:
        """A live access token, renewing it before it expires."""

        token = cred.token
        if token and time.monotonic() < cred.access_expires_at:
            return token
        return self._renew(cred, stale_access=token)

    def _renew(
        self, cred: _Credential, *, stale_access: str = "", force: bool = False
    ) -> str:
        """Exchange the refresh token for a new token pair. Single-flight.

        The lock is held across the request — the opposite discipline to
        dev-login below, and deliberately so: dev-login is idempotent, whereas
        presenting a refresh token *consumes* it. Two threads renewing at once
        would each revoke the other's credential and the loser would be locked
        out until an operator intervened.

        The lock is per-credential, so this serializes one workspace's renewals
        without making a busy workspace wait on another's.

        ``force`` renews even when the access token is still good. The keepalive
        needs it: its job is to slide the *refresh* window, which has nothing to
        do with how long the current access token has left.
        """

        # Captured before the lock so we can tell "someone else rotated while we
        # queued" (their token is now current, ours is revoked) from "we are the
        # renewing thread".
        intended = cred.refresh_token

        with cred.renew_lock:
            if cred.refresh_token != intended and cred.token:
                return cred.token
            if not force:
                current = cred.token
                if (
                    current
                    and current != stale_access
                    and time.monotonic() < cred.access_expires_at
                ):
                    return current

            try:
                return self._exchange_refresh_token(cred, cred.refresh_token)
            except _CredentialRejected:
                # Rejected means the credential we hold is no longer the live
                # one. Before declaring a lockout, try the two ways a newer one
                # can exist. (Only a backend rejection reaches here — a failed
                # persist no longer raises at all.)
                for candidate, source in self._alternative_credentials(cred):
                    logger.warning(
                        "FaultMaven credential rejected for %s; retrying with "
                        "the %s",
                        cred.label,
                        source,
                    )
                    try:
                        return self._exchange_refresh_token(cred, candidate)
                    except _CredentialRejected:
                        continue
                raise

    def _alternative_credentials(self, cred: _Credential) -> list[tuple[str, str]]:
        """Credentials worth trying after the one we hold was rejected.

        1. Whatever the store holds now. Another process may have rotated it —
           ``scripts/preflight.py`` authenticates, which under the refresh grant
           consumes a rotation. Without this, a valid token sitting in the store
           would be ignored and the running agent would stay locked out.
        2. The configured seed, for the documented recovery: the operator
           re-runs provisioning and restarts us while the store still holds the
           dead token. A per-workspace credential has no configured seed — its
           recovery is re-binding the workspace — so this arm is default-only.
        """

        tried = {cred.refresh_token}
        alternatives: list[tuple[str, str]] = []

        try:
            stored = self._stored_refresh_token(cred)
        except Exception as exc:  # noqa: BLE001 — unreadable store is not fatal here
            logger.warning("Could not re-read the credential store: %s", exc)
            stored = None
        if stored and stored not in tried:
            tried.add(stored)
            alternatives.append((stored, "credential now in the store"))

        seed = cred.bootstrap_refresh_token
        if seed and seed not in tried:
            alternatives.append((seed, "configured FAULTMAVEN_REFRESH_TOKEN"))

        return alternatives

    def _assert_expected_enterprise(
        self, cred: _Credential, access_token: str
    ) -> None:
        """Refuse a token minted for an enterprise this workspace is not bound to.

        The enterprise is the isolation boundary (ADR-017 D6): every read the
        backend serves is scoped by the ``enterprise_id`` claim of the token
        presented. The backend anchors each account to an enterprise and
        ``/auth/refresh`` re-mints that claim from the account row, so a token
        always says which tenant it acts for — what it cannot say is whether
        that is the tenant *this workspace* was bound to. A credential
        provisioned, restored or copied against the wrong enterprise mints
        perfectly valid tokens, and every case filed with them lands inside
        another customer.

        So the binding records the enterprise it was provisioned for, and this
        checks every minted access token against it. Refusing turns a silent
        cross-tenant misroute into a loud, fixable failure.

        **An absent claim is refused too**, unlike the organization check this
        replaces. The organization decides nothing about visibility, so a token
        without one was still safe to use; the enterprise decides everything, so
        a token that names none is a token whose isolation the backend itself
        would refuse — and passing it here would mean the only local check
        silently switching itself off on a claim rename upstream.

        A token that is not a decodable JWT is still left alone: that is an
        opaque bearer (a deployment shape), not a claim this decoder can read,
        and the backend — not this decoder — is the authority on validity.

        **A workspace credential with no enterprise is dead, not trusted.** It
        should be unreachable — ``bind`` refuses to write a row without one, and
        ``bind_workspace`` refuses to call it without a readable claim — but the
        column is NOT NULL, and NOT NULL does not exclude the empty string, so a
        row written around this code (an operator's UPDATE, a restored dump)
        could still carry one. Returning there would be the fail-open arm this
        assertion exists to close: every token accepted, on the one credential
        that has nothing to check them against.

        The *process-wide default* principal is the deliberate exception, and
        ``key`` is what separates them: it names the Slack workspace a credential
        was resolved for, and is empty only for the default (Socket Mode,
        self-hosted, and the pre-binding fallback). That principal has no binding
        by design — there is nothing it could be checked against, and refusing it
        would refuse every single-tenant deployment. What bounds it is
        ``require_workspace_binding``, which withdraws it entirely wherever there
        is more than one tenant to be wrong about.
        """

        if not cred.key:
            # The process-wide default: no binding, so nothing to compare.
            return
        if not cred.fm_enterprise_id:
            raise FaultMavenCredentialError(
                f"The credential row for {cred.label} carries no enterprise, so "
                "no minted token can be checked against it. Refusing to use it: "
                "this workspace's cases would be filed wherever the credential "
                "happens to point. Re-bind the workspace."
            )
        claims = _jwt_claims(access_token)
        if claims is None:
            return
        actual = claims.get("enterprise_id")
        if actual == cred.fm_enterprise_id:
            return
        if not actual:
            # A decodable JWT that names no tenant. The backend mints the claim
            # empty exactly when it could not resolve the account's enterprise,
            # so this is a dead credential upstream as well — say which
            # workspace it belongs to rather than letting it reach a request.
            raise FaultMavenCredentialError(
                f"FaultMaven minted a token for {cred.label} carrying no "
                f"enterprise claim, so it names no tenant at all. Refusing to "
                f"use it: {cred.label} is bound to "
                f"{cred.fm_enterprise_id!r}, and an isolation claim is not "
                "something to assume. Re-provision the workspace's service "
                "account against that enterprise."
            )
        raise FaultMavenCredentialError(
            f"FaultMaven minted a token for enterprise {actual!r}, but "
            f"{cred.label} is bound to {cred.fm_enterprise_id!r}. Refusing to "
            "use it: this workspace's cases would be filed inside another "
            "tenant. Re-provision the workspace's service account against the "
            "correct enterprise."
        )

    def _exchange_refresh_token(self, cred: _Credential, refresh_token: str) -> str:
        """POST the refresh grant, persist the rotated token, return access.

        Ordering is the whole point: the rotated refresh token is committed to
        durable storage BEFORE this returns and the access token gets used. The
        presented token is already revoked server-side by then, so a crash
        between the response and the commit would leave the agent with no way
        back in.
        """

        try:
            resp = self._http.post(
                "/api/v1/auth/oauth/token",
                json={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self._oauth_client_id,
                },
            )
        except httpx.HTTPError as exc:
            raise FaultMavenError(f"token refresh request failed: {exc}") from exc

        if resp.status_code in (400, 401):
            raise _CredentialRejected(
                f"FaultMaven rejected the refresh credential for {cred.label} "
                f"(HTTP {resp.status_code}): {self._error_detail(resp)}. It has "
                "expired or was revoked (a lost rotation, or two agents sharing "
                "one credential). Re-run the backend provisioning step "
                "(scripts/auth/provision_service_account.py) and set the new "
                "FAULTMAVEN_REFRESH_TOKEN."
            )
        try:
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise FaultMavenError(f"token refresh failed: {exc}") from exc

        try:
            body = resp.json()
        except ValueError as exc:
            raise FaultMavenError(f"token refresh returned non-JSON: {exc}") from exc

        access = body.get("access_token", "")
        rotated = body.get("refresh_token", "")
        if not access:
            raise FaultMavenError("token refresh returned no access_token")
        if not rotated:
            raise FaultMavenError("token refresh returned no refresh_token")

        # Before the rotation is committed or the access token is cached: a
        # cross-tenant credential must not be persisted as this workspace's, and
        # must never reach a request. The presented token is already revoked, so
        # this workspace is locked out either way — loudly, and without having
        # filed anything in the wrong enterprise.
        self._assert_expected_enterprise(cred, access)

        # Persist BEFORE use — but never at the cost of the token itself. The
        # rotated credential is the only live one (the presented token is
        # already revoked server-side), so discarding it on a write error would
        # turn a momentarily full or read-only volume into a permanent lockout
        # that recovering the disk cannot undo. Keep it, say so loudly, and
        # retry the write later: the process stays usable, and a restart before
        # the write succeeds is the only casualty.
        try:
            self._persist(cred, rotated)
            cred.unpersisted = False
        except KeyError:
            # Not a write failure — there is nothing to write TO.
            # ``put_refresh_token`` is UPDATE-only, so a missing row means this
            # workspace was UNBOUND (uninstalled, or re-bound elsewhere) while
            # this process held it cached. Slack delivers that event to one
            # replica; this is how every other replica finds out.
            #
            # Keeping the token here is what the "degraded, not fatal" arm below
            # would do, and it is wrong for this case: the credential would be
            # renewed forever and keep serving turns for a workspace that has
            # removed the app — until the process happened to restart. Drop it
            # instead, so the next turn re-resolves against the store and is
            # refused (or answered on the default account) like any other
            # unbound workspace.
            self.forget_workspace(cred.key)
            logger.warning(
                "FaultMaven workspace %s is no longer bound; discarding its "
                "cached credential. This replica was still holding it — expected "
                "after an uninstall handled by another replica.",
                cred.key,
            )
            raise FaultMavenWorkspaceUnlinkedError(
                f"Slack workspace {cred.key} is no longer linked to a FaultMaven "
                "enterprise"
            ) from None
        except Exception as exc:  # noqa: BLE001 — degraded, not fatal
            cred.unpersisted = True
            logger.error(
                "Rotated FaultMaven refresh token for %s could NOT be persisted "
                "(%s). The agent keeps working, but a restart before this "
                "write succeeds needs re-provisioning. Check the volume.",
                cred.label,
                exc,
            )

        expires_in = body.get("expires_in")
        lifetime = float(expires_in) if isinstance(expires_in, (int, float)) else 900.0
        with cred.token_lock:
            cred.refresh_token = rotated
            cred.token = access
            cred.obtained_at = time.monotonic()
            cred.access_expires_at = cred.obtained_at + max(
                lifetime - _ACCESS_EXPIRY_SKEW_SECONDS, 0.0
            )
        logger.info(
            "Renewed FaultMaven access token for %s via the refresh grant",
            cred.label,
        )
        return access

    def _start_keepalive(self) -> None:
        """Slide the refresh window even when no one is talking to the agent.

        Renewal is otherwise driven by traffic, and the refresh credential
        expires on wall-clock time. A workspace that goes quiet for longer than
        the server's refresh window would come back to a locked-out agent, which
        only an operator can fix.

        One thread covers every credential: the work is a sub-second expiry
        check per credential once an hour, so a per-workspace thread would buy
        nothing and cost one thread per install.
        """

        if self._keepalive is not None:
            return
        thread = threading.Thread(
            target=self._keepalive_loop,
            name="fm-credential-keepalive",
            daemon=True,
        )
        self._keepalive = thread
        thread.start()

    def _live_credentials(self) -> list[_Credential]:
        """Every credential whose refresh window this process must keep sliding.

        Resolved from the durable bindings, not just the in-process cache: the
        cache is populated by traffic and is empty at boot, so a bound workspace
        that has not taken a turn since the last restart would never be renewed
        — and a workspace quiet for longer than the server's refresh window is
        exactly the lockout the keepalive exists to prevent.
        """

        credentials = [self._default]
        seen = set()
        for team_id in self.bound_workspaces():
            if team_id in seen:
                continue
            seen.add(team_id)
            try:
                credentials.append(self._credential_for(team_id))
            except Exception as exc:  # noqa: BLE001 — one bad row must not stop the rest
                logger.warning(
                    "Could not resolve the credential for workspace %s: %s",
                    team_id,
                    exc,
                )
        with self._workspaces_lock:
            for cred in self._workspaces.values():
                if cred.key not in seen:
                    credentials.append(cred)
        return credentials

    def _keepalive_loop(self) -> None:
        while not self._keepalive_stop.wait(_KEEPALIVE_INTERVAL_SECONDS):
            try:
                credentials = self._live_credentials()
            except Exception as exc:  # noqa: BLE001 — a daemon must not die
                logger.warning("Could not enumerate FaultMaven credentials: %s", exc)
                continue
            for cred in credentials:
                if not cred.refresh_token:
                    continue
                try:
                    self._retry_pending_persist(cred)
                    # Per credential, not just at the loop head: shutdown can
                    # begin while this walk is under way, and a renewal started
                    # after it would run into the drain (see begin_shutdown).
                    # After the persist retry, which only heals a failed write.
                    if self._keepalive_stop.is_set():
                        return
                    if self._refresh_credential_is_due(cred):
                        # force: the access token's remaining life is irrelevant
                        # — this renewal exists to slide the refresh window.
                        self._renew(cred, force=True)
                except Exception as exc:  # noqa: BLE001 — a daemon must not die
                    # Per credential, so one workspace's dead credential cannot
                    # stop every other workspace's window from sliding.
                    logger.warning(
                        "FaultMaven credential keepalive failed for %s: %s",
                        cred.label,
                        exc,
                    )

    def _retry_pending_persist(self, cred: _Credential) -> None:
        """Re-attempt a write that failed earlier, so the disk error can heal."""

        # Under the renew lock, or a renewal can rotate the token and persist
        # the new one while this write of the old one is in flight — which then
        # lands over it, leaving a revoked token in the store (#96). Holding it
        # also makes close() wait for the write before closing the store.
        # Non-blocking: a renewal is a network round-trip, and the keepalive
        # must not stall every other credential behind one. The write stays
        # pending for the next tick.
        if not cred.unpersisted or not cred.renew_lock.acquire(blocking=False):
            return
        try:
            # Re-read under the lock: a renewal since may have persisted a newer
            # token, and then there is nothing left to retry.
            if not cred.unpersisted:
                return
            try:
                self._persist(cred, cred.refresh_token)
            except Exception as exc:  # noqa: BLE001 — still broken; try again later
                logger.warning(
                    "FaultMaven credential for %s still not persistable: %s",
                    cred.label,
                    exc,
                )
                return
            cred.unpersisted = False
        finally:
            cred.renew_lock.release()
        logger.info(
            "Rotated FaultMaven refresh token for %s persisted after an "
            "earlier failure",
            cred.label,
        )

    def _refresh_credential_is_due(self, cred: _Credential) -> bool:
        """True when the refresh credential is close enough to expiry to renew."""

        expires_at = _jwt_expiry(cred.refresh_token)
        if expires_at is None:
            # Expiry unreadable (not a JWT, or an opaque token): fall back to a
            # fixed cadence rather than assuming the credential is fine until it
            # silently isn't.
            age = time.monotonic() - cred.obtained_at
            return age >= _REFRESH_BLIND_RENEW_SECONDS
        return (expires_at - time.time()) <= _REFRESH_RENEW_MARGIN_SECONDS

    def _dev_login_token(self, cred: _Credential) -> str:
        """The bearer token, acquiring one via dev-login if absent.

        The lock is NOT held across ``_dev_login`` (a network call bounded only
        by the request timeout): holding it would serialize every cold-start
        turn behind one another during an auth outage (N×timeout pile-up). The
        login runs lock-free and the result is compare-and-set — so racing
        threads may each log in (bounded, parallel) but the token is never
        blanked, so no thread sends the empty bearer the lock-free-but-blanking
        original produced.
        """

        token = cred.token
        if token:
            return token
        if not cred.dev_login_username:
            raise FaultMavenError(
                "no FAULTMAVEN_API_TOKEN configured and dev-login disabled"
            )
        fresh = self._dev_login(cred.dev_login_username)  # outside the lock
        with cred.token_lock:
            if not cred.token:
                cred.token = fresh
            return cred.token

    def _reauth(self, cred: _Credential, stale: str) -> str:
        """Re-acquire a token after a 401, unless another thread already did.

        Under the refresh grant this renews (the access token expired earlier
        than its stated lifetime — clock skew, or a server-side revocation).

        Otherwise, same discipline as :meth:`_dev_login_token`: ``_dev_login``
        runs outside
        the lock (no serial pile-up), and the result is compare-and-swap on the
        ``stale`` token so a token another thread already refreshed wins and the
        token is never transiently blanked.
        """

        if cred.refresh_token:
            return self._renew(cred, stale_access=stale)

        current = cred.token
        if current and current != stale:
            return current  # another thread already refreshed
        fresh = self._dev_login(cred.dev_login_username)  # outside the lock
        with cred.token_lock:
            if cred.token == stale or not cred.token:
                cred.token = fresh
            return cred.token

    def _dev_login(self, username: str) -> str:
        try:
            resp = self._http.post(
                "/api/v1/auth/dev-login", json={"username": username}
            )
        except httpx.HTTPError as exc:
            raise FaultMavenError(f"dev-login request failed: {exc}") from exc
        # 404 = backend isn't in local auth mode; a real token is required.
        if resp.status_code == 404:
            raise FaultMavenError(
                "dev-login unavailable (backend not in local auth mode); "
                "set FAULTMAVEN_API_TOKEN for this backend"
            )
        try:
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise FaultMavenError(f"dev-login failed: {exc}") from exc
        token = resp.json().get("access_token", "")
        if not token:
            raise FaultMavenError("dev-login returned no access_token")
        return token

    @staticmethod
    def _auth_header(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"} if token else {}

    def _post(
        self,
        url: str,
        *,
        cred: _Credential,
        json: dict[str, Any] | None = None,
        data: dict[str, str] | None = None,
        files: list | None = None,
        headers: dict[str, str] | None = None,
        deadline: float | None = None,
    ) -> httpx.Response:
        """POST with the bearer token, re-authenticating once on a 401.

        Handles the long-lived-process case where the token expires (dev-login
        tokens default to a 1-hour TTL): a 401 triggers exactly one re-login +
        retry, so turns keep working without a restart.

        ``headers`` ride on BOTH posts. The re-auth re-POST is the attempt that
        actually runs the turn, so a turn's ``Idempotency-Key`` must travel on
        it: sent bare, a turn that committed with its reply lost would be run a
        second time by the keyed recovery attempt after it, because the backend
        has no receipt to answer that attempt with.

        ``deadline`` (on :attr:`_clock`) is a turn attempt's end. Each post's
        timeout is what is left of it when the post starts, so the re-auth
        re-POST gets only what the 401 and the re-authentication left, not a
        fresh full timeout. What it cannot bound is the token work itself: a
        renewal holds the credential's lock across its exchange (a rotation must
        never be abandoned mid-flight), so a turn queued behind another thread's
        renewal waits for it.
        """

        token = self._current_token(cred)
        resp = self._http.post(
            url, json=json, data=data, files=files,
            headers={**self._auth_header(token), **(headers or {})},
            **self._attempt_timeout(deadline),
        )
        if resp.status_code == 401:
            if not cred.refresh_token and (
                cred.token_is_preset or not cred.dev_login_username
            ):
                # Nothing to re-acquire — surface the 401 as-is (the operator
                # must rotate FAULTMAVEN_API_TOKEN), keeping the token in place
                # so a transient backend auth blip self-heals.
                logger.error(
                    "FaultMaven rejected the configured token (401); "
                    "check FAULTMAVEN_API_TOKEN"
                )
                return resp
            logger.info("FaultMaven token rejected (401); re-authenticating")
            token = self._reauth(cred, token)
            resp = self._http.post(
                url, json=json, data=data, files=files,
                headers={**self._auth_header(token), **(headers or {})},
                **self._attempt_timeout(deadline),
            )
        return resp

    def _attempt_timeout(self, deadline: float | None) -> dict[str, float]:
        """``httpx`` kwargs for a post that must end by ``deadline``.

        ``{}`` without one (the client's own timeout applies). Raises the
        unknown-outcome error when nothing is left: the turn's earlier attempts
        may have committed, and this one was not sent.
        """

        if deadline is None:
            return {}
        left = deadline - self._clock()
        if left <= 0:
            raise FaultMavenTimeoutError(
                "submit_turn spent its attempt before sending (re-authenticating); "
                "the turn may still complete on the backend"
            )
        return {"timeout": left}

    @staticmethod
    def _error_detail(resp: httpx.Response, *, withhold: str = "") -> str:
        """The backend's error explanation, truncated — for logs and messages.
        Each of ``withhold``'s payload and signature segments (the bind's
        assertion) is cut from it before truncation: an echo containing a whole
        payload or signature segment is withheld.

        A JSON object is never quoted whole: at any status, it may be a token
        response or a gateway echoing the request, and its values, even its keys,
        can be credentials (faultmaven#2591). Without an explanation it reads as a
        fixed phrase; a list ``detail`` (FastAPI's 422) reads from each item's
        ``loc`` and ``msg`` only, since its ``input`` echoes the request. A body
        that is not a JSON object (a gateway's page) stays text.
        """

        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            text = resp.text
        else:
            text = (
                FaultMavenClient._explanation(body)
                or FaultMavenClient._validation_errors(body.get("detail"))
                or "a JSON body with no error explanation"
            )
        text = " ".join((text or "").split())
        for segment in withhold.split(".")[1:]:
            if segment:
                text = text.replace(segment, "<withheld>")
        return text[:300]

    @staticmethod
    def _validation_errors(detail: Any) -> str:
        """A list ``detail`` as ``loc: msg`` per item, nothing else of it read."""

        if not isinstance(detail, list):
            return ""
        parts = []
        for item in detail:
            loc = item.get("loc") if isinstance(item, dict) else None
            msg = item.get("msg") if isinstance(item, dict) else None
            if isinstance(msg, str) and isinstance(loc, list):
                path = ".".join(str(p) for p in loc if isinstance(p, (str, int)))
                parts.append(f"{path}: {msg}")
        return "; ".join(parts)

    @staticmethod
    def _explanation(body: dict[str, Any]) -> str | None:
        """The human-readable half of an error body, in either shape.

        Most routes answer FastAPI's ``{"detail": ...}``. The OAuth token and
        revocation endpoints answer RFC 6749 §5.2 instead —
        ``{"error", "error_description"}`` — as of API contract 2.0.0, and
        reading only ``detail`` there yielded None and fell back to dumping the
        raw JSON body at whoever was reading the log.

        Nothing validates the body against a model here on purpose: this runs
        on the *error* path, where being strict would mean an unparseable
        refusal becomes an exception instead of a message.
        """

        for key in ("detail", "message"):
            value = body.get(key)
            if isinstance(value, str) and value:
                return value

        code = body.get("error")
        description = body.get("error_description")
        if isinstance(code, str) and code:
            # The code is what an operator acts on ("invalid_grant" means
            # re-provision); the description says which instance of it this was.
            if isinstance(description, str) and description:
                return f"{code}: {description}"
            return code
        if isinstance(description, str) and description:
            return description
        return None

    def _raise_for_status(
        self, resp: httpx.Response, op: str, *, not_found_is_case: bool = False
    ) -> None:
        """Map an HTTP error onto the typed exception hierarchy."""

        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = self._error_detail(resp)
            code = resp.headers.get("x-error-code") or None
            message = f"{op} failed: HTTP {resp.status_code}: {detail}"
            if (
                not_found_is_case
                and resp.status_code == 404
                and code == _CASE_NOT_FOUND_CODE
            ):
                raise CaseNotFoundError(
                    message, status_code=404, detail=detail, code=code
                ) from exc
            if resp.status_code == 429:
                raise FaultMavenRateLimitError(
                    message,
                    status_code=429,
                    detail=detail,
                    retry_after=self._retry_after(resp),
                    code=code,
                ) from exc
            raise FaultMavenAPIError(
                message, status_code=resp.status_code, detail=detail, code=code
            ) from exc

    @staticmethod
    def _retry_after(resp: httpx.Response) -> int | None:
        """How long the backend asked us to wait, in seconds, if it said.

        The ``Retry-After`` header is preferred over the body's ``retry_after``:
        it is the protocol-level value, it is present even when the body is not
        JSON, and it is what the limiter actually computed for this caller.

        Only the delta-seconds form is read. ``Retry-After`` also permits an
        HTTP-date, which the backend does not send; parsing it here would be
        dead code, and guessing at a malformed value would be worse than saying
        nothing — ``None`` degrades to advice without an interval, which is
        honest, whereas a wrong number tells the user to come back too early
        and earns them a second refusal.
        """

        raw = resp.headers.get("retry-after")
        if raw is None:
            try:
                body = resp.json()
            except ValueError:
                body = None
            raw = body.get("retry_after") if isinstance(body, dict) else None

        try:
            seconds = int(str(raw).strip())
        except (TypeError, ValueError):
            return None
        return seconds if seconds >= 0 else None

    # -- workspace binding (ADR-013 D3) -------------------------------------
    def exchange_authorization_code(
        self, *, code: str, code_verifier: str, redirect_uri: str
    ) -> tuple[str, str]:
        """Exchange an admin's authorization code for ``(access, refresh)``.

        The verifier is held server-side and sent only here, which is what makes
        a code that leaks (an access log line, a ``Referer``) unredeemable by
        whoever it leaked to.

        ``redirect_uri`` must be byte-identical to the one sent to ``/authorize``
        — the server compares the two strings directly, so a trailing slash that
        differs is an ``invalid_grant``, not a near miss.

        Either token may come back empty: a missing value, or one that is not a
        string, reads as ``""``. A body with a refresh token and no access token
        is returned, not refused here: refusing it here would drop a live admin
        refresh token unrevoked. ``complete_bind`` refuses it inside the ``try``
        whose ``finally`` revokes both. For the same reason a refused status
        hands back the tokens its body carries, as ``WorkspaceBindError.issued``.
        """

        try:
            resp = self._http.post(
                "/api/v1/auth/oauth/token",
                json={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": code_verifier,
                    "redirect_uri": redirect_uri,
                    "client_id": self._oauth_client_id,
                },
            )
        except _NEVER_SENT as exc:
            raise WorkspaceBindError(
                f"could not reach FaultMaven to exchange the code: {exc}",
                reason=BindFailureReason.UNREACHABLE,
            ) from exc
        except httpx.HTTPError as exc:
            raise WorkspaceBindError(
                f"the code exchange got no answer from FaultMaven: {exc}",
                reason=BindFailureReason.INTERRUPTED,
            ) from exc
        if resp.status_code != 200:
            try:
                refusal = resp.json()
            except ValueError:
                refusal = None
            raise WorkspaceBindError(
                f"FaultMaven refused the authorization code "
                f"({resp.status_code}): {self._error_detail(resp)}",
                reason=self._exchange_refusal(resp.status_code, refusal),
                status_code=resp.status_code,
                issued=self._issued_tokens(refusal),
            )
        try:
            body = resp.json()
        except ValueError as exc:
            # A 200 whose body is not JSON is a proxy or gateway page, not the
            # token endpoint. Typed like every other failure here so the caller
            # renders a page instead of a bare ValueError.
            raise WorkspaceBindError(
                f"code exchange returned a non-JSON body: {exc}",
                reason=BindFailureReason.OTHER_REFUSAL,
            ) from exc
        if not isinstance(body, dict):
            # Valid JSON, but not a token response: a list, a string, a null.
            raise WorkspaceBindError(
                "code exchange returned a JSON body that is not an object",
                reason=BindFailureReason.OTHER_REFUSAL,
            )
        return self._issued_tokens(body)

    @staticmethod
    def _exchange_refusal(status: int, body: Any) -> BindFailureReason:
        """The reason for a refused code exchange. Only RFC 6749's
        ``invalid_grant`` says the sign-in itself was not accepted."""

        grant_error = body.get("error") if isinstance(body, dict) else None
        if status in (400, 401) and grant_error == "invalid_grant":
            return BindFailureReason.SIGN_IN_REFUSED
        if status == 429 or status >= 500:
            return BindFailureReason.UNAVAILABLE
        return BindFailureReason.OTHER_REFUSAL

    @staticmethod
    def _issued_tokens(body: Any) -> tuple[str, str]:
        """A token body's ``(access, refresh)``; ``""`` for each one absent or
        not a string, and for a body that is not an object."""

        if not isinstance(body, dict):
            return "", ""
        access, refresh = body.get("access_token"), body.get("refresh_token")
        return (
            access if isinstance(access, str) else "",
            refresh if isinstance(refresh, str) else "",
        )

    def bind_workspace(
        self,
        *,
        admin_access_token: str,
        slack_team_id: str,
        team_name: str,
        assertion: str,
        slack_enterprise_id: str | None = None,
    ) -> WorkspaceBinding:
        """Bind a Slack workspace to a team, as the authenticated admin.

        The enterprise is taken from ``admin_access_token``'s own claim
        server-side; there is deliberately no way to name one here, so this
        cannot bind a workspace into a tenant the admin does not belong to
        (ADR-017 D6: the workspace is anchored to the *installer's* enterprise).

        The returned refresh token is the workspace service account's, issued
        once. The admin's bearer is a *parameter*, never stored on this client:
        it carries their full authority, far beyond this call, so it lives only
        as long as the caller's stack frame.
        """

        payload: dict[str, Any] = {
            "slack_team_id": slack_team_id,
            "team_name": team_name,
            # binding.sign_bind_assertion's, which the Cloud API verifies.
            "slack_workspace_assertion": assertion,
        }
        if slack_enterprise_id:
            payload["slack_enterprise_id"] = slack_enterprise_id

        try:
            resp = self._http.post(
                "/api/v1/admin/integrations/slack/workspaces",
                json=payload,
                headers=self._auth_header(admin_access_token),
            )
        except _NEVER_SENT as exc:
            raise WorkspaceBindError(
                f"could not reach FaultMaven to bind the workspace: {exc}",
                reason=BindFailureReason.UNREACHABLE,
            ) from exc
        except httpx.HTTPError as exc:
            raise WorkspaceBindError(
                f"the bind request got no answer from FaultMaven: {exc}",
                reason=BindFailureReason.INTERRUPTED,
            ) from exc

        if resp.status_code >= 400:
            code = resp.headers.get("x-error-code") or None
            raise WorkspaceBindError(
                f"FaultMaven refused the bind ({resp.status_code}, code {code}): "
                f"{self._error_detail(resp, withhold=assertion)}",
                reason=_bind_refusal(resp.status_code, code),
                status_code=resp.status_code,
            )

        # A redirect, or a 2xx that is not a JSON object carrying either field
        # the route returns, is not the route's answer (a proxy's page): it
        # proves nothing about whether the bind ran behind it.
        try:
            body = resp.json() if 200 <= resp.status_code < 300 else None
        except ValueError:
            body = None
        if not isinstance(body, dict) or not {"refresh_token", "team_id"} & body.keys():
            raise WorkspaceBindError(
                f"the bind got a {resp.status_code} that is not the route's answer",
                reason=BindFailureReason.UNEXPLAINED,
                status_code=resp.status_code,
            )

        # Past this point the server has created the account, the team and the
        # memberships, and minted a once-only credential. A re-run of the
        # install issues a fresh one, but an answer this agent cannot use would
        # come back the same, so every field the caller depends on is checked
        # here, where the error can still name what happened.
        missing = [
            name
            for name in ("refresh_token", "team_id")
            if not (isinstance(body.get(name), str) and body[name])
        ]
        if missing:
            raise WorkspaceBindError(
                "The workspace was created in FaultMaven, but its response was "
                f"missing {', '.join(missing)} (or not a string), so it cannot be "
                "used here. An administrator must re-issue the workspace credential.",
                reason=BindFailureReason.RESPONSE_UNUSABLE,
                status_code=resp.status_code,
            )
        refresh = body["refresh_token"]

        # The tenant is read from the CREDENTIAL, not from a field beside it:
        # the ``enterprise_id`` claim on the service account's own refresh token
        # is what ``/auth/refresh`` will re-mint on every renewal, and therefore
        # exactly what ``_assert_expected_enterprise`` compares each access
        # token against. A body field would be a second source for one fact,
        # and the two disagreeing is precisely the misroute the assertion
        # exists to catch. Refusing a credential whose claim cannot be read
        # fails the bind loudly rather than storing a row nothing can check.
        fm_enterprise_id = _enterprise_claim(refresh)
        if not fm_enterprise_id:
            raise WorkspaceBindError(
                "The workspace was created in FaultMaven, but the credential it "
                "issued names no enterprise, so this agent cannot tell which "
                "tenant the workspace was admitted to — and will not guess. An "
                "administrator must re-issue the workspace credential.",
                reason=BindFailureReason.RESPONSE_UNUSABLE,
                status_code=resp.status_code,
            )
        return WorkspaceBinding(
            # The Slack workspace id is OURS — the one the completed install
            # established — not whatever the server echoes. They should agree;
            # if they ever did not, storing the echo would file the credential
            # under a key no Slack event ever looks up.
            slack_team_id=slack_team_id,
            fm_enterprise_id=fm_enterprise_id,
            team_id=body.get("team_id", ""),
            team_name=body.get("team_name", team_name),
            service_account_username=body.get("service_account_username", ""),
            refresh_token=refresh,
            account_created=bool(body.get("account_created")),
            team_created=bool(body.get("team_created")),
        )

    def revoke_token(self, token: str, *, token_type_hint: str) -> bool:
        """Revoke a token, returning whether the server confirmed it.

        Best-effort by contract, but the two tokens differ in how much a failure
        matters: an access token dies on its own within minutes, while a live
        refresh token is a standing org-admin credential. Callers log the first
        and shout about the second.
        """

        if not token:
            return True
        try:
            resp = self._http.post(
                "/api/v1/auth/oauth/revoke",
                json={
                    "token": token,
                    "token_type_hint": token_type_hint,
                    "client_id": self._oauth_client_id,
                },
            )
        except httpx.HTTPError as exc:
            logger.warning("Token revocation request failed: %s", exc)
            return False
        return resp.status_code < 400

    # -- core calls ---------------------------------------------------------
    def create_case(
        self,
        *,
        title: str | None = None,
        initial_message: str | None = None,
        team_id: str | None = None,
    ) -> str:
        """Create a case and return its ``case_id``.

        ``initial_message`` is supported but unused by the Slack agent (see the
        module docstring) — the first turn carries the user's text.

        ``team_id`` selects the Slack workspace whose service account owns the
        case. The owner decides both the enterprise the case lands in and, via
        that account's team membership, who it auto-shares to (ADR-017 D6) — so
        passing the wrong one is a tenancy error, not a labelling one.
        """

        self._refuse_if_stopping()
        cred = self._credential_for(team_id)
        body: dict[str, Any] = {"title": title}
        if initial_message is not None:
            body["initial_message"] = initial_message
        try:
            resp = self._post("/api/v1/cases", cred=cred, json=body)
        except httpx.TimeoutException as exc:
            raise FaultMavenTimeoutError(
                f"create_case timed out after {self._timeout}s"
            ) from exc
        except httpx.HTTPError as exc:
            raise FaultMavenError(f"create_case failed: {exc}") from exc
        self._raise_for_status(resp, "create_case")

        case_id = resp.json().get("case_id")
        if not case_id:
            raise FaultMavenError("create_case response had no case_id")
        return case_id

    def submit_turn(
        self,
        case_id: str,
        *,
        idempotency_key: str,
        requester: str | None,
        query: str | None = None,
        pasted_content: str | None = None,
        files: list[tuple[str, bytes, str]] | None = None,
        intent_type: str | None = None,
        intent_data: dict[str, Any] | None = None,
        input_type: str | None = None,
        source_url: str | None = None,
        observed_at: str | None = None,
        query_source: str | None = None,
        team_id: str | None = None,
        on_waiting: Callable[[], None] | None = None,
    ) -> TurnResult:
        """Submit one turn (multipart) and return the normalized result.

        ``files`` items are ``(filename, content, content_type)`` tuples.

        ``observed_at`` is an ISO-8601 instant saying when ``pasted_content``
        was observed — distinct from when it was submitted. The backend
        defaults to submission time when it is absent, which reads a
        two-hour-old alert as current.

        ``query_source`` says who wrote ``query`` (:data:`QUERY_SOURCES`). None
        or ``""`` sends no field, which core reads as typed (core reads an
        empty field as typed too). Any other value raises
        :class:`FaultMavenError` before anything is sent.

        ``requester`` is the turn's opaque ordering key
        (``listeners._turn.requester_for``), sent as :data:`REQUESTER_HEADER`
        on every attempt, the re-auth re-POST included; None sends no header.
        Required, with no default, so a caller says which it means: a new
        surface that forgets it fails at once rather than sending turns that
        name nobody.

        ``idempotency_key`` names this ONE logical turn (one Slack message,
        click or shortcut invocation) and rides on every attempt at it. It is
        required, with no default, because an unkeyed turn cannot be recovered:
        the backend answers a retry with the committed turn only when the retry
        carries the key the turn committed under.

        **Recovery.** An attempt whose outcome is unknown — the client timed
        out, a gateway answered an unlabelled 502/504, the API answered 500
        ``TURN_OUTCOME_UNKNOWN`` or an uncoded 500, or the connection dropped after the body was sent — usually means the turn is still running or
        has already committed. Instead of giving up, the same request is re-sent under the
        same key until the backend answers with the turn, for at most
        ``turn_recovery_seconds`` in all:

        - ``200`` is the answer; with ``X-Idempotency-Replayed`` it is the turn
          an earlier attempt committed.
        - ``409 TURN_IN_PROGRESS``: an earlier attempt is still running. Wait
          ``Retry-After`` (clamped to a poll interval), then ask again.
        - ``409 CASE_VERSION_CONFLICT`` while recovering: without a claim store
          a re-send can run beside the first attempt and lose to it; the next
          attempt replays. Re-sent once; a second one is the ordinary conflict.
        - a labelled ``504`` commits nothing (contract 12.4.0), and clears the
          doubt about earlier attempts. ``REQUEST_TIMEOUT`` (the turn used its
          whole ceiling on this input; no ``Retry-After``) is final at once: the
          same input likely does it again, so the user decides whether to retry.
          ``LLM_TIMEOUT`` (a transient provider timeout) is re-sent after its
          ``Retry-After`` (clamped to a poll interval), twice at most. A re-send
          is a fresh, charged run, so it starts only if a whole attempt still
          fits in the bound. Any other labelled 504 is final. Whatever ends
          these is raised as :class:`FaultMavenNothingCommittedError`.
        - a ``500`` labelled ``TURN_OUTCOME_UNKNOWN``, or carrying no code, on
          any attempt: the outcome is unknown. The route labels a turn whose
          COMMIT failed without the database saying it rolled back, or whose
          answer failed after the commit (contract 15.1.0); an uncoded 500
          failed outside the route and says nothing. Re-sent under the key
          after ``Retry-After`` (clamped) or the backoff, twice at most
          (:data:`_SERVER_ERROR_RESENDS`); after that, the unknown outcome is
          raised. A 500 with any other code committed nothing: on a first
          attempt it is mapped like any coded refusal (below); while an earlier
          attempt may have committed it is no answer about that one, and is
          re-sent under the same cap.
        - a ``503`` (coded or not), or any other uncoded 5xx, while recovering:
          the backend is overloaded, restarting or without its database, which
          says nothing about the turn (every 503 the route answers commits
          nothing, ``DATABASE_UNAVAILABLE`` included). Keep asking, after
          ``Retry-After`` (clamped) or the backoff.
        - a 429 while recovering (the rate limiter, or the daily turn cap) says
          nothing about the turn either. Its ``Retry-After`` is when an ask is
          admitted, so it is waited as stated; one that outlasts the bound ends
          the loop at once with the unknown outcome, carrying the cap
          (``turn_cap``) when that was the refusal.
        - anything else is mapped as it always was on a first attempt. While an
          earlier attempt may have committed the turn (a transport loss, a
          client timeout, an unlabelled gateway 502/504, a
          ``TURN_OUTCOME_UNKNOWN`` or uncoded 500, a claim still held),
          only an answer about the turn itself ends the loop with its own class
          (see :data:`_DEFINITIVE_WHILE_RECOVERING`); any other refusal raises
          the unknown outcome. When no earlier attempt can have committed (none
          yet, or a labelled 504 since), a refusal is the real answer and
          surfaces as itself: a coded non-2xx (a 500 included, unless it is
          ``TURN_OUTCOME_UNKNOWN``) is the app's own answer and commits
          nothing, so a coded 502 (``LLM_PROVIDER_ERROR``) or 500
          (``SERVICE_ERROR``) is a :class:`FaultMavenAPIError`, not a gateway
          timeout. A 404 is :class:`CaseNotFoundError` only when labelled
          ``CASE_NOT_FOUND`` (contract 15.0.0).

        A wait that would run to the bound is cut short to leave one last ask
        (:data:`_LAST_ASK_SECONDS`), so a turn that committed during it is still
        answered by its replay.

        The per-attempt cap and the bound come from :meth:`turn_timing` (the
        backend's published turn bound plus a margin, or the configured
        fallback); the last attempt's cap is what remains of the bound, the 401 re-auth re-POST included. The bound
        is approximate, not exact: token acquisition and renewal count against
        it but are never cut short by it (a rotation must not be abandoned
        mid-flight), and ``httpx`` applies its timeout per phase (connect,
        write, each read), not to the request as a whole.

        ``on_waiting`` is called at most once, when the first re-send is
        decided, so a surface can tell the user the turn is taking longer than
        usual. It must not raise; if it does, the failure is logged and the turn
        goes on. When the bound runs out (or the process starts shutting down)
        the last unknown outcome is raised as :class:`FaultMavenTimeoutError`
        (or, if the last answer was a labelled 504,
        :class:`FaultMavenNothingCommittedError`). A turn whose first attempt
        has not been sent when shutdown begins is not sent at all: a plain
        :class:`FaultMavenError`, since nothing can have committed.
        """

        form: dict[str, str] = {}
        # ``None`` means "no query was given"; ``""`` is an EMPTY turn sent on
        # purpose (a bare @mention on an investigation thread — the backend
        # answers it with a state-aware orientation, contract >= 2.8.0). The
        # field travels so the guard below sees a turn with content.
        if query is not None:
            form["query"] = query
        if pasted_content:
            form["pasted_content"] = pasted_content
        if intent_type:
            form["intent_type"] = intent_type
        if intent_data is not None:
            form["intent_data"] = json.dumps(intent_data)
        if input_type:
            form["input_type"] = input_type
        if source_url:
            form["source_url"] = source_url
        if observed_at:
            form["observed_at"] = observed_at

        # Built once and re-sent as is: every attempt must carry the same bytes,
        # files included, or the backend fingerprints it as a different turn
        # and refuses the key (IDEMPOTENCY_KEY_REUSE).
        file_parts = (
            [("files", (name, content, ctype)) for name, content, ctype in files]
            if files
            else None
        )

        if not form and not file_parts:
            raise FaultMavenError(
                "a turn needs at least one of query / pasted_content / files"
            )
        # Added after the guard: it describes the query, it is not content.
        if query_source:
            if query_source not in QUERY_SOURCES:
                raise FaultMavenError(f"unknown query_source {query_source!r}")
            form["query_source"] = query_source

        cred = self._credential_for(team_id)
        # The one headers dict every attempt and ``_post``'s re-auth re-POST
        # send, so the requester rides on all of them.
        headers = {"Idempotency-Key": idempotency_key}
        if requester:
            headers[REQUESTER_HEADER] = requester
        # Checked before the capabilities probe, and again after the probe and
        # the token, either of which can take a request's timeout; see
        # :meth:`_refuse_if_stopping`.
        self._refuse_if_stopping()
        attempt_seconds, recovery_seconds = self.turn_timing()
        deadline = self._clock() + recovery_seconds
        # The first attempt's token, fetched here rather than inside ``_post``
        # so that a renewal or dev-login is behind the check below; ``_post``
        # then finds it cached. It counts against the bound (``deadline`` is
        # already set), and a failure surfaces as it did from the first
        # attempt: token acquisition raises only FaultMavenError, which that
        # attempt never caught.
        self._current_token(cred)
        self._refuse_if_stopping()
        # The last attempt whose outcome is unknown, raised if the loop ends
        # without an answer. None until the first such attempt: before it, a
        # failure that never reached the backend is safe to report as retryable.
        pending: FaultMavenTimeoutError | FaultMavenNothingCommittedError | None = None
        # Can an EARLIER attempt have committed this turn? Set by a transport
        # loss, a client timeout, an unlabelled gateway 502/504, a
        # TURN_OUTCOME_UNKNOWN or uncoded 500, or a claim still held; cleared by a labelled 504, which says the backend ran it and
        # committed nothing. While it is False a refusal is the real answer.
        maybe_committed = False
        backoff = _RECOVERY_BACKOFF_FIRST_SECONDS
        version_conflicts = 0
        request_timeouts = 0
        llm_timeouts = 0
        server_errors = 0
        # Set when this attempt was answered by a labelled 504: the next attempt
        # is a fresh, charged run, and starts only if a whole attempt fits.
        fresh_run_next = False
        # Set once a wait was cut short at the bound for the last ask.
        last_ask = False
        notified = False

        while True:
            # Each attempt is capped at the request timeout, and the last one at
            # what is left of the bound.
            timeout = max(0.0, min(attempt_seconds, deadline - self._clock()))
            # Seconds to wait before the next attempt, when this one is retried.
            wait = 0.0
            fresh_run_next = False
            try:
                resp, polled = self._send_turn(
                    case_id, cred, form, file_parts, headers,
                    attempt_deadline=self._clock() + timeout,
                )
            except httpx.TimeoutException as exc:
                # The backend may still complete (and commit) this turn.
                pending = _unknown_outcome(
                    f"submit_turn timed out after {timeout:.0f}s; the turn may "
                    "still complete on the backend",
                    exc,
                )
                maybe_committed = True
                wait, backoff = backoff, _next_backoff(backoff)
            except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
                # The full request body was already sent and we failed while
                # reading the RESPONSE, so the backend may have committed this
                # turn — the same unknown outcome as a read timeout. NOTE: a
                # write-phase failure (WriteError) means the body never fully
                # landed, so THIS attempt did not commit; it is handled below.
                pending = _unknown_outcome(
                    f"submit_turn lost the connection after sending ({exc}); "
                    "the turn may still complete on the backend",
                    exc,
                )
                maybe_committed = True
                wait, backoff = backoff, _next_backoff(backoff)
            except FaultMavenTimeoutError as exc:
                # The 202 poll, or the re-authentication, ran out of this
                # attempt's time.
                pending = exc
                maybe_committed = True
                wait, backoff = backoff, _next_backoff(backoff)
            except httpx.HTTPError as exc:
                # The request never reached the backend (refused, reset
                # mid-upload). On a first attempt nothing ran, so a retry is
                # safe and that is what the user is told. While recovering, an
                # EARLIER attempt may have committed, so the outcome stays
                # unknown and the loop keeps asking (a backend mid-restart
                # refuses connections for a while).
                if not maybe_committed:
                    raise FaultMavenError(f"submit_turn failed: {exc}") from exc
                wait, backoff = backoff, _next_backoff(backoff)
            else:
                if resp.is_success:
                    return self._turn_result(resp, case_id)
                code = resp.headers.get("x-error-code")
                if resp.status_code == 504 and code:
                    # A labelled 504 commits nothing (contract 12.4.0). Whether
                    # it is asked again depends on what it says about the input.
                    maybe_committed = False
                    retry_after = None
                    if code == _REQUEST_TIMEOUT_CODE:
                        # The turn used its whole ceiling on this input: no
                        # Retry-After, and the same input likely does again, so
                        # it is not re-sent automatically.
                        request_timeouts += 1
                        kind, resends = "request_timeout", request_timeouts
                        limit = _REQUEST_TIMEOUT_RESENDS
                        text = "HTTP 504 REQUEST_TIMEOUT"
                    elif code == _LLM_TIMEOUT_CODE:
                        # Transient and not the input's fault: asked again at
                        # the pace the API names.
                        llm_timeouts += 1
                        kind, resends = "llm_timeout", llm_timeouts
                        limit = _LLM_TIMEOUT_RESENDS
                        text = "HTTP 504 LLM_TIMEOUT"
                        retry_after = self._retry_after(resp)
                    else:
                        kind, resends, limit = "coded_504", 1, 0
                        text = f"HTTP 504 {code}"
                    pending = FaultMavenNothingCommittedError(
                        f"submit_turn ran out of time on the backend ({text}); "
                        "nothing of it committed",
                        kind=kind,
                    )
                    if resends > limit:
                        raise pending
                    if kind == "llm_timeout":
                        wait, backoff = _resend_wait(retry_after, backoff)
                    fresh_run_next = True
                elif resp.status_code in (502, 504) and not code:
                    # A gateway timed out on an upstream it had forwarded to:
                    # the turn may be running, or committed, behind it.
                    pending = FaultMavenTimeoutError(
                        f"submit_turn hit a gateway timeout (HTTP "
                        f"{resp.status_code}); the turn may still complete on "
                        "the backend"
                    )
                    maybe_committed = True
                    wait, backoff = backoff, _next_backoff(backoff)
                elif resp.status_code == 409 and code == _TURN_IN_PROGRESS_CODE:
                    pending = FaultMavenTimeoutError(
                        "submit_turn: the turn is still in progress on the "
                        "backend (409 TURN_IN_PROGRESS)"
                    )
                    maybe_committed = True
                    wait = _in_progress_poll_seconds(self._retry_after(resp))
                elif (
                    resp.status_code == 409
                    and code == _VERSION_CONFLICT_CODE
                    and maybe_committed
                    and version_conflicts == 0
                ):
                    # A re-send that ran beside the attempt it recovers, with no
                    # claim to stop it, and lost the case version to it: the
                    # next attempt is answered from that attempt's receipt.
                    version_conflicts += 1
                elif maybe_committed and resp.status_code == 429:
                    # Refused for now (the rate limiter, or the daily turn cap):
                    # that says nothing about the attempt being recovered, which
                    # may have committed. Its Retry-After is when an ask will be
                    # admitted, not a poll hint, so it is waited as stated; one
                    # that outlasts the bound means no ask can be admitted within
                    # it, so the loop ends now rather than polling refusals.
                    retry_after = self._retry_after(resp)
                    if retry_after is None:
                        wait, backoff = backoff, _next_backoff(backoff)
                    elif retry_after >= deadline - self._clock():
                        try:
                            self._raise_turn_error(resp, case_id, polled=polled)
                        except TurnCapExceededError as cap:
                            raise FaultMavenTimeoutError(
                                str(pending), turn_cap=cap
                            ) from cap
                        except FaultMavenError as error:
                            raise pending from error
                    else:
                        wait = float(max(retry_after, _IN_PROGRESS_POLL_MIN_SECONDS))
                elif resp.status_code == 500 and (
                    not code or code == _TURN_OUTCOME_UNKNOWN_CODE or maybe_committed
                ):
                    # The turn may have committed (contract 15.1.0,
                    # faultmaven#2813): its COMMIT failed without the database
                    # saying it rolled back, or answering it failed after the
                    # commit. A 500 with no code failed outside the route (a
                    # middleware, the response's serialization), possibly after
                    # a commit. A re-send under the key is answered from the
                    # receipt if it did, and runs the turn once if it did not.
                    # While an earlier attempt may have committed, a coded 500
                    # is no answer about it (it can fail before the receipt
                    # lookup), so it keeps the recovery going too, as a coded
                    # 503 does, under the same cap. Any other coded 500
                    # committed nothing and falls through to the coded
                    # refusals below.
                    server_errors += 1
                    pending = FaultMavenTimeoutError(
                        "submit_turn: the backend failed (HTTP 500"
                        f"{' ' + code if code else ''}); the turn may have "
                        "committed",
                        server_error=True,
                    )
                    maybe_committed = True
                    if server_errors > _SERVER_ERROR_RESENDS:
                        raise pending
                    wait, backoff = _resend_wait(self._retry_after(resp), backoff)
                elif maybe_committed and (
                    resp.status_code == 503
                    or (resp.status_code >= 500 and not code)
                ):
                    # A backend that is overloaded, restarting or without its
                    # database says nothing about the attempt being recovered,
                    # which may have committed: keep asking, at the pace it asks
                    # for. A coded 503 is the route's own "nothing of THIS
                    # request committed" (DATABASE_UNAVAILABLE and the rest),
                    # which is no answer about the earlier attempt either.
                    wait, backoff = _resend_wait(self._retry_after(resp), backoff)
                else:
                    try:
                        self._raise_turn_error(resp, case_id, polled=polled)
                    except FaultMavenError as error:
                        if not maybe_committed or _is_definitive(error):
                            raise
                        # A later attempt's refusal is not an answer about the
                        # turn: an earlier attempt may have committed it. The
                        # outcome stays unknown, so that is what is raised.
                        raise pending from error

            # Retry: the same request, under the same key.
            remaining = deadline - self._clock()
            if remaining <= 0 or self._stopping.is_set():
                raise pending
            if fresh_run_next and remaining - wait < attempt_seconds:
                # A re-send after a labelled 504 is a fresh, charged run. Do not
                # launch one the bound will cut off: end with what the backend said.
                raise pending
            if wait >= remaining:
                # The wait would run to the bound and leave no time to ask how
                # it ended, so a turn that committed during it would be reported
                # as unknown when a re-send under its key replays it. Cut it
                # short for one last ask, made once.
                if last_ask:
                    raise pending
                last_ask = True
                wait = max(0.0, remaining - _LAST_ASK_SECONDS)
            if not notified and on_waiting is not None:
                notified = True
                _notify_waiting(on_waiting)
            logger.info(
                "Re-sending turn on case %s under its key in %.0fs (%s)",
                case_id, wait, pending,
            )
            if wait > 0 and self._wait(wait):
                raise pending  # shutting down: stop between attempts
            if deadline - self._clock() <= 0:
                raise pending

    def _refuse_if_stopping(self) -> None:
        """Refuse to START a turn once shutdown has begun.

        :meth:`begin_shutdown` stops re-sends at an attempt boundary, but a turn
        still doing its pre-attempt work at that moment would otherwise send its
        first attempt into the drain, which outlasts only an attempt already in
        flight: the kill would land mid-turn and strand the thread's
        placeholder. So this runs at the top of :meth:`create_case` (no case
        is opened for a turn that would be refused), and in
        :meth:`submit_turn` before the capabilities probe and again after the
        probe and the first attempt's token, just before that attempt is sent.
        Nothing has been sent, so nothing can have committed, and this is a
        plain :class:`FaultMavenError`, never the timeout's "may have gone
        through": the surface answers it with "restarting, resend it in a
        minute".
        """

        if self._stopping.is_set():
            raise FaultMavenError(
                "turn not started: the agent is shutting down"
            )

    def _send_turn(
        self,
        case_id: str,
        cred: _Credential,
        form: dict[str, str],
        file_parts: list | None,
        headers: dict[str, str],
        *,
        attempt_deadline: float,
    ) -> tuple[httpx.Response, bool]:
        """One attempt at a turn: the POST, and the 202 poll if one is asked
        for. Returns the final response and whether it came from the poll.

        ``attempt_deadline`` (on :attr:`_clock`) bounds the whole attempt: the
        POST, its 401 re-auth re-POST and the poll all share it.
        """

        resp = self._post(
            f"/api/v1/cases/{case_id}/turns",
            cred=cred,
            data=form,
            files=file_parts,
            headers=headers,
            deadline=attempt_deadline,
        )
        # The current backend answers turns synchronously (200). The 202 +
        # Location poll is kept as a forward-compatible safety net only. The
        # poll's deadline is on wall time (it sleeps for real), so it is the
        # attempt's remainder carried over to that clock.
        if resp.status_code == 202:
            left = max(0.0, attempt_deadline - self._clock())
            return (
                self._poll(
                    resp.headers.get("Location", ""),
                    cred=cred,
                    deadline=time.monotonic() + left,
                ),
                True,
            )
        return resp, False

    def _raise_turn_error(
        self, resp: httpx.Response, case_id: str, *, polled: bool
    ) -> None:
        """Map a final non-2xx turn response onto the typed exceptions. Always
        raises."""

        # A 404 means "case deleted" only on the turn POST itself, and only
        # labelled ``CASE_NOT_FOUND`` (contract 15.0.0). A 404 from the polled
        # Location URL is the STATUS resource expiring/moving, and an
        # unlabelled one is something else's (inside the case, or a proxy's):
        # the case may be alive, so neither may evict the caller's mapping.
        try:
            self._raise_for_status(
                resp, "submit_turn", not_found_is_case=not polled
            )
        except FaultMavenAPIError as exc:
            # No status-keyed "may have committed" arm here. The unlabelled
            # gateway 502/504 and the 500s that may have committed
            # (``TURN_OUTCOME_UNKNOWN`` or no code, contract 15.1.0) are
            # answered in ``submit_turn`` before this is called, and every 504
            # the app labels too; what is left with a 5xx is coded, so the
            # app's own answer, and commits nothing. A coded 502 (``LLM_PROVIDER_ERROR``: the AI provider refused
            # the request) used to be raised here as a gateway timeout, which
            # told the user the turn might still complete and offered no retry.
            if isinstance(exc, FaultMavenRateLimitError) and exc.code == _TURN_CAP_CODE:
                raise TurnCapExceededError(
                    str(exc),
                    detail=exc.detail,
                    retry_after=exc.retry_after,
                    code=exc.code,
                ) from exc
            if exc.status_code == 503 and exc.code == _CASE_ARCHIVE_IN_PROGRESS_CODE:
                raise CaseArchiveInProgressError(
                    str(exc), status_code=503, detail=exc.detail, code=exc.code
                ) from exc
            if exc.status_code == 409:
                # Several unrelated conflicts share this status, and they need
                # different advice. The labelled ones are matched by label, and
                # the terminal-case rejection is matched by its
                # ``CASE_TERMINAL`` label — not by "isn't a code we know". Other middleware emits labelled
                # 409s on this path (the deduplication middleware sends
                # ``DUPLICATE_REQUEST`` + ``Retry-After``, and it skips only
                # multipart, so a text-only turn is in scope); treating those as
                # terminal would tell a user with a live case that their
                # investigation is closed. Anything labelled but unrecognized
                # falls through to the generic 4xx handling, which is the honest
                # answer for a conflict we don't model.
                #
                # Matching the prose of ``detail`` for "closed" instead would
                # break on any rewording of a message we don't own.
                error_code = resp.headers.get("x-error-code")
                if error_code == _CASE_ARCHIVED_CODE:
                    raise CaseArchivedError(
                        str(exc), case_id=case_id, detail=exc.detail
                    ) from exc
                # The labels are authoritative wherever they appear, so they are
                # honored on the polled path too — an async turn that hits an
                # OCC conflict mid-execution must still be re-sendable.
                labelled = {
                    _VERSION_CONFLICT_CODE: CaseVersionConflictError,
                    _KEY_REUSE_CODE: IdempotencyKeyReuseError,
                    _REPLAY_UNAVAILABLE_CODE: IdempotencyReplayUnavailableError,
                    _CASE_TERMINAL_CODE: CaseTerminalError,
                    _CASE_DELETE_IN_PROGRESS_CODE: CaseDeleteInProgressError,
                }.get(error_code or "")
                if labelled is not None:
                    raise labelled(
                        str(exc), status_code=409, detail=exc.detail, code=exc.code
                    ) from exc
                # An unlabelled 409 is not a terminal case (every terminal 409
                # is labelled since 12.3.0): generic handling below.
            raise
        # Reached only for a status that is neither 2xx nor an error (a 1xx or
        # 3xx httpx did not follow): no turn to render.
        raise FaultMavenAPIError(
            f"submit_turn failed: HTTP {resp.status_code}",
            status_code=resp.status_code,
        )

    def _turn_result(self, resp: httpx.Response, case_id: str) -> TurnResult:
        """The committed turn behind a 2xx, replayed or not."""

        # Status was 2xx here — the turn committed. Parsing must NEVER raise
        # past this point (a JSONDecodeError from a 200 non-JSON body, or a
        # scalar where a list is expected, would surface as a "try again" on a
        # committed turn); degrade to an empty body the tolerant parser renders.
        result = self._parse_turn(self._json_or_empty(resp))
        if resp.headers.get(_REPLAYED_HEADER, "").lower() == "true":
            result.replayed = True
            logger.info(
                "Turn on case %s answered from its receipt (committed earlier)",
                case_id,
            )
        return result

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def _json_or_empty(resp: httpx.Response) -> dict[str, Any]:
        """The body as a dict, or ``{}`` for a non-JSON / non-object body.

        Used only after a 2xx (the turn committed): a committed turn must always
        render *something*, never raise a parse error into a retry-advising path.
        """

        try:
            body = resp.json()
        except ValueError:
            return {}
        return body if isinstance(body, dict) else {}

    def _poll(
        self, location: str, *, cred: _Credential, deadline: float | None = None
    ) -> httpx.Response:
        """Poll an async-turn ``Location`` until it returns a result.

        ``deadline`` (monotonic) is the whole TURN's budget — set by
        submit_turn before its POST, so POST time plus polling never exceeds
        the configured single-turn bound. Both the inter-poll sleep and each
        GET's timeout are clamped to what remains.
        """

        if not location:
            raise FaultMavenError("202 response without a Location header")
        if deadline is None:
            deadline = time.monotonic() + self._timeout

        token = self._current_token(cred)
        delay = 1.5
        reauthed = False
        while time.monotonic() < deadline:
            if delay:
                time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            remaining = max(1.0, deadline - time.monotonic())
            resp = self._http.get(
                location,
                headers=self._auth_header(token),
                timeout=min(self._timeout, remaining),
            )
            if (
                resp.status_code == 401
                and not reauthed
                and (
                    cred.refresh_token
                    or (cred.dev_login_username and not cred.token_is_preset)
                )
            ):
                # A token can expire mid-poll on a long async turn — a 15-minute
                # access token under the refresh grant as easily as a 1h
                # dev-login one. Re-acquire once, same as _post. The endpoint is
                # known-ready — retry immediately, don't burn budget sleeping.
                logger.info("token rejected (401) mid-poll; re-authenticating")
                token = self._reauth(cred, token)
                reauthed = True
                delay = 0.0
                continue
            if resp.status_code != 202:
                return resp
            delay = min(max(delay, 1.5) * 1.5, 10.0)
        raise FaultMavenTimeoutError("timed out polling for async turn result")

    @staticmethod
    def _parse_turn(body: dict[str, Any]) -> TurnResult:
        """Map a ``TurnResponse`` body onto :class:`TurnResult`, tolerantly."""

        response = (
            body.get("agent_response")
            or body.get("summary")
            or body.get("message")
            or "FaultMaven returned no message for this turn."
        )
        if not isinstance(response, str):
            # Schema drift (e.g. a structured message object) must degrade to
            # displayable text, not TypeError deep inside a render/fallback
            # path where it would strand the thread's placeholder.
            response = json.dumps(response, default=str)
        cause_assurance = body.get("cause_assurance")
        if not isinstance(cause_assurance, str):
            cause_assurance = None
        cause_overclaim = body.get("cause_overclaim")
        if not isinstance(cause_overclaim, bool):
            cause_overclaim = None
        return TurnResult(
            agent_response=response,
            case_state=body.get("case_state"),
            turn_number=_as_turn(body.get("turn_number")),
            investigation_turn=_as_turn(body.get("investigation_turn")),
            progress_made=bool(body.get("progress_made", False)),
            milestones_completed=_as_list(body.get("milestones_completed")),
            suggested_actions=_as_list(body.get("suggested_actions")),
            sources=[s for s in _as_list(body.get("sources")) if isinstance(s, dict)],
            cause_assurance=cause_assurance,
            cause_overclaim=cause_overclaim,
            raw=body,
        )
