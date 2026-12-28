"""The daemon of the tray's own computer, and signing a browser in from the tray.

The service manager is never called and no icon, dialog or browser is opened.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from ballastd import service
from ballastd.client import ApiError, ApiResponse, BallastClient
from ballastd.tray import app as app_module
from ballastd.tray import local as local_module
from ballastd.tray.app import TrayApp
from ballastd.tray.local import LocalDaemon, find_local
from ballastd.tray.model import Health, LinkRequest, Local
from ballastd.tray.session import ActionFailed, Session, SignIn
from ballastd.tray.view import (
    Action,
    AnswerLink,
    Entry,
    OpenDashboard,
    StartLocal,
    build_menu,
    confirmation,
    sign_in_question,
)
from tests.test_api import MUTATE, READ
from tests.test_tray import (
    FakeDesktop,
    FakeSession,
    Seen,
    actions,
    daemon,
    finish,
    flatten,
    healthy,
    held,
    last_actions,
    requests_seen,
    session_for,
    wait_until,
)

__all__ = ["FakeLocal", "actions", "daemon", "menu", "requests_seen"]

ASKING = "ab" * 32
KEY = "k" * 24
NOWHERE = "http://127.0.0.1:1"
UNIT = Path("/nowhere/ballastd.service")
INSTALLED: Any = ("systemd", service.ServicePaths(UNIT, UNIT, UNIT, None))
SECRETS = (READ, MUTATE)


def local_daemon(url: str, installed: Any = INSTALLED, token: str = MUTATE) -> LocalDaemon:
    return LocalDaemon(session_for(url, token), installed)


Call = tuple[str, str, str | None, Any]


@contextmanager
def serving(
    calls: list[Call], links: Any = None, *, health: int = 200, change: int = 200
) -> Iterator[str]:
    """Records each request with its token and body."""

    class Handler(BaseHTTPRequestHandler):
        def respond(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            sent = self.headers.get("Authorization")
            calls.append((self.command, self.path, sent, json.loads(body) if body else None))
            code, data = change, b"{}"
            if self.path == "/health":
                code = health
            elif self.command == "GET":
                code, data = (200, json.dumps(links).encode()) if links else (404, b"{}")
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = respond  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def dashboards(*accesses: str | None) -> dict[str, Any]:
    return {
        "enabled": True,
        "dashboards": [
            {"fingerprint": f"{index}" * 64, "name": f"d{index}", "access": access}
            for index, access in enumerate(accesses)
        ],
    }


@pytest.mark.parametrize(("installed", "startable"), [(INSTALLED, True), (None, False)])
def test_a_daemon_that_is_down_can_be_started_only_if_installed(
    installed: Any, startable: bool
) -> None:
    found = local_daemon(NOWHERE, installed).look(None)
    assert found == Local(running=False, startable=startable)


def test_something_else_on_the_port_is_neither_running_nor_startable() -> None:
    calls: list[Call] = []
    with serving(calls, health=500) as url:
        assert local_daemon(url).look(None) == Local(running=False, startable=False)


def test_only_dashboards_without_access_are_requests() -> None:
    calls: list[Call] = []
    with serving(calls, dashboards(None, "read", "control", None)) as url:
        found = local_daemon(url).look(None)
    assert found.running
    assert [r.name for r in found.requests] == ["d0", "d3"]
    assert [(m, p, a) for m, p, a, _ in calls] == [
        ("GET", "/health", None),
        ("GET", "/links", f"Bearer {MUTATE}"),
    ]


def test_without_a_token_a_request_can_only_be_refused() -> None:
    with serving([], {**dashboards(None), "may_share": False}) as url:
        found = local_daemon(url).look(None)
    (entry,) = [e for e in menu(found) if "asks to link" in e.text]
    answers = [a for a in actions(entry.children) if isinstance(a, AnswerLink)]
    assert [a.access for a in answers] == [None]
    assert any("has to run with a token" in e.text for e in entry.children)


@pytest.mark.parametrize("links", [None, {"enabled": "yes"}, {"dashboards": 1}])
def test_a_daemon_that_tells_no_requests_has_none(links: Any) -> None:
    calls: list[Call] = []
    with serving(calls, links) as url:
        assert local_daemon(url).look(None).requests == ()


def test_its_own_dashboard_is_named_only_if_another_daemon_is_shown() -> None:
    calls: list[Call] = []
    with serving(calls) as url:
        here = local_daemon(url)
        assert here.look(None).dashboard == f"{url}/ui"
        assert here.look(session_for(url, READ)).dashboard is None
        assert here.look(session_for(NOWHERE)).dashboard == f"{url}/ui"


@pytest.mark.parametrize(
    ("access", "call"),
    [
        ("read", ("POST", f"/links/dashboards/{ASKING}/approve", {"access": "read"})),
        ("control", ("POST", f"/links/dashboards/{ASKING}/approve", {"access": "control"})),
        (None, ("POST", f"/links/dashboards/{ASKING}/refuse", None)),
    ],
)
def test_an_answer_is_sent_with_the_token_that_may_change(
    access: Any, call: tuple[str, str, Any]
) -> None:
    calls: list[Call] = []
    with serving(calls) as url:
        said = local_daemon(url).answer(AnswerLink(ASKING, "Laptop", access))
    assert [(m, p, b) for m, p, _, b in calls] == [call]
    assert calls[0][2] == f"Bearer {MUTATE}"
    assert said.startswith("Laptop ")


def test_an_answer_that_fails_says_that_nothing_changed() -> None:
    calls: list[Call] = []
    with serving(calls, change=409) as url, pytest.raises(ActionFailed) as failed:
        local_daemon(url).answer(AnswerLink(ASKING, "Laptop", "control"))
    assert "Nothing was changed" in str(failed.value)


def test_start_goes_to_the_service_of_this_user(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[tuple[Any, ...]] = []
    monkeypatch.setattr(service, "start", lambda *args: started.append(args))
    assert "starting" in local_daemon(NOWHERE).start()
    assert started == [("systemd", "user", UNIT)]


@pytest.mark.parametrize(
    "error", [service.ServiceError(f"token {MUTATE}"), OSError(f"token {MUTATE}")]
)
def test_a_start_that_fails_quotes_nothing(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(*args: object) -> None:
        raise error

    monkeypatch.setattr(service, "start", fail)
    with pytest.raises(ActionFailed) as failed:
        local_daemon(NOWHERE).start()
    assert MUTATE not in str(failed.value)
    assert "system log" in str(failed.value)


def test_nothing_is_started_if_nothing_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[object] = []
    monkeypatch.setattr(service, "start", lambda *args: started.append(args))
    with pytest.raises(ActionFailed):
        local_daemon(NOWHERE, None).start()
    assert started == []


def test_this_computers_daemon_is_found_whatever_the_terminal_points_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(local_module, "installed_service", lambda: None)
    assert find_local() is None
    directory = tmp_path / "ballastd"
    directory.mkdir()
    (directory / "ballastd.toml").write_text("[api]\nport = 7999\n")
    monkeypatch.setenv("BALLAST_URL", "http://elsewhere.example:1")
    monkeypatch.setenv("BALLAST_TOKEN", "e" * 24)
    found = find_local()
    assert found is not None
    assert [(c.url, c.token) for c in found.session.connections] == [
        ("http://127.0.0.1:7999", None)
    ] * 2


@pytest.mark.parametrize("generated", [True, False])
def test_only_a_service_that_ballast_wrote_can_be_started(
    monkeypatch: pytest.MonkeyPatch, generated: bool
) -> None:
    monkeypatch.setattr(service, "resolve_platform", lambda _: "systemd")
    monkeypatch.setattr(service, "service_paths", lambda *args: INSTALLED[1])
    monkeypatch.setattr(service, "is_generated", lambda *args: generated)
    assert local_module.installed_service() == (INSTALLED if generated else None)


REQUEST = LinkRequest(ASKING, "Laptop")
DOWN = Local(running=False, startable=True)


def menu(local: Local, **more: Any) -> tuple[Entry, ...]:
    return build_menu(healthy(held()), dashboard="http://here/ui", local=local, **more)


def test_the_menu_of_a_stopped_daemon_offers_to_start_it() -> None:
    assert StartLocal() in actions(menu(DOWN))
    assert StartLocal() not in actions(menu(DOWN, busy=True))
    absent = menu(Local(running=False, startable=False))
    assert StartLocal() not in actions(absent)
    assert any("not running" in e.text for e in absent)
    assert StartLocal() not in actions(menu(Local(running=True, startable=False)))


def test_a_request_shows_the_whole_key_and_three_answers() -> None:
    found = menu(Local(running=True, startable=False, requests=(REQUEST,)))
    (entry,) = [e for e in found if "asks to link" in e.text]
    shown = "".join(c.text for c in entry.children).replace(" ", "")
    assert ASKING in shown
    assert [a for a in actions(entry.children) if isinstance(a, AnswerLink)] == [
        AnswerLink(ASKING, "Laptop", access) for access in ("read", "control", None)
    ]
    busy = menu(Local(running=True, startable=False, requests=(REQUEST,)), busy=True)
    assert not any(isinstance(a, AnswerLink) for a in actions(busy))
    for access in ("read", "control"):
        question = confirmation(AnswerLink(ASKING, "Laptop", access))
        assert ASKING in question.text.replace(" ", "").replace("\n", "")


def test_each_dashboard_is_named_by_its_machine() -> None:
    found = held().model_copy(update={"display_name": "Spark"})
    other = Local(running=True, startable=False, dashboard="http://mine/ui")
    entries = build_menu(healthy(found), dashboard="http://spark/ui", local=other)
    links = {e.text: e.action for e in flatten(entries) if isinstance(e.action, OpenDashboard)}
    assert links == {
        "Open Spark dashboard": OpenDashboard("http://spark/ui"),
        "Open this computer's own dashboard": OpenDashboard("http://mine/ui", local=True),
    }


class FakeLocal:
    def __init__(self, found: Local, outcome: str | Exception = "done") -> None:
        self.found = found
        self.outcome = outcome
        self.answered: list[AnswerLink] = []
        self.starts = 0
        self.session = FakeSession(port=7)

    def look(self, watched: Session | None) -> Local:
        return self.found

    def _end(self) -> str:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    def start(self) -> str:
        self.starts += 1
        return self._end()

    def answer(self, action: AnswerLink) -> str:
        self.answered.append(action)
        return self._end()


def tray_with(desktop: FakeDesktop, here: FakeLocal, session: Session | None = None) -> TrayApp:
    shown = session or FakeSession()
    tray = TrayApp(desktop, lambda: shown, find_local=lambda: here)  # type: ignore[arg-type,return-value]
    tray.refresh()
    return tray


@pytest.mark.parametrize("outcome", ["ballastd is starting", ActionFailed("could not start")])
def test_start_is_done_without_a_question_and_its_end_is_said(
    outcome: str | Exception,
) -> None:
    desktop, here = FakeDesktop(), FakeLocal(DOWN, outcome)
    tray_with(desktop, here)
    health, title, _, _ = desktop.shown[-1]
    assert health is Health.LOW
    assert "not running on this computer" in title
    desktop.click(StartLocal())
    finish()
    assert here.starts == 1
    assert desktop.asked == []
    assert desktop.notices == [str(outcome)]


@pytest.mark.parametrize("yes", [True, False])
@pytest.mark.parametrize("access", ["read", "control", None])
def test_a_link_is_answered_only_after_a_yes_and_refused_at_once(yes: bool, access: Any) -> None:
    desktop = FakeDesktop(yes)
    here = FakeLocal(Local(running=True, startable=False, requests=(REQUEST,)))
    tray_with(desktop, here)
    answer = AnswerLink(ASKING, "Laptop", access)
    desktop.click(answer)
    finish()
    assert desktop.asked == ([] if access is None else [confirmation(answer)])
    assert here.answered == ([answer] if yes or access is None else [])


def test_a_request_is_announced_once() -> None:
    desktop = FakeDesktop()
    here = FakeLocal(Local(running=True, startable=False, requests=(REQUEST,)))
    tray = tray_with(desktop, here)
    tray.refresh()
    assert len(desktop.notices) == 1
    here.found = Local(running=True, startable=False)
    tray.refresh()
    here.found = Local(running=True, startable=False, requests=(REQUEST,))
    tray.refresh()
    assert len(desktop.notices) == 2


def test_a_menu_acts_on_the_local_daemon_it_was_made_for() -> None:
    desktop = FakeDesktop()
    requests = Local(running=True, startable=False, requests=(REQUEST,))
    first, second = FakeLocal(requests), FakeLocal(requests)
    current = [first]
    shown = FakeSession()
    tray = TrayApp(desktop, lambda: shown, find_local=lambda: current[0])  # type: ignore[arg-type,return-value]
    tray.refresh()
    current[0] = second
    tray.refresh()
    assert len(desktop.shown) == 2
    desktop.click(AnswerLink(ASKING, "Laptop", None), menu=0)
    finish()
    assert (len(first.answered), len(second.answered)) == (1, 0)


def test_a_local_daemon_that_cannot_be_looked_at_leaves_the_rest() -> None:
    def fail() -> LocalDaemon:
        raise ValueError(f"token {MUTATE}")

    desktop = FakeDesktop()
    TrayApp(desktop, FakeSession, find_local=fail).refresh()
    assert desktop.shown[-1][0] is Health.HEALTHY
    assert StartLocal() not in last_actions(desktop)


class Page:
    """The sign-in as the tray sees it: the numbers it is told, then what it sends."""

    def __init__(self, *numbers: str | Exception | None) -> None:
        self.key = KEY
        self.numbers = list(numbers)
        self.sent: list[tuple[str, str]] = []
        self.looks = 0

    def number(self) -> str | None:
        self.looks += 1
        found = self.numbers.pop(0) if len(self.numbers) > 1 else self.numbers[0]
        if isinstance(found, Exception):
            raise found
        return found

    def approve(self, number: str) -> None:
        self.sent.append(("approve", number))

    def refuse(self) -> None:
        self.sent.append(("refuse", ""))


class SigningSession(FakeSession):
    page: Page | None

    def __init__(self, page: Page | None, port: int = 1) -> None:
        super().__init__(port=port)
        object.__setattr__(self, "page", page)

    def begin_sign_in(self) -> SignIn | None:
        return self.page  # type: ignore[return-value]


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "_CLAIM_POLL_S", 0.005)


URL = "http://127.0.0.1:1/ui"
OPEN = OpenDashboard(URL)


def open_dashboard(desktop: FakeDesktop, session: Session) -> TrayApp:
    tray = TrayApp(desktop, lambda: session)
    tray.refresh()
    tray.act(session, OPEN)
    finish()
    return tray


@pytest.mark.parametrize(("yes", "sent"), [(True, ("approve", "123456")), (False, ("refuse", ""))])
def test_the_number_is_compared_before_the_browser_is_signed_in(
    quick: None, yes: bool, sent: tuple[str, str]
) -> None:
    desktop, page = FakeDesktop(yes), Page(None, None, "123456")
    open_dashboard(desktop, SigningSession(page))
    assert desktop.opened == [f"{URL}#sign-in={KEY}"]
    assert desktop.asked == [sign_in_question("123456")]
    assert "123 456" in desktop.asked[0].text
    assert page.sent == [sent]


def test_a_page_that_never_shows_a_number_is_refused_without_a_question(
    quick: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "_CLAIM_S", 0.05)
    desktop, page = FakeDesktop(), Page(None)
    open_dashboard(desktop, SigningSession(page))
    assert desktop.asked == []
    assert page.sent == [("refuse", "")]


def test_without_a_sign_in_the_plain_address_is_opened() -> None:
    desktop = FakeDesktop()
    open_dashboard(desktop, SigningSession(None))
    assert desktop.opened == [URL]
    assert desktop.asked == []


@pytest.mark.parametrize(
    "error",
    [ApiError(ApiResponse(409, {"error": {"message": f"token {MUTATE}"}})), ValueError(MUTATE)],
)
def test_a_sign_in_that_fails_is_said_without_quoting_it(quick: None, error: Exception) -> None:
    desktop = FakeDesktop()
    open_dashboard(desktop, SigningSession(Page(error)))
    assert desktop.asked == []
    (notice,) = desktop.notices
    assert "not signed in" in notice
    assert MUTATE not in notice


def test_a_later_click_takes_over(quick: None) -> None:
    desktop = FakeDesktop()
    first, second = Page(None), Page("654321")
    session = SigningSession(first)
    tray = TrayApp(desktop, lambda: session)
    tray.refresh()
    tray.act(session, OPEN)
    wait_until(lambda: first.looks > 1)
    tray.act(SigningSession(second), OPEN)
    finish()
    assert first.sent == [("refuse", "")]
    assert second.sent == [("approve", "654321")]


@pytest.mark.parametrize("local", [True, False])
def test_each_dashboard_is_signed_in_by_its_own_daemon(quick: None, local: bool) -> None:
    desktop = FakeDesktop()
    shown, mine = SigningSession(Page("111111")), SigningSession(Page("222222"), port=7)
    here = FakeLocal(Local(running=True, startable=False))
    here.session = mine
    tray = TrayApp(desktop, lambda: shown, find_local=lambda: here)  # type: ignore[arg-type,return-value]
    tray.refresh()
    action: Action = OpenDashboard(URL, local=local)
    desktop.click(action)
    finish()
    assert desktop.asked == [sign_in_question("222222" if local else "111111")]


@pytest.mark.parametrize("token", [MUTATE, READ])
def test_the_tray_signs_a_page_in_at_a_real_daemon(
    quick: None, daemon: str, requests_seen: Seen, token: str
) -> None:
    anybody = BallastClient(daemon, timeout=10)
    claimed: list[dict[str, str]] = []

    class Browser(FakeDesktop):
        def open_url(self, url: str) -> None:
            super().open_url(url)
            key = url.partition("#sign-in=")[2]

            def claim() -> None:
                page = anybody.call("POST", "/sign-in/claim", {"id": key})
                claimed.append({**page, "id": key})

            threading.Thread(target=claim, name="ballast-tray-browser", daemon=True).start()

    desktop, session = Browser(), session_for(daemon, token)
    open_dashboard(desktop, session)
    (page,) = claimed
    assert desktop.asked == [sign_in_question(page["number"])]
    given = anybody.call("POST", "/sign-in/redeem", {k: page[k] for k in ("id", "secret")})
    assert given["state"] == "approved"
    said = [*desktop.opened, *desktop.notices, *(q.text for q in desktop.asked)]
    said += [path for _, path, _, _ in requests_seen]
    for secret in (*SECRETS, page["secret"], given["token"]):
        assert not [text for text in said if secret in text]


def test_no_sign_in_is_asked_for_without_a_token(daemon: str, requests_seen: Seen) -> None:
    assert session_for(daemon, None).begin_sign_in() is None
    assert requests_seen == []
