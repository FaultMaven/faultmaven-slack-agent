"""FaultMaven API client — contract + auth resilience.

Uses httpx.MockTransport to stand in for the FaultMaven backend, so these tests
exercise the real request/response shaping without a live server.
"""

from __future__ import annotations

import json
import threading

import httpx
import pytest

from faultmaven.client import (
    CaseDeleteInProgressError,
    CaseNotFoundError,
    CaseTerminalError,
    CaseVersionConflictError,
    FaultMavenAPIError,
    FaultMavenClient,
    FaultMavenError,
    FaultMavenTimeoutError,
    TurnResult,
)
from tests._clock import FakeClock


def make_client(handler, *, token: str = "", dev: str = "") -> FaultMavenClient:
    client = FaultMavenClient("http://test", token=token, dev_login_username=dev)
    client._http = httpx.Client(
        base_url="http://test", transport=httpx.MockTransport(handler)
    )
    # A turn whose outcome is unknown is re-sent until the recovery bound runs
    # out; on the fake clock that takes no wall time.
    FakeClock().install(client)
    return client


# -- create_case --------------------------------------------------------------
def test_create_case_sends_json_body_without_initial_message():
    """Regression for the duplicate-opening-message bug: the agent must create
    the case with title only and NOT seed initial_message."""

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(201, json={"case_id": "c1", "state": "inquiry"})

    client = make_client(handler, token="tok")
    case_id = client.create_case(title=None)

    assert case_id == "c1"
    assert seen["method"] == "POST"
    assert seen["url"].endswith("/api/v1/cases")
    assert seen["body"] == {"title": None}  # no initial_message
    assert seen["auth"] == "Bearer tok"


def test_create_case_raises_when_no_case_id():
    client = make_client(lambda req: httpx.Response(201, json={}), token="tok")
    with pytest.raises(FaultMavenError, match="no case_id"):
        client.create_case(title=None)


# -- submit_turn --------------------------------------------------------------
def test_submit_turn_sends_form_fields():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        return httpx.Response(
            200,
            json={
                "agent_response": "looking into it",
                "turn_number": 1,
                "case_state": "investigating",
            },
        )

    client = make_client(handler, token="tok")
    result = client.submit_turn("c1", query="why down", pasted_content="ERR x", requester=None, idempotency_key="test-turn-key")

    assert isinstance(result, TurnResult)
    assert result.case_state == "investigating"
    assert "query" in seen["body"] and "why+down" in seen["body"]
    assert "pasted_content" in seen["body"]


def test_submit_turn_sends_observed_at_when_given():
    """When the pasted evidence was OBSERVED, distinct from when it was sent.
    Without it the backend stamps ingestion time and a stale alert reads live."""

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        return httpx.Response(200, json={"agent_response": "ok", "turn_number": 1})

    client = make_client(handler, token="tok")
    client.submit_turn(
        "c1",
        query="investigate",
        pasted_content="[FIRING:1] etcdInsufficientMembers",
        observed_at="2026-08-04T17:36:17+00:00", requester=None, idempotency_key="test-turn-key",
    )
    assert "observed_at" in seen["body"]
    assert "2026-08-04T17" in seen["body"]


def test_submit_turn_omits_observed_at_when_unknown():
    """Absent is the honest encoding of "we don't know"; the field must not be
    sent empty, which the backend would have to disambiguate."""

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        return httpx.Response(200, json={"agent_response": "ok", "turn_number": 1})

    client = make_client(handler, token="tok")
    client.submit_turn("c1", query="investigate", pasted_content="x", requester=None, idempotency_key="test-turn-key")
    assert "observed_at" not in seen["body"]


def test_submit_turn_multipart_when_files_present():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["ct"] = request.headers.get("content-type", "")
        seen["body"] = request.content
        return httpx.Response(200, json={"agent_response": "ok"})

    client = make_client(handler, token="tok")
    client.submit_turn("c1", query="see log", files=[("err.log", b"boom", "text/plain")], requester=None, idempotency_key="test-turn-key")

    assert seen["ct"].startswith("multipart/form-data")
    assert b"err.log" in seen["body"] and b"boom" in seen["body"]


def test_submit_turn_requires_at_least_one_input():
    client = make_client(lambda req: httpx.Response(200, json={}), token="tok")
    with pytest.raises(FaultMavenError, match="at least one"):
        client.submit_turn("c1", requester=None, idempotency_key="test-turn-key")


def test_submit_turn_sends_an_explicit_empty_query():
    """``query=""`` is an EMPTY turn on purpose (a bare @mention on a seeded
    thread; the backend answers with an orientation) — it must reach the wire,
    where ``query=None`` with nothing else still does not."""
    seen = {}

    def handler(req):
        seen["body"] = req.content
        return httpx.Response(200, json={})

    client = make_client(handler, token="tok")
    client.submit_turn("c1", query="", requester=None, idempotency_key="test-turn-key")
    assert b"query" in seen["body"]


def test_submit_turn_connection_lost_after_send_is_indeterminate():
    """A dropped connection AFTER the request is on the wire (the backend may
    have committed the turn) must raise the timeout/indeterminate class, not a
    generic error that would advise a blind re-send."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.RemoteProtocolError("peer closed connection", request=request)

    client = make_client(handler, token="tok")
    with pytest.raises(FaultMavenTimeoutError):
        client.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")


def test_submit_turn_connect_error_stays_retryable():
    """A ConnectError never reached the backend, so it is NOT indeterminate —
    it must remain a plain FaultMavenError (retry is safe)."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = make_client(handler, token="tok")
    with pytest.raises(FaultMavenError) as exc_info:
        client.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")
    assert not isinstance(exc_info.value, FaultMavenTimeoutError)


def test_submit_turn_write_error_stays_retryable():
    """A WriteError is a request-WRITE-phase failure — the body never fully
    landed, so the turn did NOT commit and a retry is safe (and needed). It must
    NOT be the indeterminate class, or the user would be told not to re-send a
    turn that never ran."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.WriteError("broken pipe", request=request)

    client = make_client(handler, token="tok")
    with pytest.raises(FaultMavenError) as exc_info:
        client.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")
    assert not isinstance(exc_info.value, FaultMavenTimeoutError)


def test_submit_turn_gateway_timeout_is_indeterminate():
    """A gateway 502/504 (upstream forwarded then timed out) may have committed
    the turn — the client maps it to the timeout/indeterminate class so the UI
    layer never has to inspect a status code to recognize 'maybe committed'."""

    for code in (502, 504):
        client = make_client(
            lambda req, c=code: httpx.Response(c, text="gateway"), token="tok"
        )
        with pytest.raises(FaultMavenTimeoutError):
            client.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")


def test_submit_turn_409_terminal_case_is_its_own_class():
    """The backend refuses evidence / status changes on a terminal (resolved or
    closed) case with a 409 labelled CASE_TERMINAL. It must not surface as a generic API error —
    the case is working as designed, not malfunctioning."""

    client = make_client(
        lambda req: httpx.Response(
            409,
            json={"detail": "Cannot submit new data to a closed case."},
            headers={"x-error-code": "CASE_TERMINAL"},
        ),
        token="tok",
    )
    with pytest.raises(CaseTerminalError) as exc:
        client.submit_turn("c1", query="x", pasted_content="log", requester=None, idempotency_key="test-turn-key")
    assert exc.value.status_code == 409
    # A terminal case still EXISTS — misclassifying it as gone would evict the
    # thread→case mapping and strand the concluded investigation.
    assert not isinstance(exc.value, CaseNotFoundError)


def test_submit_turn_409_version_conflict_is_not_mistaken_for_terminal():
    """Two unrelated conflicts share 409 on this endpoint and need OPPOSITE
    advice: an OCC conflict did not commit and should be re-sent, a terminal
    case never will. Each carries its own x-error-code (CASE_VERSION_CONFLICT vs CASE_TERMINAL), so
    each is matched positively."""

    client = make_client(
        lambda req: httpx.Response(
            409,
            json={"detail": "Case state changed while processing this turn."},
            headers={
                "x-error-code": "CASE_VERSION_CONFLICT",
                "x-expected-version": "4",
                "x-actual-version": "5",
            },
        ),
        token="tok",
    )
    with pytest.raises(CaseVersionConflictError) as exc:
        client.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")
    assert not isinstance(exc.value, CaseTerminalError)


def test_unlabelled_409_off_the_poll_path_is_not_claimed_terminal(no_poll_sleep):
    """"This case is terminal" is a claim about the turn POST. An unexpected 409
    from the polled STATUS resource says nothing about the case's lifecycle, so
    it must stay a generic API error — telling a user with a live case that it
    is closed would be worse than saying nothing. Mirrors the 404 discipline
    (not_found_is_case=not polled)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, headers={"Location": "/status/1"})
        return httpx.Response(409, json={"detail": "something else"})

    client = make_client(handler, token="tok")
    with pytest.raises(FaultMavenAPIError) as exc:
        client.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")
    assert not isinstance(exc.value, CaseTerminalError)
    assert exc.value.status_code == 409


def test_labelled_version_conflict_is_honored_even_when_polled(no_poll_sleep):
    """The header is authoritative wherever it appears: an async turn that hits
    an OCC conflict during execution must still be re-sendable, not fall to the
    generic 'won't help'."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, headers={"Location": "/status/1"})
        return httpx.Response(
            409,
            json={"detail": "Case state changed while processing this turn."},
            headers={"x-error-code": "CASE_VERSION_CONFLICT"},
        )

    client = make_client(handler, token="tok")
    with pytest.raises(CaseVersionConflictError):
        client.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")


def test_409_labelled_with_some_other_code_is_never_called_terminal():
    """The terminal case is identified by the header being ABSENT, not by "isn't
    the OCC code". Other middleware emits labelled 409s on this path — the
    deduplication middleware sends DUPLICATE_REQUEST + Retry-After, and it skips
    only multipart, so a text-only turn is in scope. Calling that terminal would
    tell a user with a perfectly live case that their investigation is closed."""

    client = make_client(
        lambda req: httpx.Response(
            409,
            json={"message": "Duplicate request"},
            headers={"x-error-code": "DUPLICATE_REQUEST", "Retry-After": "5"},
        ),
        token="tok",
    )
    with pytest.raises(FaultMavenAPIError) as exc:
        client.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")
    assert not isinstance(exc.value, CaseTerminalError)
    assert not isinstance(exc.value, CaseVersionConflictError)
    assert not isinstance(exc.value, CaseDeleteInProgressError)
    assert exc.value.status_code == 409


def test_submit_turn_409_discrimination_does_not_read_the_detail_prose():
    """The split must survive the backend rewording a message we don't own: a
    version conflict whose detail says nothing about versions is still routed by
    its header, and a terminal 409 phrased any way at all still routes by its
    CASE_TERMINAL label."""

    conflict = make_client(
        lambda req: httpx.Response(
            409,
            json={"detail": "unexpected wording"},
            headers={"x-error-code": "CASE_VERSION_CONFLICT"},
        ),
        token="tok",
    )
    with pytest.raises(CaseVersionConflictError):
        conflict.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")

    terminal = make_client(
        lambda req: httpx.Response(
            409,
            json={"detail": "unexpected wording"},
            headers={"x-error-code": "CASE_TERMINAL"},
        ),
        token="tok",
    )
    with pytest.raises(CaseTerminalError):
        terminal.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")


def test_submit_turn_200_non_json_body_degrades_not_raises():
    """A committed (200) turn whose body isn't JSON (e.g. a proxy HTML page)
    must render a fallback, never raise a parse error into a 'try again' path."""

    client = make_client(
        lambda req: httpx.Response(200, text="<html>proxy</html>"), token="tok"
    )
    result = client.submit_turn("c1", query="x", requester=None, idempotency_key="test-turn-key")
    assert isinstance(result, TurnResult)
    assert result.agent_response  # non-empty fallback, no exception


def test_parse_turn_tolerates_scalar_list_fields():
    """Schema drift shipping a scalar where a list is expected must not
    TypeError on a committed turn (list(5) would)."""

    result = FaultMavenClient._parse_turn(
        {"agent_response": "a", "milestones_completed": 5, "suggested_actions": True, "sources": 7}
    )
    assert result.milestones_completed == []
    assert result.suggested_actions == []
    assert result.sources == []


def test_parse_turn_keeps_the_sources_a_reply_cites():
    source = {"type": "knowledge_base", "content": "…", "metadata": {"title": "Redis OOM"}}
    result = FaultMavenClient._parse_turn({"agent_response": "a", "sources": [source, "junk"]})
    assert result.sources == [source]


# -- health -------------------------------------------------------------------
def test_health_hits_top_level_endpoint_without_auth():
    """The preflight probe must use the app-wide /health (broad liveness), not
    the narrower /cases/health; it's public, so no token is required."""

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"status": "healthy"})

    client = make_client(handler)  # no token, no dev-login
    assert client.health() == {"status": "healthy"}
    assert seen["path"] == "/health"
    assert seen["auth"] is None  # unauthenticated


def test_health_raises_on_error_status():
    client = make_client(lambda req: httpx.Response(503, json={}))
    with pytest.raises(FaultMavenError, match="health check failed"):
        client.health()


def test_health_raises_on_non_json_body():
    """A 200 from a proxy/login page (HTML) must degrade to a clear error, not
    an unhandled JSONDecodeError escaping the httpx.HTTPError guard."""

    client = make_client(
        lambda req: httpx.Response(200, text="<html>login</html>")
    )
    with pytest.raises(FaultMavenError, match="non-JSON"):
        client.health()


def test_health_raises_on_non_dict_json():
    client = make_client(lambda req: httpx.Response(200, json=["healthy"]))
    with pytest.raises(FaultMavenError, match="not an object"):
        client.health()


# -- verify_auth --------------------------------------------------------------
def test_verify_auth_passes_on_200():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"username": "admin"})

    client = make_client(handler, token="tok")
    client.verify_auth()  # must not raise
    assert seen["path"] == "/api/v1/auth/me"
    assert seen["auth"] == "Bearer tok"


def test_verify_auth_flags_401_as_token_rejected():
    """The false-green guard: a preset-but-invalid token must surface as a 401,
    not pass silently (preflight keys on '401' in the message)."""

    client = make_client(lambda req: httpx.Response(401, json={}), token="stale")
    with pytest.raises(FaultMavenError, match="401"):
        client.verify_auth()


def test_verify_auth_inconclusive_on_other_status():
    # e.g. /auth/me missing on an older backend → inconclusive, not "rejected".
    client = make_client(lambda req: httpx.Response(404, json={}), token="tok")
    with pytest.raises(FaultMavenError, match="inconclusive"):
        client.verify_auth()


# -- auth resilience ----------------------------------------------------------
def test_401_triggers_single_reauth_and_retry():
    state = {"posts": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/dev-login"):
            return httpx.Response(200, json={"access_token": "fresh"})
        state["posts"] += 1
        if state["posts"] == 1:
            return httpx.Response(401, json={})
        return httpx.Response(201, json={"case_id": "c9"})

    client = make_client(handler, dev="admin")
    assert client.create_case(title=None) == "c9"
    assert state["posts"] == 2  # one 401, one successful retry


def test_reauth_converges_on_one_token_without_blanking():
    """Racing 401s may each re-login (a bounded PARALLEL herd — the login runs
    outside the lock, deliberately not serialized behind it, so a hung dev-login
    can't pile threads up N×timeout). What must hold: they converge on ONE token
    via CAS, and the token is never transiently blanked, so no thread sends the
    empty bearer."""

    lock = threading.Lock()
    logins = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/dev-login"):
            with lock:
                logins["n"] += 1
                n = logins["n"]
            return httpx.Response(200, json={"access_token": f"t{n}"})
        return httpx.Response(200, json={})

    client = make_client(handler, dev="admin")
    client._default.token = "stale"

    barrier = threading.Barrier(2)
    results: list[str] = []

    def go() -> None:
        barrier.wait()
        results.append(client._reauth(client._default, "stale"))

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(set(results)) == 1  # both racers converge on the same token
    assert client._default.token == results[0]  # and it's the one that got stored
    assert client._default.token not in ("", "stale")  # never blanked; stale replaced


def test_current_token_converges_without_blanking_under_concurrency():
    lock = threading.Lock()
    logins = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        with lock:
            logins["n"] += 1
            n = logins["n"]
        return httpx.Response(200, json={"access_token": f"t{n}"})

    client = make_client(handler, dev="admin")
    barrier = threading.Barrier(8)
    tokens: list[str] = []

    def go() -> None:
        barrier.wait()
        tokens.append(client._current_token(client._default))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(set(tokens)) == 1  # all converge on one stored token
    assert client._default.token == tokens[0]
    assert client._default.token != ""
    assert 1 <= logins["n"] <= 8  # bounded herd — never serialized, never unbounded


def test_dev_login_404_raises_clear_error():
    client = make_client(lambda req: httpx.Response(404, json={}), dev="admin")
    with pytest.raises(FaultMavenError, match="local auth mode"):
        client._dev_login("admin")


def test_startup_is_non_fatal_when_auth_unavailable():
    client = make_client(lambda req: httpx.Response(404, json={}), dev="admin")
    client.startup()  # must not raise
    assert client._default.token == ""


def test_ensure_token_errors_without_token_or_devlogin():
    client = make_client(lambda req: httpx.Response(200, json={}))
    with pytest.raises(FaultMavenError, match="no FAULTMAVEN_API_TOKEN"):
        client._ensure_token()


# -- response parsing ---------------------------------------------------------
def test_parse_turn_omits_hypotheses_and_confidence():
    """These are not part of TurnResponse; they must not be modeled as dead
    fields the renderer would advertise."""

    result = FaultMavenClient._parse_turn(
        {
            "agent_response": "a",
            "case_state": "inquiry",
            "hypotheses": ["h"],
            "confidence": 0.9,
            "milestones_completed": ["symptom_verified"],
            "suggested_actions": [{"type": "RUN", "payload": "ls"}],
        }
    )
    assert not hasattr(result, "hypotheses")
    assert not hasattr(result, "confidence")
    assert result.milestones_completed == ["symptom_verified"]
    assert result.suggested_actions == [{"type": "RUN", "payload": "ls"}]


def test_parse_turn_defaults_for_empty_body():
    result = FaultMavenClient._parse_turn({})
    assert result.agent_response  # non-empty fallback string
    assert result.milestones_completed == [] and result.suggested_actions == []
    # No cause stated → nothing to label.
    assert result.cause_assurance is None and result.cause_overclaim is None


def test_parse_turn_reads_cause_assurance():
    """The read-time assurance grade rides the turn body so the renderer can
    label the cause claim in agent_response (#572/INV-28)."""

    result = FaultMavenClient._parse_turn(
        {
            "agent_response": "The root cause is a connection pool exhaustion.",
            "case_state": "resolved",
            "cause_assurance": "mechanistic",
            "cause_overclaim": True,
        }
    )
    assert result.cause_assurance == "mechanistic"
    assert result.cause_overclaim is True


def test_parse_turn_tolerates_non_scalar_cause_fields():
    # Schema drift must degrade to None, never crash the render path.
    result = FaultMavenClient._parse_turn(
        {"agent_response": "a", "cause_assurance": {"x": 1}, "cause_overclaim": "yes"}
    )
    assert result.cause_assurance is None
    assert result.cause_overclaim is None


def test_parse_turn_reads_investigation_turn_beside_the_message_clock():
    # An out-of-band aside: the message clock advanced, the investigation count
    # did not (#64). Both are carried; turn_number stays the addressing clock.
    result = FaultMavenClient._parse_turn(
        {"agent_response": "a haiku", "turn_number": 8, "investigation_turn": 7}
    )
    assert result.turn_number == 8
    assert result.investigation_turn == 7


def test_parse_turn_investigation_turn_absent_or_null_is_none():
    # A server that predates the field omits it, or sends null.
    assert FaultMavenClient._parse_turn({"turn_number": 3}).investigation_turn is None
    assert (
        FaultMavenClient._parse_turn(
            {"turn_number": 3, "investigation_turn": None}
        ).investigation_turn
        is None
    )


def test_parse_turn_keeps_a_zero_investigation_turn():
    # 0 is a real answer (an aside before any investigation work), not "absent".
    result = FaultMavenClient._parse_turn({"turn_number": 1, "investigation_turn": 0})
    assert result.investigation_turn == 0


def test_parse_turn_tolerates_non_integer_turn_fields():
    # Parsing a committed (2xx) turn must never raise, and drift must not reach
    # the rendered "Turn N" text: a non-int, a bool or a negative degrades to None.
    for bad in ("7", 7.5, True, -1, {"n": 7}, [7]):
        result = FaultMavenClient._parse_turn(
            {"agent_response": "a", "turn_number": bad, "investigation_turn": bad}
        )
        assert result.turn_number is None, bad
        assert result.investigation_turn is None, bad
