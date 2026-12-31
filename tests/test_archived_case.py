"""An archived case answers a thread with where its record is
(FaultMaven/faultmaven#3576, contract 19.9.0 and 19.12.0), and a message whose
case could not be opened with that it was not added.

The tests that use the ``thread`` fixture drive the registered handlers through
the real pipeline and the real client; only Slack and the API's answers are
stand-ins. The other three build the app, or call ``run_turn`` or
``turn_error_text`` directly.
"""

from __future__ import annotations

import logging
from functools import partial
from types import SimpleNamespace

import httpx
import pytest

import listeners._turn as turn_mod
import listeners.events as events_mod
from faultmaven import (
    FaultMavenAPIError,
    FaultMavenCredentialError,
    FaultMavenRateLimitError,
    FaultMavenWorkspaceUnlinkedError,
)
from listeners import register_listeners
from rendering import DATA_BOX_BLOCK_ID, DATA_BOX_INPUT_ID
from slack_files import download_message_content
from store import CaseStore
from tests.test_requester import _App, _Response, _Slack
from tests.test_transport import _app_settings
from tests.test_turn_recovery import _Backend, _client, _conflict, _ok, _read_timeout

_LINK = "Read its record: <https://dash.example/cases/case_1>."
_REFUSED = "This investigation is archived and read-only, so I didn't add your message."
_CHANNEL_TEXT = f"{_REFUSED} {_LINK} For anything new, start a new thread and @mention me."
_DM_TEXT = f"{_REFUSED} {_LINK} For anything new, start a new chat with me."
_ARCHIVING_TEXT = (
    "This investigation is being archived, so I didn't add your message. "
    "Nothing was saved. Write here again in a minute."
)


def _unavailable(code: str, detail: str) -> httpx.Response:
    headers = {"x-error-code": code, "Retry-After": "30"}
    return httpx.Response(503, json={"detail": detail}, headers=headers)


_ARCHIVING = _unavailable(
    "CASE_ARCHIVE_IN_PROGRESS",
    "This case is being archived. Nothing was saved; try again shortly.",
)


class _RecordingSlack(_Slack):
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.updates: list[dict] = []

    def chat_postMessage(self, **kw):
        self.texts.append(kw.get("text", ""))
        return _Response(ts=f"post{len(self.texts)}")

    def chat_update(self, **kw):
        self.updates.append(kw)
        return self.chat_postMessage(**kw)


class _FullApp(_App):
    def assistant(self, assistant) -> None:
        self.panel = assistant._user_message_listeners[0].ack_function


@pytest.fixture
def thread(tmp_path, monkeypatch):
    """``thread(channel, *answers)``: a thread on ``case_1`` (on no case yet with
    ``opened=False``), and a driver that sends its n-th message through one surface."""

    monkeypatch.setattr(turn_mod, "_dashboard_url", "")
    monkeypatch.setattr(turn_mod, "_requester_key", "")
    store = CaseStore(str(tmp_path / "cases.db"))

    def build(channel: str, *answers, dashboard_url="https://dash.example/", opened=True):
        if opened:
            store.put("T1", channel, "TS1", "case_1")
            store.mark_seeded("T1", channel, "TS1")
            store.record_turn("T1", channel, "TS1", turn_ts="ASK", action_ts="ASK")
        backend = _Backend(*answers)
        fm, clock = _client(backend)
        app, slack = _FullApp(), _RecordingSlack()
        register_listeners(
            app, fm, store, requester_key="", dashboard_url=dashboard_url
        )
        common = dict(
            context=SimpleNamespace(team_id="T1", user_id="U1", bot_user_id="UB", bot_id="B1"),
            client=slack,
            logger=logging.getLogger("test"),
        )
        event = {"channel": channel, "thread_ts": "TS1", "user": "U1", "text": "and now?"}
        button = {"action_id": "fm_suggested_action:0", "value": '{"q": "fixed"}',
                  "text": {"type": "plain_text", "text": "Yes"}}
        asked = {"ts": "ASK", "thread_ts": "TS1", "text": "Fixed?", "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": "Fixed?"}},
            {"type": "actions", "elements": [{"type": "button", **button}]}]}
        view = {"private_metadata": f'{{"c": "{channel}", "t": "TS1"}}',
                "state": {"values": {DATA_BOX_BLOCK_ID: {DATA_BOX_INPUT_ID: {"value": "a log"}}}}}

        def ack(**_kw) -> None:
            pass

        def send(surface: str, n: int = 1, files: list | None = None) -> None:
            said = {"text": "", "files": files} if files else {"text": "and now?"}
            if surface == "mention":
                app.events["app_mention"](
                    event={**event, **said, "ts": f"{n}.0", "text": f"<@UB> {said['text']}"},
                    **common)
            elif surface == "reply":
                app.events["message"](
                    event={**event, **said, "ts": f"{n}.0", "channel_type": "channel"}, **common)
            elif surface == "dm":
                app.events["message"](event={
                    "channel": channel, "user": "U1", **said, "ts": f"{n}.0",
                    "channel_type": "im"}, **common)
            elif surface == "panel":
                app.panel(payload={**event, "ts": f"{n}.0"}, set_status=lambda _s: None,
                          say=lambda text="", **kw: slack.chat_postMessage(text=text, **kw),
                          **common)
            elif surface == "shortcut":
                app.shortcuts["fm_investigate_message"](ack=ack, shortcut={
                    "trigger_id": f"trig{n}", "channel": {"id": channel},
                    "message": {"ts": "3.0", "thread_ts": "TS1", "text": "DiskFull"}}, **common)
            elif surface == "button":
                app.actions[0](ack=ack, body={
                    "channel": {"id": channel}, "user": {"id": "U1"}, "message": asked,
                    "actions": [{**button, "action_ts": f"{n}.5"}]}, **common)
            else:
                (submit,) = app.views.values()
                submit(ack=ack, body={"user": {"id": "U1"}}, view={**view, "id": f"V{n}"}, **common)
            turn_mod.drain_turns(5.0)

        return SimpleNamespace(
            send=send, slack=slack, backend=backend, clock=clock,
            case=lambda: store.get("T1", channel, "TS1"), close_store=store.close,
        )

    yield build
    store.close()


_SURFACES = [
    ("mention", "C1"), ("reply", "C1"), ("shortcut", "C1"), ("button", "C1"),
    ("data box", "C1"), ("panel", "D1"),
]


@pytest.mark.parametrize(("surface", "channel"), _SURFACES)
def test_every_message_to_an_archived_case_is_told_where_the_record_is(thread, surface, channel):
    t = thread(channel, _conflict("CASE_ARCHIVED"))

    t.send(surface, 1)
    t.send(surface, 2)

    assert t.slack.texts.count(_DM_TEXT if channel == "D1" else _CHANNEL_TEXT) == 2
    # One turn each, on the same case, and no new case.
    assert [r.url.path for r in t.backend.requests] == ["/api/v1/cases/case_1/turns"] * 2
    assert t.case() == "case_1"


@pytest.mark.parametrize(("surface", "channel"), _SURFACES)
def test_a_case_being_archived_asks_for_the_message_again(thread, surface, channel):
    t = thread(channel, _ARCHIVING, _ok())

    t.send(surface, 1)
    assert t.slack.texts.count(_ARCHIVING_TEXT) == 1
    assert len(t.backend.requests) == 1  # not sent again by itself
    assert t.clock.waits == []

    t.send(surface, 2)
    assert any("the disk filled at 02:14" in text for text in t.slack.texts)
    assert t.case() == "case_1"


@pytest.mark.parametrize(
    ("answer", "back"), [(_conflict("CASE_ARCHIVED"), False), (_ARCHIVING, True)],
    ids=["archived", "archiving"],
)
def test_the_buttons_come_back_only_while_the_case_is_being_archived(thread, answer, back):
    t = thread("C1", answer)

    t.send("button")

    kinds = [b["type"] for b in t.slack.updates[-1]["blocks"]]
    assert ("actions" in kinds) is back


def test_without_a_dashboard_address_the_case_id_is_named(thread):
    t = thread("C1", _conflict("CASE_ARCHIVED"), dashboard_url="")

    t.send("reply")

    assert t.slack.texts[-1] == (
        f"{_REFUSED} Its record is in the FaultMaven dashboard, case case_1. "
        "For anything new, start a new thread and @mention me."
    )


@pytest.mark.parametrize("transport", ["socket", "http"])
def test_the_dashboard_address_alone_gives_the_link_and_no_binding(
    monkeypatch, tmp_path, transport
):
    monkeypatch.setattr(turn_mod, "_dashboard_url", "")
    monkeypatch.setattr(turn_mod, "_requester_key", "")
    monkeypatch.setenv("FAULTMAVEN_DASHBOARD_URL", "https://dash.example")
    for name in ("FAULTMAVEN_OAUTH_REDIRECT_URI", "SLACK_BIND_ASSERTION_KEY"):
        monkeypatch.delenv(name, raising=False)
    _app_settings(monkeypatch, tmp_path, transport)
    from app import build_app

    _app, store, fm, settings, _stores = build_app()
    store.close()
    fm.close()

    assert _LINK in turn_mod.case_archived_text("case_1", "C1")
    assert settings.install_binding_enabled is False


# -- the thread's case could not be opened ------------------------------------
_NOT_OPENED = (
    ":warning: FaultMaven couldn't open an investigation, so your message was not added. "
    "Please send it again."
)


def _refused_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(("surface", "channel"), [("mention", "C1"), ("panel", "D1")])
@pytest.mark.parametrize(
    "failure",
    [
        _unavailable(
            "DATABASE_UNAVAILABLE",
            "The database could not be reached. Reload before retrying: the request may have "
            "been saved.",
        ),
        httpx.Response(502, text="bad gateway"),
        httpx.Response(500, json={"detail": "Failed to create case"}),
        _read_timeout,
        _refused_connection,
        httpx.Response(200, text="<html>a proxy's page</html>"),
    ],
    ids=["coded-503", "uncoded-502", "500", "timeout", "connection", "unusable-200"],
)
def test_a_message_whose_case_could_not_be_opened_was_not_added(
    thread, failure, surface, channel
):
    opened = httpx.Response(201, json={"case_id": "case_2"})
    t = thread(channel, failure, opened, _ok(), opened=False)

    t.send(surface, 1)
    assert t.slack.texts[-1] == _NOT_OPENED + ("" if channel == "D1" else _MENTION_ME)
    assert [r.url.path for r in t.backend.requests] == ["/api/v1/cases"]  # no turn sent
    assert t.case() is None

    t.send(surface, 2)
    assert [r.url.path for r in t.backend.requests[1:]] == [
        "/api/v1/cases", "/api/v1/cases/case_2/turns",
    ]
    assert any("the disk filled at 02:14" in text for text in t.slack.texts)
    assert t.case() == "case_2"


# -- asking for the mention a channel thread without a case needs --------------
_MENTION_ME = " @mention me when you do."
_RATE_LIMITED = httpx.Response(429, json={"detail": "slow down"}, headers={"Retry-After": "30"})
_NO_DATABASE = _unavailable("DATABASE_UNAVAILABLE", "The database is not answering.")
_INVITES = pytest.mark.parametrize(
    ("failure", "restarting"),
    [(_RATE_LIMITED, False), (_NO_DATABASE, True), (_NO_DATABASE, False)],
    ids=["429", "restart", "503"],
)


def _send_failing(t, surface: str, restarting: bool) -> str:
    """Send message 1, the one that fails, and give the reply."""

    if restarting:
        turn_mod.begin_shutdown()
    t.send(surface, 1)
    turn_mod._shutting_down.clear()
    return t.slack.texts[-1]


@_INVITES
@pytest.mark.parametrize("surface", ["mention", "shortcut"])
def test_without_a_case_a_channel_is_asked_for_the_mention_that_is_answered(
    thread, failure, restarting, surface
):
    opened = httpx.Response(201, json={"case_id": "case_2"})
    t = thread("C1", failure, opened, _ok(), opened=False)

    asked = _send_failing(t, surface, restarting)
    if restarting:
        assert asked == turn_mod.RESTARTING_TEXT + _MENTION_ME
    elif failure is _RATE_LIMITED:
        assert asked.endswith("I didn't run that turn. Send it again in 30 seconds." + _MENTION_ME)
    else:
        assert asked == _NOT_OPENED + _MENTION_ME

    t.send("reply", 2)
    assert t.slack.texts[-1] == asked and len(t.backend.requests) == 1  # ignored
    t.send("mention", 3)
    assert any("the disk filled at 02:14" in text for text in t.slack.texts)


@_INVITES
@pytest.mark.parametrize(
    ("surface", "channel", "opened"),
    [("mention", "C1", True), ("reply", "C1", True), ("dm", "D1", False), ("panel", "D1", False)],
)
def test_no_mention_is_asked_for_where_a_plain_message_is_answered(
    thread, failure, restarting, surface, channel, opened
):
    t = thread(channel, failure, opened=opened)
    asked = _send_failing(t, surface, restarting)
    assert "again" in asked or "resend" in asked
    assert "@mention" not in asked


def test_a_case_opened_by_the_message_that_failed_needs_no_mention(thread):
    """The thread had no case before the message, and has one when it is refused."""

    opened = httpx.Response(201, json={"case_id": "case_2"})
    t = thread("C1", opened, _RATE_LIMITED, _ok(), opened=False)

    t.send("mention", 1)
    assert t.slack.texts[-1].endswith("Send it again in 30 seconds.")
    t.send("reply", 2)
    assert any("the disk filled at 02:14" in text for text in t.slack.texts)
    assert t.case() == "case_2"


_UNREADABLE = [{"id": "F1", "name": "core.dump", "mimetype": "application/octet-stream",
               "url_private": "https://files.example/core.dump"}]
_SNIPPET = [{"id": "F2", "name": "Untitled", "mimetype": "text/plain", "mode": "snippet",
             "url_private": "https://files.example/snippet"}]


@pytest.mark.parametrize(
    ("surface", "channel", "opened", "answered_by", "asked"),
    [
        ("mention", "C1", False, "mention", _MENTION_ME),
        ("mention", "C1", True, "reply", ""),
        ("reply", "C1", True, "reply", ""),
        ("dm", "D1", False, "dm", ""),
    ],
    ids=["channel-no-case", "channel-case", "reply-case", "dm"],
)
def test_what_the_reply_to_an_unreadable_file_asks_for_is_answered(
    thread, monkeypatch, surface, channel, opened, answered_by, asked
):
    def slack_cdn(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/snippet":
            return httpx.Response(200, content=b"ERROR disk full")
        return httpx.Response(403)

    monkeypatch.setattr(events_mod, "download_message_content", partial(
        download_message_content, http_client=httpx.Client(transport=httpx.MockTransport(slack_cdn))))
    script = [_ok()] if opened else [httpx.Response(201, json={"case_id": "case_2"}), _ok()]
    t = thread(channel, *script, opened=opened)

    t.send(surface, 1, files=_UNREADABLE)
    assert t.slack.texts[-1] == (
        ":information_source: I couldn't read the attached file(s) (too large, or I lack access). "
        "Put the key part in a text snippet and I'll take it from there." + asked
    )
    assert t.backend.requests == []

    if asked:  # a plain reply would not do
        t.send("reply", 2, files=_SNIPPET)
        assert t.backend.requests == []
    t.send(answered_by, 3, files=_SNIPPET)
    assert b"pasted_content=ERROR+disk+full" in t.backend.requests[-1].content
    assert any("the disk filled at 02:14" in text for text in t.slack.texts)


def test_an_unreadable_file_after_a_failed_first_turn_needs_no_mention(thread, monkeypatch):
    """The thread has a case, although no turn of it has landed yet."""

    refused = httpx.MockTransport(lambda _request: httpx.Response(403))
    monkeypatch.setattr(events_mod, "download_message_content", partial(
        download_message_content, http_client=httpx.Client(transport=refused)))
    opened = httpx.Response(201, json={"case_id": "case_2"})
    t = thread("C1", opened, _RATE_LIMITED, opened=False)

    t.send("mention", 1)
    t.send("mention", 2, files=_UNREADABLE)

    assert t.slack.texts[-1] == turn_mod.UNREADABLE_FILES_TEXT
    assert len(t.backend.requests) == 2  # the case, and the turn that was refused


def test_a_reply_that_asks_for_a_mention_already_does_not_ask_twice(thread):
    t = thread("C1", httpx.Response(302), opened=False)
    t.send("mention")
    assert t.slack.texts[-1] == turn_mod.TURN_ERROR_TEXT


def test_a_reply_that_does_not_invite_a_resend_asks_for_no_mention(thread):
    t = thread("C1", httpx.Response(422, json={"detail": "nope"}), opened=False)
    t.send("mention")
    assert t.slack.texts[-1].endswith("Re-sending the same input won't help.")


def test_a_thread_whose_case_is_gone_keeps_its_own_words(thread):
    gone = httpx.Response(
        404, json={"detail": "Case not found"}, headers={"x-error-code": "CASE_NOT_FOUND"}
    )
    t = thread("C1", gone)
    t.send("reply")
    assert t.case() is None
    assert t.slack.texts[-1] == turn_mod.case_gone_text("C1")


def test_a_store_closed_by_the_shutdown_does_not_cost_the_reply(thread):
    def closing(request: httpx.Request) -> httpx.Response:
        t.close_store()
        raise httpx.ReadError("closed", request=request)

    t = thread("C1", closing, opened=False)
    assert _send_failing(t, "mention", True) == turn_mod.RESTARTING_TEXT


@pytest.mark.parametrize(
    "refusal",
    [
        FaultMavenCredentialError("dead"),
        FaultMavenWorkspaceUnlinkedError("unbound"),
        FaultMavenRateLimitError("slow down", retry_after=30),
        FaultMavenAPIError("bad", status_code=422, detail="nope"),
    ],
    ids=["credential", "unlinked", "429", "422"],
)
def test_a_refusal_to_open_a_case_keeps_its_own_words(refusal):
    def create_case(**_kw):
        raise refusal

    with pytest.raises(type(refusal)) as err:
        turn_mod.run_turn(
            SimpleNamespace(create_case=create_case), SimpleNamespace(get=lambda *_a: None),
            team_id="T1", channel_id="C1", thread_ts="TS1", text="x", requester=None,
            idempotency_key="k" * 16,
        )
    assert err.value is refusal


def test_a_case_not_opened_during_a_restart_says_restarting():
    turn_mod.begin_shutdown()  # the autouse fixture in conftest clears it again
    assert turn_mod.turn_error_text(turn_mod.CaseNotOpenedError("x")) == turn_mod.RESTARTING_TEXT
