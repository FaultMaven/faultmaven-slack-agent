"""An archived case answers a thread with where its record is
(FaultMaven/faultmaven#3576, contract 19.9.0 and 19.12.0).

Each test drives the registered handlers through the real pipeline and the real
client; only Slack and the API's answers are stand-ins.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest

import listeners._turn as turn_mod
from faultmaven import FaultMavenAPIError
from listeners import register_listeners
from rendering import DATA_BOX_BLOCK_ID, DATA_BOX_INPUT_ID
from store import CaseStore
from tests.test_requester import _App, _Response, _Slack
from tests.test_transport import _app_settings
from tests.test_turn_recovery import _Backend, _client, _conflict, _ok

_LINK = "Read its record: <https://dash.example/cases/case_1>."
_REFUSED = "This investigation is archived and read-only, so I didn't add your message."
_CHANNEL_TEXT = f"{_REFUSED} {_LINK} For anything new, start a new thread and @mention me."
_DM_TEXT = f"{_REFUSED} {_LINK} For anything new, start a new chat with me."
_ARCHIVING_TEXT = (
    "This investigation is being archived, so I didn't add your message. "
    "Nothing was saved. Write here again in a minute."
)


def _unavailable(code: str, detail: str, status: int = 503) -> httpx.Response:
    headers = {"x-error-code": code, "Retry-After": "30"}
    return httpx.Response(status, json={"detail": detail}, headers=headers)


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
    """``thread(channel, *answers)``: a thread on ``case_1``, and a driver that
    sends its n-th message through one surface."""

    monkeypatch.setattr(turn_mod, "_dashboard_url", "")
    monkeypatch.setattr(turn_mod, "_requester_key", "")
    store = CaseStore(str(tmp_path / "cases.db"))

    def build(channel: str, *answers, dashboard_url="https://dash.example/"):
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

        def send(surface: str, n: int = 1) -> None:
            if surface == "mention":
                app.events["app_mention"](
                    event={**event, "ts": f"{n}.0", "text": "<@UB> and now?"}, **common)
            elif surface == "reply":
                app.events["message"](
                    event={**event, "ts": f"{n}.0", "channel_type": "channel"}, **common)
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
            case=lambda: store.get("T1", channel, "TS1"),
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


# -- the words after a coded 5xx ----------------------------------------------
_MAY_BE_SAVED = (
    "The database could not be reached. Reload before retrying: the request may have been saved."
)
_NOT_SAVED = (
    "The database could not be reached or did not answer in time, so this request was not "
    "saved. Please retry shortly."
)


@pytest.mark.parametrize(
    ("call", "status", "code", "detail", "added"),
    [
        ("case", 503, "DATABASE_UNAVAILABLE", _MAY_BE_SAVED, False),
        ("turn", 503, "DATABASE_UNAVAILABLE", _NOT_SAVED, False),
        ("case", 503, "REVOCATION_STATE_UNKNOWN", "Please retry shortly.", True),
        ("turn", 503, "REVOCATION_STATE_UNKNOWN", "Please retry shortly.", True),
        ("turn", 503, "TENANT_TURN_CAP_UNAVAILABLE", "It could not be checked.", True),
        ("turn", 503, "LLM_OVER_CAPACITY", "High demand.", True),
        ("turn", 503, "LLM_PROVIDER_UNAVAILABLE", "Unavailable.", True),
        ("turn", 503, "LLM_INVALID_RESPONSE", "Incomplete.", True),
        ("turn", 502, "LLM_PROVIDER_ERROR", "Not processed.", True),
        ("case", 503, "A_CODE_THIS_AGENT_DOES_NOT_KNOW", "Something else.", False),
    ],
)
def test_nothing_was_saved_is_added_only_where_the_code_is_sure(call, status, code, detail, added):
    fm, _clock = _client(_Backend(_unavailable(code, detail, status)))

    with pytest.raises(FaultMavenAPIError) as err:
        if call == "case":
            fm.create_case()
        else:
            fm.submit_turn("case_1", idempotency_key="k" * 16, requester=None, query="x")

    text = turn_mod.turn_error_text(err.value)
    suffix = " Nothing was saved, so please try again." if added else ""
    assert text == f":warning: FaultMaven couldn't complete that turn: _{detail}_{suffix}"
