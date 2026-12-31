"""Shared turn pipeline + dedup — routing, context replay, LRU, thread-safety."""

from __future__ import annotations

import threading

import listeners._turn as turn_mod
from faultmaven import (
    CaseArchivedError,
    CaseArchiveInProgressError,
    CaseDeleteInProgressError,
    CaseTerminalError,
    CaseVersionConflictError,
    FaultMavenAPIError,
    FaultMavenTimeoutError,
)
from faultmaven.client import TurnResult
from listeners._turn import (
    CASE_BUSY_TEXT,
    CASE_CLOSED_TEXT,
    CASE_DELETING_TEXT,
    Dedup,
    RESTARTING_TEXT,
    retry_may_help,
    run_turn,
    run_turn_and_post,
    SUMMONS_QUERY,
    SUMMONS_TEXT,
    turn_error_text,
    TURN_ERROR_TEXT,
    TURN_TIMEOUT_TEXT,
)

# _shutting_down is reset around every test by the autouse fixture in conftest.


class FakeFM:
    def __init__(self) -> None:
        self.creates: list[tuple] = []
        self.turns: list[tuple] = []

    def create_case(self, *, title=None, initial_message=None, team_id=None) -> str:
        self.creates.append((title, initial_message))
        return f"case{len(self.creates)}"

    def submit_turn(self, case_id, **kwargs) -> TurnResult:
        self.turns.append((case_id, kwargs))
        return TurnResult(agent_response="r")


class FakeStore:
    def __init__(self) -> None:
        self.m: dict = {}
        self.seeded: set = set()

    def get(self, t, c, th):
        return self.m.get((t, c, th))

    def put(self, t, c, th, cid):
        self.m[(t, c, th)] = cid

    def mark_seeded(self, t, c, th):
        self.seeded.add((t, c, th))

    def is_seeded(self, t, c, th):
        return (t, c, th) in self.seeded


# -- run_turn -----------------------------------------------------------------
def test_first_turn_creates_case_without_initial_message_and_routes_text():
    fm, store = FakeFM(), FakeStore()
    big = "x" * 9000
    run_turn(fm, store, team_id="T", channel_id="C", thread_ts="t1", text=big, requester=None, idempotency_key="test-turn-key")

    assert fm.creates == [(None, None)]  # no initial_message seeded
    case_id, kwargs = fm.turns[0]
    assert case_id == "case1"
    assert kwargs["query"] == big  # full text via query (no 4000 cap)
    assert kwargs.get("pasted_content") is None


def test_prior_context_merged_whenever_the_caller_provides_it():
    """Callers gate prior_context on ``store.is_seeded`` (so a failed opening
    turn re-delivers it on retry); run_turn merges it whenever passed."""

    fm, store = FakeFM(), FakeStore()
    run_turn(fm, store, team_id="T", channel_id="C", thread_ts="t1",
             text="now", prior_context="earlier discussion", requester=None, idempotency_key="test-turn-key")
    assert fm.turns[0][1]["pasted_content"] == "earlier discussion"
    assert store.is_seeded("T", "C", "t1")  # landed → callers stop passing it

    run_turn(fm, store, team_id="T", channel_id="C", thread_ts="t1",
             text="again", requester=None, idempotency_key="test-turn-key")
    assert len(fm.creates) == 1  # reuses the existing case
    assert fm.turns[1][1].get("pasted_content") is None


def test_existing_thread_reuses_case():
    fm, store = FakeFM(), FakeStore()
    run_turn(fm, store, team_id="T", channel_id="C", thread_ts="t1", text="one", requester=None, idempotency_key="test-turn-key")
    run_turn(fm, store, team_id="T", channel_id="C", thread_ts="t1", text="two", requester=None, idempotency_key="test-turn-key")
    assert len(fm.creates) == 1
    assert fm.turns[0][0] == fm.turns[1][0] == "case1"


def test_committed_turn_survives_a_mark_seeded_failure():
    """A store-write failure AFTER submit_turn commits must not sink the reply
    and mislabel it a turn error — the committed result is still returned."""

    class BoomSeedStore(FakeStore):
        def mark_seeded(self, t, c, th):
            raise RuntimeError("db closed mid-shutdown")

    fm, store = FakeFM(), BoomSeedStore()
    result = run_turn(
        fm, store, team_id="T", channel_id="C", thread_ts="t1", text="hi", requester=None, idempotency_key="test-turn-key"
    )
    assert result.agent_response == "r"  # committed reply returned regardless


# -- turn_error_text: committed-turn / retry-advice discipline ----------------
def test_timeout_class_is_indeterminate_not_retry():
    """The client maps BOTH a client-side read timeout AND a gateway 502/504 to
    FaultMavenTimeoutError, so this layer recognizes 'maybe committed' from that
    single type without inspecting any status code."""

    assert turn_error_text(FaultMavenTimeoutError("x")) == TURN_TIMEOUT_TEXT


def test_plain_5xx_advises_retry():
    # A raw 5xx APIError reaching here gets the plain retry advice; the turn
    # path's gateway 502/504 is already converted to a timeout upstream, and a
    # failed create_case is a CaseNotOpenedError.
    for code in (500, 502, 503, 504):
        assert (
            turn_error_text(FaultMavenAPIError("x", status_code=code))
            == TURN_ERROR_TEXT
        )


def test_coded_5xx_shows_the_apps_answer_and_advises_retry():
    """#98: a coded 5xx is the app's own answer and nothing committed, so its
    user-facing detail is shown (escaped: backend text is untrusted) with the
    retry advice, and the buttons re-arm."""

    exc = FaultMavenAPIError(
        "x", status_code=502, detail="provider refused <!channel>", code="LLM_PROVIDER_ERROR"
    )
    text = turn_error_text(exc)
    assert "provider refused" in text and "<!channel>" not in text
    assert "Nothing was saved" in text and "please try again" in text
    assert retry_may_help(exc) is True


def test_an_unknown_coded_503_of_a_turn_was_not_saved_either():
    """Every 503 of a turn committed nothing (contract 19.13.0), so the words
    do not depend on a list of known codes."""

    exc = FaultMavenAPIError("x", status_code=503, detail="Try later.", code="A_NEW_CODE")
    assert turn_error_text(exc) == (
        ":warning: FaultMaven couldn't complete that turn: _Try later._ "
        "Nothing was saved, so please try again."
    )


def test_a_coded_500_is_never_told_nothing_was_saved():
    """#143: a 500 that may have committed (``TURN_OUTCOME_UNKNOWN`` or
    uncoded, contract 15.1.0) arrives from ``submit_turn`` as the unknown
    outcome; any other 500 reaching here (a coded one) keeps
    the generic text, which claims nothing about what was saved."""

    exc = FaultMavenAPIError(
        "x", status_code=500, detail="An unexpected error occurred.", code="UNEXPECTED_ERROR"
    )
    assert turn_error_text(exc) == TURN_ERROR_TEXT


def test_indeterminate_failure_during_shutdown_still_warns_not_restart():
    """The shutdown override must NOT shadow a possibly-committed turn: a
    timeout (the single indeterminate class) during drain must still warn
    against a blind re-send rather than say 'restarting, resend in a minute'."""

    turn_mod.begin_shutdown()  # autouse fixture clears it again after
    assert turn_error_text(FaultMavenTimeoutError("x")) == TURN_TIMEOUT_TEXT
    # A generic teardown error during shutdown DOES say restarting: it really
    # is our teardown talking, and a resend in a minute really does work.
    assert turn_error_text(RuntimeError("store closed")) == RESTARTING_TEXT


def test_terminal_case_reads_as_concluded_not_as_a_failure():
    """A concluded investigation refusing evidence is the product working. The
    reply must not surface an HTTP status or the generic 4xx 'FaultMaven
    rejected that turn', which reads as a malfunction, and must not tell the
    user a retry is pointless without saying what still works."""

    text = turn_error_text(CaseTerminalError("closed", status_code=409))
    assert text == CASE_CLOSED_TEXT
    assert "409" not in text
    assert "rejected" not in text.lower()
    assert "error" not in text.lower()


def test_version_conflict_asks_for_a_resend_unlike_every_other_4xx():
    """The one 4xx where re-sending IS the fix: the OCC conflict means the turn
    never committed. It must not inherit the generic "re-sending the same input
    won't help", nor be confused with a terminal case."""

    text = turn_error_text(CaseVersionConflictError("stale", status_code=409))
    assert text == CASE_BUSY_TEXT
    assert text != CASE_CLOSED_TEXT
    assert "won't help" not in text


def test_generic_4xx_still_reports_its_status():
    """The two 409 classes are special-cased BEFORE the generic 4xx branch;
    guard that this didn't swallow the branch itself — an ordinary 4xx must
    still surface its status and the 'don't re-send' advice."""

    text = turn_error_text(FaultMavenAPIError("bad", status_code=422, detail="nope"))
    assert "422" in text
    assert "won't help" in text


def test_the_permanent_failures_outrank_the_shutdown_notice():
    """Both are PERMANENT, so both must pierce the drain message for the reason
    a dead credential does: "resend it in a minute" is a promise the restart
    cannot keep. A concluded case stays concluded; a case the backend cannot
    find will not be found after the restart either, and the thread is
    tombstoned by then, so the invited resend only reaches the same reply a
    minute later."""

    turn_mod.begin_shutdown()  # autouse fixture clears it again after
    assert (
        turn_error_text(CaseTerminalError("closed", status_code=409))
        == CASE_CLOSED_TEXT
    )
    from faultmaven import CaseNotFoundError

    assert turn_error_text(
        CaseNotFoundError("gone", status_code=404), "C1"
    ) == turn_mod.case_gone_text("C1")


def test_a_case_being_deleted_gets_its_own_reply_and_keeps_its_buttons():
    """slack-agent#141: never the generic 4xx text, and never the drain notice,
    whose "resend in a minute" a delete that succeeds would not honour. The
    buttons stay armed: a re-click is refused again, meets the 404 path, or is
    applied if the delete failed (on a case the agent still drives)."""

    exc = CaseDeleteInProgressError("deleting", status_code=409)
    for draining in (False, True):
        if draining:
            turn_mod.begin_shutdown()  # autouse fixture clears it again after
        assert turn_error_text(exc, "C1") == CASE_DELETING_TEXT
        assert retry_may_help(exc) is True


def test_version_conflict_yields_to_the_shutdown_notice():
    """The transient one stays BELOW the override: the turn never committed and
    a restart doesn't change that, so during a drain "resend in a minute" is
    both true and more useful than the conflict message."""

    turn_mod.begin_shutdown()  # autouse fixture clears it again after
    assert (
        turn_error_text(CaseVersionConflictError("stale", status_code=409))
        == RESTARTING_TEXT
    )


def test_an_archived_case_outranks_the_shutdown_notice():
    """A restart does not bring an archived case back, so neither the drain
    notice nor its re-armed buttons may promise that a resend works."""

    turn_mod.begin_shutdown()  # autouse fixture clears it again after
    exc = CaseArchivedError("archived", case_id="case_1")
    assert "archived and read-only" in turn_error_text(exc, "C1")
    assert retry_may_help(exc) is False


# -- retry_may_help: the same taxonomy, in a form a caller can act on ---------
def test_retry_may_help_refuses_the_do_not_resend_family():
    """Every class whose message tells the user NOT to re-send must also refuse
    to re-arm a button — a live button IS an invitation to re-send."""

    from faultmaven import CaseNotFoundError, FaultMavenCredentialError

    for exc in (
        FaultMavenTimeoutError("x"),  # may have COMMITTED — a re-click duplicates it
        FaultMavenCredentialError("dead"),  # retrying can't fix a dead credential
        CaseTerminalError("closed", status_code=409),  # permanent, forever
        CaseNotFoundError("gone", status_code=404),  # its case isn't there
        FaultMavenAPIError("bad", status_code=422),  # same input, same rejection
    ):
        assert retry_may_help(exc) is False, type(exc).__name__


def test_retry_may_help_allows_the_transient_family():
    from faultmaven import FaultMavenRateLimitError

    for exc in (
        CaseVersionConflictError("stale", status_code=409),  # never committed
        FaultMavenRateLimitError("slow down", retry_after=30),  # backpressure
        FaultMavenAPIError("boom", status_code=503),  # transient 5xx
        RuntimeError("socket reset"),  # transport
    ):
        assert retry_may_help(exc) is True, type(exc).__name__


def test_retry_may_help_agrees_with_turn_error_text():
    """The pin that keeps the two in sync: whenever the words say "won't help"
    or warn against a re-send, the buttons must stay down — and whenever they
    invite a resend, the buttons must come back. If they ever disagree, the
    message and the buttons tell the user opposite things."""

    from faultmaven import (
        CaseNotFoundError,
        FaultMavenCredentialError,
        FaultMavenRateLimitError,
        TurnCapExceededError,
    )

    for exc in (
        FaultMavenTimeoutError("x"),
        FaultMavenCredentialError("dead"),
        CaseTerminalError("closed", status_code=409),
        CaseNotFoundError("gone", status_code=404),
        CaseDeleteInProgressError("deleting", status_code=409),
        CaseArchivedError("archived", case_id="case_1"),
        CaseArchiveInProgressError("archiving", status_code=503),
        CaseVersionConflictError("stale", status_code=409),
        FaultMavenRateLimitError("slow", retry_after=30),
        FaultMavenAPIError("bad", status_code=422),
        FaultMavenAPIError("boom", status_code=503),
        FaultMavenAPIError("boom", status_code=502, detail="no", code="LLM_PROVIDER_ERROR"),
        FaultMavenAPIError("boom", status_code=503, detail="no", code="DATABASE_UNAVAILABLE"),
        FaultMavenAPIError("boom", status_code=503, detail="no", code="A_NEW_CODE"),
        turn_mod.CaseNotOpenedError("no case opened"),
        TurnCapExceededError("cap", detail="All used.", retry_after=40000),
        FaultMavenTimeoutError("x", turn_cap=TurnCapExceededError("cap", detail="All used.")),
        RuntimeError("socket reset"),
    ):
        text = turn_error_text(exc)
        invites_resend = any(
            phrase in text.lower()
            for phrase in (
                "send it again",
                "please try again",
                "re-sending the same",
                "write here again",
            )
        )
        # "Re-sending the same input won't help" contains a resend phrase but
        # denies it — the negation is what counts.
        if "won't help" in text or "may still be completing" in text:
            invites_resend = False
        assert retry_may_help(exc) is invites_resend, f"{type(exc).__name__}: {text}"


def test_missing_case_refuses_retry_and_asks_for_a_deliberate_restart():
    """Nothing here is retryable. The turn can't be re-sent (its case is gone)
    and the button can't be re-armed (it carries a decision that would land on
    whatever case the thread opens next), so the message asks for a fresh start
    the user makes on purpose rather than promising one that happens by
    itself."""

    from faultmaven import CaseNotFoundError

    exc = CaseNotFoundError("gone", status_code=404)
    text = turn_error_text(exc, "C1")
    assert "start a fresh investigation" in text
    assert retry_may_help(exc) is False


def test_retry_may_help_permits_a_resend_during_shutdown():
    """The drain notice promises "resend it in a minute", so the buttons that
    back that promise must survive the restart — except for the classes that
    pierce the shutdown override, which stay refused."""

    from faultmaven import FaultMavenCredentialError

    turn_mod.begin_shutdown()  # autouse fixture clears it again after
    assert retry_may_help(RuntimeError("store closed")) is True
    assert retry_may_help(FaultMavenTimeoutError("x")) is False
    assert retry_may_help(FaultMavenCredentialError("dead")) is False
    assert retry_may_help(CaseTerminalError("closed", status_code=409)) is False


# -- Dedup --------------------------------------------------------------------
def test_dedup_detects_repeat():
    d = Dedup()
    assert d.is_duplicate("k") is False
    assert d.is_duplicate("k") is True


def test_dedup_lru_eviction_keeps_recent_keys():
    d = Dedup(maxsize=2)
    d.is_duplicate("a")
    d.is_duplicate("b")
    d.is_duplicate("c")  # evicts the oldest ("a"), not the whole set
    assert d.is_duplicate("a") is False  # "a" was evicted → treated as new
    assert d.is_duplicate("c") is True   # "c" still remembered


def test_dedup_is_thread_safe():
    d = Dedup()
    results: list[bool] = []

    def hit() -> None:
        results.append(d.is_duplicate("same"))

    threads = [threading.Thread(target=hit) for _ in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(False) == 1  # exactly one thread saw it as new


# -- the EMPTY turn a bare @mention on a seeded thread sends -------------------


class _FakeStore:
    def __init__(self, case_id="case_1", seeded=True):
        self.m = {("T", "C", "th"): case_id}
        self.seeded = seeded

    def get(self, t, c, th):
        return self.m.get((t, c, th))

    def put(self, t, c, th, cid):
        self.m[(t, c, th)] = cid

    def is_seeded(self, t, c, th):
        return self.seeded

    def mark_seeded(self, t, c, th):
        self.seeded = True

    def record_turn(self, *a, **k):
        pass

    def get_last_turn_ts(self, *a, **k):
        return None


def _result():
    return TurnResult(agent_response="We're investigating …", case_state="investigating")


def test_run_turn_sends_the_empty_query_to_the_backend():
    """The path PR #65 exists for, driven end to end through the turn runner."""
    calls = []

    class FakeFM:
        def submit_turn(self, case_id, **kw):
            calls.append((case_id, kw))
            return _result()

    run_turn(FakeFM(), _FakeStore(), team_id="T", channel_id="C", thread_ts="th", text="", requester=None, idempotency_key="test-turn-key")
    assert calls and calls[0][0] == "case_1"
    assert calls[0][1]["query"] == ""


def test_empty_turn_falls_back_to_the_summons_on_a_pre_2_8_backend():
    """A backend older than contract 2.8.0 answers the empty turn 400; the
    summons is re-sent once, so a mixed-version deployment keeps working."""
    from unittest.mock import MagicMock

    calls = []

    class FakeFM:
        def submit_turn(self, case_id, **kw):
            calls.append(kw.get("query"))
            if kw.get("query") == "":
                raise FaultMavenAPIError("rejected", status_code=400, detail="At least one of query…")
            return _result()

    client = MagicMock()
    client.chat_postMessage.return_value = {"ts": "p1"}
    run_turn_and_post(
        client, FakeFM(), _FakeStore(), channel="C", thread_ts="th", team_id="T",
        text="", empty_turn_fallback=SUMMONS_QUERY, requester=None, idempotency_key="test-turn-key",
    )
    assert calls == ["", SUMMONS_TEXT]
    posted = client.chat_update.call_args.kwargs.get("text", "")
    assert "hit an error" not in posted and "rejected" not in posted


def test_a_non_400_error_on_an_empty_turn_is_not_retried():
    from unittest.mock import MagicMock

    calls = []

    class FakeFM:
        def submit_turn(self, case_id, **kw):
            calls.append(kw.get("query"))
            raise FaultMavenAPIError("boom", status_code=500)

    client = MagicMock()
    client.chat_postMessage.return_value = {"ts": "p1"}
    run_turn_and_post(
        client, FakeFM(), _FakeStore(), channel="C", thread_ts="th", team_id="T",
        text="", empty_turn_fallback=SUMMONS_QUERY, requester=None, idempotency_key="test-turn-key",
    )
    assert calls == [""]
