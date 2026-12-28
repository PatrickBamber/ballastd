"""Phones that wait for the tray to agree. No icon or dialog is ever opened."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from ballastd.api import phone as phone_module
from ballastd.client import ApiError, BallastClient, DaemonUnreachable
from ballastd.clientconf import Connection
from ballastd.tray.app import TrayApp
from ballastd.tray.model import Local, Offline, Snapshot
from ballastd.tray.session import Phone, Phones, Session, session_for
from tests.test_api import MUTATE
from tests.test_tray import FakeDesktop, FakeSession, answering, daemon, finish, requests_seen
from tests.test_tray import session_for as connected
from tests.test_tray_local import FakeLocal

__all__ = ["daemon", "requests_seen"]

ID = "a" * 24
OTHER = "b" * 24


@dataclass
class Page:
    key: str
    error: Exception | None = None
    sent: list[tuple[str, str]] = field(default_factory=list)

    def approve(self, number: str) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append(("approve", number))

    def refuse(self) -> None:
        self.sent.append(("refuse", ""))


def phone(page: Page, access: Any = "control", number: str = "123456") -> Phone:
    return Phone(page, number, access)  # type: ignore[arg-type]


class Waiting(FakeSession):
    found: list[Phones | Exception]

    def __init__(self, *found: Phones | Exception, port: int = 1) -> None:
        super().__init__(port=port)
        object.__setattr__(self, "found", list(found))

    def phones(self) -> Phones:
        answer = self.found.pop(0) if len(self.found) > 1 else self.found[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def one(*pages: Page, pending: bool = True) -> Phones:
    return Phones(tuple(phone(page) for page in pages), pending)


def refreshed(tray: TrayApp, times: int = 1) -> None:
    for _ in range(times):
        tray.refresh()
        finish()


@pytest.mark.parametrize(
    ("yes", "sent", "said"),
    [
        (True, ("approve", "123456"), ["The phone is signed in"]),
        (False, ("refuse", ""), []),
    ],
)
def test_a_phone_is_asked_about_once_and_answered(
    yes: bool, sent: tuple[str, str], said: list[str]
) -> None:
    desktop, page = FakeDesktop(yes), Page(ID)
    session = Waiting(one(page))
    refreshed(TrayApp(desktop, lambda: session), 3)
    (question,) = desktop.asked
    assert "123 456" in question.text
    assert "start and stop" in question.text
    assert (question.title, question.button) == ("Sign this phone in?", "Sign in")
    assert page.sent == [sent]
    assert desktop.notices == said


def test_a_phone_that_may_only_look_is_said_so() -> None:
    desktop = FakeDesktop()
    session = Waiting(Phones((phone(Page(ID), "read"),)))
    refreshed(TrayApp(desktop, lambda: session))
    assert "change nothing" in desktop.asked[0].text


def test_an_answer_that_fails_is_said() -> None:
    desktop = FakeDesktop()
    session = Waiting(one(Page(ID, DaemonUnreachable("x"))))
    refreshed(TrayApp(desktop, lambda: session), 2)
    assert desktop.notices == ["The phone was not signed in. Make a new code in the dashboard"]
    assert len(desktop.asked) == 1


def test_more_are_asked_one_after_another() -> None:
    desktop, first, second = FakeDesktop(), Page(ID), Page(OTHER)
    desktop.gate.clear()
    session = Waiting(one(first, second))
    tray = TrayApp(desktop, lambda: session)
    tray.refresh()
    assert desktop.asking.wait(5)
    tray.refresh()
    assert len(desktop.asked) == 1
    desktop.gate.set()
    finish()
    refreshed(tray, 2)
    assert len(desktop.asked) == 2
    assert first.sent == second.sent == [("approve", "123456")]


def test_a_lookup_that_fails_neither_forgets_nor_breaks_the_refresh() -> None:
    desktop, page = FakeDesktop(), Page(ID)
    session = Waiting(one(page), DaemonUnreachable("x"), RuntimeError("x"), one(page))
    refreshed(TrayApp(desktop, lambda: session), 5)
    assert len(desktop.asked) == 1
    assert len(desktop.shown) == 1


def test_only_ids_that_are_still_listed_are_remembered() -> None:
    desktop, page = FakeDesktop(False), Page(ID)
    session = Waiting(one(page), Phones(), one(page))
    refreshed(TrayApp(desktop, lambda: session), 3)
    assert len(desktop.asked) == 2


def test_nothing_is_looked_for_at_a_daemon_that_is_offline() -> None:
    class Down(Waiting):
        def snapshot(self) -> Snapshot:
            return Snapshot.offline(Offline("gone"))

    desktop = FakeDesktop()
    session = Down(one(Page(ID)))
    refreshed(TrayApp(desktop, lambda: session))
    assert desktop.asked == []


@pytest.mark.parametrize(("port", "asked"), [(7, 2), (1, 1)])
def test_this_computers_daemon_is_asked_too_if_it_is_another(port: int, asked: int) -> None:
    desktop = FakeDesktop()
    shown = Waiting(one(Page(ID)))
    local = FakeLocal(Local(running=True, startable=False))
    local.session = Waiting(one(Page(OTHER) if port == 7 else Page(ID)), port=port)
    tray = TrayApp(desktop, lambda: shown, find_local=lambda: local)  # type: ignore[arg-type,return-value]
    refreshed(tray, 3)
    assert len(desktop.asked) == asked
    assert "this computer" in desktop.asked[-1].text


@pytest.mark.parametrize(("pending", "wait"), [(True, 1.0), (False, 30.0)])
def test_the_poll_is_faster_while_a_code_is_out(pending: bool, wait: float) -> None:
    session = Waiting(Phones(pending=pending))
    tray = TrayApp(FakeDesktop(), lambda: session, interval_s=30.0)
    waits: list[float] = []

    def stop(timeout: float) -> bool:
        waits.append(timeout)
        tray._closing.set()
        return True

    tray._wake.wait = stop  # type: ignore[assignment,method-assign]
    tray._poll()
    assert waits == [wait]


def answered(code: int, body: Any, token: str | None = MUTATE) -> tuple[Phones, list[str]]:
    paths: list[str] = []

    def respond(method: str, path: str, sent: str) -> tuple[int, bytes]:
        paths.append(path)
        return code, json.dumps(body).encode()

    with answering(respond) as url:
        connection = Connection(url, None, token, "--url", None)
        session: Session = session_for(connection, connection, timeout=5)
        return session.phones(), paths


WAITING = {"id": ID, "number": "012345", "access": "read"}


def test_a_waiting_phone_is_read_with_a_token_only() -> None:
    found, _ = answered(200, {"waiting": [WAITING], "pending": True})
    assert [(p.sign_in.key, p.number, p.access) for p in found.waiting] == [(ID, "012345", "read")]
    assert found.pending
    assert answered(200, {"waiting": [WAITING], "pending": True}, None) == (Phones(), [])


@pytest.mark.parametrize(
    ("code", "body"),
    [
        (401, {}),
        (404, {}),
        (405, {}),
        (200, {"waiting": [{**WAITING, "id": "../x"}], "pending": True}),
        (200, {"waiting": [{**WAITING, "number": "1"}], "pending": True}),
        (200, {"waiting": [{**WAITING, "access": "all"}], "pending": True}),
    ],
)
def test_an_old_or_odd_daemon_has_no_phones(code: int, body: Any) -> None:
    assert answered(code, body)[0] == Phones()


def test_a_daemon_that_cannot_be_asked_just_now_says_so() -> None:
    with pytest.raises(ApiError):
        answered(500, {})


def test_a_phone_is_signed_in_at_a_real_daemon(
    daemon: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    place = phone_module.PhoneAddress(f"192.{168}.1.2", "local")
    monkeypatch.setattr(phone_module, "phone_addresses", lambda _: [place])
    minted = BallastClient(daemon, token=MUTATE, timeout=10).call(
        "POST", "/phone-pairing", {"access": "control"}
    )
    page = BallastClient(daemon, timeout=10)
    claim = page.call("POST", "/sign-in/claim", {"id": minted["id"]})
    desktop = FakeDesktop()
    session = connected(daemon)
    refreshed(TrayApp(desktop, lambda: session), 2)
    (question,) = desktop.asked
    number = claim["number"]
    assert f"{number[:3]} {number[3:]}" in question.text
    body = {"id": minted["id"], "secret": claim["secret"]}
    assert page.call("POST", "/sign-in/redeem", body)["state"] == "approved"
