"""The tray: what it shows, what it asks, what it sends and how it draws.

The daemon is the real app on a loopback port with the ``fake`` driver. pystray, GTK,
CoreFoundation, ``user32`` and ``osascript`` are fakes; no icon or dialog is ever opened.
"""

from __future__ import annotations

import ctypes
import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import uvicorn
from click.testing import CliRunner
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ballastd import hostos
from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.cli import EXIT_INVALID, main
from ballastd.client import BallastClient
from ballastd.tray import desktop as desktop_module
from ballastd.tray.app import TrayApp
from ballastd.tray.model import Health, Offline, Pool, Readiness, Snapshot, Status, Workload
from ballastd.tray.session import ActionFailed, Session, connect, dashboard_url
from ballastd.tray.view import (
    SEPARATOR,
    Action,
    Confirmation,
    Drain,
    Entry,
    Evict,
    OpenDashboard,
    Quit,
    Stop,
    build_menu,
    confirmation,
)
from tests.test_api import GIB, MUTATE, READ, make_config

BAD_TOKEN_PART = "unsendable" + "q" * 12
USERINFO = "user:pw"


def workload(workload_id: str = "w-1", **fields: Any) -> dict[str, Any]:
    return {
        "workload_id": workload_id,
        "spec_name": "small",
        "state": "running",
        "owner": "agent",
        "lease_id": f"lease-{workload_id}",
        "charges": {"host": 20 * GIB},
        **fields,
    }


def status(
    headroom: int | None = 500,
    capacity: int | None = 1000,
    workloads: list[dict[str, Any]] | None = None,
    leases: list[dict[str, Any]] | None = None,
    reservations: list[dict[str, Any]] | None = None,
) -> Status:
    return Status.model_validate(
        {
            "version": "1.2.3",
            "pools": [{"pool": "unified", "capacity_bytes": capacity, "headroom_bytes": headroom}],
            "workloads": workloads or [],
            "leases": leases or [],
            "reservations": reservations or [],
        }
    )


def held() -> Status:
    lease = {"lease_id": "lease-w-1", "workload_id": "w-1", "owner": "agent"}
    return status(workloads=[workload()], leases=[{**lease, "expires_in_s": 120.0}])


def healthy(found: Status) -> Snapshot:
    return Snapshot.judge(found, Readiness(ready=True))


def flatten(entries: tuple[Entry, ...]) -> list[Entry]:
    return [item for entry in entries for item in (entry, *flatten(entry.children))]


def actions(entries: tuple[Entry, ...]) -> list[Action]:
    return [entry.action for entry in flatten(entries) if entry.action is not None]


@pytest.mark.parametrize(
    ("headroom", "capacity", "health"),
    [
        (500, 1000, Health.HEALTHY),
        (100, 1000, Health.HEALTHY),
        (99, 1000, Health.LOW),
        (9999, 100_000, Health.LOW),
        (None, 1000, Health.LOW),
        (500, None, Health.LOW),
        (0, 0, Health.LOW),
        (-1, 1000, Health.LOW),
    ],
)
def test_health_follows_the_headroom(
    headroom: int | None, capacity: int | None, health: Health
) -> None:
    snapshot = healthy(status(headroom, capacity))
    assert snapshot.health is health
    assert ("under 10% headroom in unified" in snapshot.summary) is (health is Health.LOW)


def test_percent_is_rounded_down_and_unknown_stays_unknown() -> None:
    assert Pool(pool="p", capacity_bytes=100_000, headroom_bytes=9999).percent == 9
    assert Pool(pool="p", capacity_bytes=1000, headroom_bytes=None).percent is None


def test_not_ready_is_down_even_with_a_low_pool() -> None:
    readiness = Readiness.model_validate(
        {"ready": False, "checks": {"probe_sweep": {"ok": False}, "store": {"ok": True}}}
    )
    snapshot = Snapshot.judge(status(1), readiness)
    assert snapshot.health is Health.DOWN
    assert snapshot.summary == "ballastd 1.2.3 is not healthy (probe sweep)"
    assert snapshot.status is not None


def test_offline_is_down_without_figures() -> None:
    snapshot = Snapshot.offline(Offline("gone"))
    assert (snapshot.health, snapshot.summary, snapshot.status) == (Health.DOWN, "gone", None)


def test_answers_of_a_newer_daemon_may_have_more_fields() -> None:
    found = Status.model_validate(
        {
            "version": "9",
            "new": 1,
            "pools": [{"pool": "p", "new": 1}],
            "workloads": [workload(new={})],
            "leases": [],
        }
    )
    assert found.workloads[0].workload_id == "w-1"
    assert Readiness.model_validate({"ready": True, "new": 1}).ready


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({}, 30),
        ({"host": 5, "gpu": 7}, 12),
        ({"host": None, "gpu": 7}, 27),
        ({"host": 0}, 10),
    ],
)
def test_workload_bytes_take_usage_where_measured_else_the_charge(
    usage: dict[str, int | None], expected: int
) -> None:
    found = Workload.model_validate(workload(charges={"host": 20, "gpu": 10}, usage=usage))
    assert found.bytes == expected


def test_largest_is_the_biggest_running_workload_and_holders_are_what_a_drain_ends() -> None:
    found = status(
        workloads=[
            workload("big", state="starting", charges={"host": 90}),
            workload("mid", charges={"host": 50}),
            workload("tiny", charges={"host": 5}),
        ],
        leases=[{"lease_id": "l1", "workload_id": "mid", "owner": "a"}],
        reservations=[{"reservation_id": "r1"}],
    )
    assert found.largest is not None
    assert found.largest.workload_id == "mid"
    assert found.holders == {"l1", "r1"}
    assert status(workloads=[workload(state="stopping")]).largest is None


def test_a_busy_menu_offers_nothing_destructive() -> None:
    snapshot = healthy(held())
    idle = actions(build_menu(snapshot, dashboard=None))
    assert {type(a) for a in idle} == {Stop, Evict, Drain, Quit}
    busy = actions(build_menu(snapshot, dashboard="u", busy=True))
    assert busy == [OpenDashboard("u"), Quit()]


def test_an_offline_menu_has_no_figures_and_nothing_destructive() -> None:
    menu = build_menu(Snapshot.offline(Offline("gone")), dashboard=None)
    assert [e.text for e in flatten(menu)] == ["gone", "", "Quit tray"]


def test_stop_needs_a_lease_and_drain_needs_something_held() -> None:
    menu = build_menu(healthy(status(workloads=[workload(lease_id=None)])), dashboard=None)
    assert {type(a) for a in actions(menu)} == {Evict, Quit}
    reserved = healthy(status(reservations=[{"reservation_id": "r1"}]))
    assert Drain(0, 1, frozenset({"r1"})) in actions(build_menu(reserved, dashboard=None))


def test_menu_shows_figures_note_and_dashboard() -> None:
    menu = build_menu(healthy(held()), dashboard="http://h/ui", note="Drained")
    texts = [entry.text for entry in flatten(menu)]
    assert texts[:2] == ["ballastd 1.2.3 is healthy", "Drained"]
    for text in (
        "unified: 0.0 GiB of 0.0 GiB headroom (50%)",
        "Largest model loaded: small (20 GiB)",
        "Workloads: 1",
        "Leases: 1",
        "w-1: agent, expires in 2 min",
        "Open dashboard",
    ):
        assert text in texts
    unmeasured = build_menu(healthy(status(None)), dashboard=None)
    texts = [entry.text for entry in unmeasured]
    assert "unified: headroom not measured" in texts
    assert "Leases: none" in texts
    assert "Open dashboard" not in texts


@pytest.mark.parametrize(
    ("action", "words"),
    [
        (Stop("w-1", "l", "alice"), ("w-1", "alice")),
        (Evict("w-1", "alice"), ("w-1", "alice")),
        (Drain(2, 3, frozenset()), ("Leases: 2", "Reservations: 3")),
    ],
)
def test_confirmation_says_what_and_whose(
    action: Stop | Evict | Drain, words: tuple[str, ...]
) -> None:
    question = confirmation(action)
    assert all(word in question.text for word in words)
    assert question.title.endswith("?")
    assert question.button != "Cancel"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:7433", "http://127.0.0.1:7433/ui"),
        (f"https://{USERINFO}@host:1/base/?x=1#f", "https://host:1/base/ui"),
    ],
)
def test_dashboard_url_has_no_credentials(url: str, expected: str) -> None:
    session = connect(url=url, uds=None, token=READ, timeout=1, warn=lambda _: None)
    assert session.dashboard == expected


def test_no_dashboard_for_a_unix_socket() -> None:
    connection = SimpleNamespace(uds="/x.sock", url="http://127.0.0.1:1")
    assert dashboard_url(connection) is None  # type: ignore[arg-type]


Seen = list[tuple[str, str, dict[bytes, bytes], bytes]]


@pytest.fixture
def requests_seen() -> Seen:
    return []


def recording(app: ASGIApp, seen: Seen) -> ASGIApp:
    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        body = bytearray()
        entry = (scope["method"], scope["path"], dict(scope["headers"]))

        async def record() -> Message:
            message = await receive()
            body.extend(message.get("body", b""))
            return message

        try:
            await app(scope, record, send)
        finally:
            seen.append((*entry, bytes(body)))

    return wrapped


@pytest.fixture
def daemon(tmp_path: Path, requests_seen: Seen) -> Iterator[str]:
    settings = ServerSettings(
        config=make_config(tmp_path),
        driver="fake",
        auth=AuthConfig.from_tokens(read=[READ], mutate=[MUTATE]),
    )
    app = recording(create_app(settings), requests_seen)
    server = uvicorn.Server(uvicorn.Config(app, log_config=None, ws="none", lifespan="on"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive()
            assert time.monotonic() < deadline
            time.sleep(0.01)
        try:
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(10)


def session_for(url: str, token: str | None = MUTATE) -> Session:
    return connect(url=url, uds=None, token=token, timeout=10, warn=lambda _: None)


def lease(url: str, name: str = "small", owner: str = "agent") -> None:
    BallastClient(url, token=MUTATE, timeout=10).call(
        "POST", "/leases", {"workload": name, "owner": owner, "ttl_s": 3600}
    )


def figures(url: str) -> Status:
    found = session_for(url).snapshot().status
    assert found is not None
    return found


def offered(url: str, kind: type[Action]) -> Any:
    menu = build_menu(session_for(url).snapshot(), dashboard=None)
    return next(a for a in actions(menu) if isinstance(a, kind))


def test_snapshot_of_a_real_daemon(
    daemon: str, requests_seen: Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    lease(daemon)
    requests_seen.clear()
    monkeypatch.setenv("BALLASTD_READ_TOKEN", READ)
    monkeypatch.setenv("BALLASTD_MUTATE_TOKEN", MUTATE)
    session = session_for(daemon, None)
    snapshot = session.snapshot()
    found = snapshot.status
    assert found is not None
    assert snapshot.health is Health.HEALTHY
    assert found.pools[0].capacity_bytes == 64 * GIB
    assert found.pools[0].percent is not None
    assert found.workloads[0].owner == "agent"
    assert found.workloads[0].bytes > 0
    assert found.leases[0].expires_in_s is not None
    assert session.dashboard == f"{daemon}/ui"
    sent = {path: headers.get(b"authorization") for _, path, headers, _ in requests_seen}
    assert sent == {
        "/health": None,
        "/status": f"Bearer {READ}".encode(),
        "/ready": f"Bearer {READ}".encode(),
    }


@pytest.mark.parametrize("kind", [Stop, Evict])
def test_stop_and_evict_end_the_workload(daemon: str, kind: type[Stop] | type[Evict]) -> None:
    lease(daemon)
    action = offered(daemon, kind)
    note = session_for(daemon).perform(action)
    assert note.startswith(f"{action.workload_id} is ")
    assert figures(daemon).workloads == []


def test_drain_ends_everything_and_keeps_admission_open(daemon: str, requests_seen: Seen) -> None:
    lease(daemon)
    action = offered(daemon, Drain)
    assert session_for(daemon).perform(action) == "Drained"
    bodies = [json.loads(body) for _, path, _, body in requests_seen if path == "/drain"]
    assert bodies == [{"close": False}]
    assert figures(daemon).holders == frozenset()
    assert session_for(daemon).snapshot().health is Health.HEALTHY
    lease(daemon)


def test_drain_is_refused_when_holders_changed(daemon: str, requests_seen: Seen) -> None:
    lease(daemon)
    action = offered(daemon, Drain)
    lease(daemon, "pinned", "other")
    with pytest.raises(ActionFailed, match="Nothing was drained"):
        session_for(daemon).perform(action)
    assert not [path for _, path, _, _ in requests_seen if path == "/drain"]
    assert len(figures(daemon).leases) == 2


@pytest.mark.parametrize("kind", [Stop, Evict, Drain])
def test_a_read_token_changes_nothing(daemon: str, kind: type[Action]) -> None:
    lease(daemon)
    action = offered(daemon, kind)
    with pytest.raises(ActionFailed, match="Not allowed") as raised:
        session_for(daemon, READ).perform(action)
    assert READ not in str(raised.value)
    assert [w.state for w in figures(daemon).workloads] == ["running"]


def test_a_refusal_of_the_daemon_is_said(daemon: str) -> None:
    lease(daemon)
    stop = offered(daemon, Stop)
    with pytest.raises(ActionFailed, match="Refused: "):
        session_for(daemon).perform(Stop(stop.workload_id, stop.lease_id, "someone-else"))


def test_a_closed_daemon_is_down_but_still_shows_figures(daemon: str) -> None:
    BallastClient(daemon, token=MUTATE, timeout=10).call("POST", "/drain", {"close": True})
    snapshot = session_for(daemon).snapshot()
    assert snapshot.health is Health.DOWN
    assert "not healthy (admission)" in snapshot.summary
    assert snapshot.status is not None


def test_a_wrong_token_gives_an_offline_snapshot(daemon: str) -> None:
    wrong = "w" * 24
    snapshot = session_for(daemon, wrong).snapshot()
    assert snapshot == Snapshot.offline(Offline("ballastd did not accept the token"))
    assert wrong not in repr(snapshot)


@contextmanager
def foreign(code: int, body: bytes) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_DELETE = answer  # noqa: N815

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


@pytest.mark.parametrize(
    ("code", "body"),
    [
        (200, b"<html>hello</html>"),
        (200, b"{}"),
        (200, b"[1]"),
        (200, b""),
        (200, b'{"version": 1, "pools": [], "workloads": [], "leases": []}'),
        (302, b""),
        (404, b"<html></html>"),
        (500, b'{"error": "x"}'),
    ],
)
def test_a_foreign_server_is_offline_and_no_action_succeeds_there(code: int, body: bytes) -> None:
    with foreign(code, body) as url:
        session = session_for(url)
        snapshot = session.snapshot()
        with pytest.raises(ActionFailed):
            session.perform(Drain(0, 0, frozenset()))
    assert (snapshot.health, snapshot.status) == (Health.DOWN, None)


@pytest.mark.parametrize("action", [Stop("w", "l", "o"), Evict("w", "o"), Drain(0, 0, frozenset())])
def test_a_daemon_that_is_down(action: Stop | Evict | Drain) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        session = session_for(f"http://127.0.0.1:{sock.getsockname()[1]}")
        assert session.snapshot() == Snapshot.offline(Offline("ballastd is not reachable"))
        with pytest.raises(ActionFailed, match="did not answer"):
            session.perform(action)


@pytest.mark.parametrize("bad", ["\u20ac", "\r\nX: 1", "\x00", "\u00e9\x7f"])
def test_an_unsendable_token_is_never_quoted(
    bad: str, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    token = f"{BAD_TOKEN_PART}{bad}end"
    warnings: list[str] = []
    with pytest.raises(ValueError, match="bearer token") as raised:
        connect(url="http://127.0.0.1:1", uds=None, token=token, timeout=1, warn=warnings.append)
    assert BAD_TOKEN_PART not in str(raised.value) + repr(raised.value) + "".join(warnings)
    desktop = FakeDesktop()
    tray = TrayApp(desktop, lambda: session_for("http://127.0.0.1:1", token))
    tray.refresh()
    assert desktop.shown[-1][0] is Health.DOWN
    assert BAD_TOKEN_PART not in repr(desktop.shown)
    if "\x00" not in bad:
        done = CliRunner().invoke(main, ["tray", "--url", "http://127.0.0.1:1", "--token", token])
        assert done.exit_code == EXIT_INVALID
        assert "invalid_argument" in done.stderr
        assert BAD_TOKEN_PART not in done.output
    captured = capsys.readouterr()
    assert BAD_TOKEN_PART not in captured.out + captured.err + caplog.text


class FakeDesktop:
    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.shown: list[tuple[Health, str, tuple[Entry, ...]]] = []
        self.asked: list[Confirmation] = []
        self.notices: list[str] = []
        self.opened: list[str] = []
        self.stopped = False
        self.gate = threading.Event()
        self.gate.set()
        self.asking = threading.Event()
        self.clicked: Callable[[Action], None] | None = None
        self.polled = threading.Event()

    def run(self, on_ready: Callable[[], None], on_action: Callable[[Action], None]) -> None:
        self.clicked = on_action
        on_ready()
        assert self.polled.wait(5)

    def show(self, health: Health, title: str, menu: tuple[Entry, ...]) -> None:
        self.shown.append((health, title, menu))
        if title != "Connecting to ballastd":
            self.polled.set()

    def confirm(self, question: Confirmation) -> bool:
        self.asked.append(question)
        self.asking.set()
        assert self.gate.wait(5)
        return self.answer

    def notify(self, text: str) -> None:
        self.notices.append(text)

    def open_url(self, url: str) -> None:
        self.opened.append(url)

    def stop(self) -> None:
        self.stopped = True


class FakeSession(Session):
    outcome: str | Exception
    performed: list[object]

    def __init__(self, outcome: str | Exception = "done") -> None:
        client = BallastClient()
        super().__init__(reader=client, actor=client, dashboard=None)
        object.__setattr__(self, "outcome", outcome)
        object.__setattr__(self, "performed", [])

    def snapshot(self) -> Snapshot:
        return healthy(held())

    def perform(self, action: Stop | Evict | Drain) -> str:
        self.performed.append(action)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def finish() -> None:
    for thread in threading.enumerate():
        if thread.name.startswith("ballast-tray-"):
            thread.join(5)
            assert not thread.is_alive()


def last_actions(desktop: FakeDesktop) -> list[Action]:
    return actions(desktop.shown[-1][2])


EVICT = Evict("w-1", "agent")


@pytest.mark.parametrize(("answer", "performed"), [(True, [EVICT]), (False, [])])
def test_an_action_runs_only_after_a_yes(answer: bool, performed: list[object]) -> None:
    desktop, session = FakeDesktop(answer), FakeSession()
    tray = TrayApp(desktop, lambda: session)
    tray.refresh()
    tray.act(EVICT)
    finish()
    assert desktop.asked == [confirmation(EVICT)]
    assert session.performed == performed
    assert desktop.notices == (["done"] if answer else [])
    assert EVICT in last_actions(desktop)


def test_clicks_while_busy_are_ignored_and_the_session_is_the_one_seen() -> None:
    desktop, first, second = FakeDesktop(), FakeSession("one"), FakeSession("two")
    current = [first]
    tray = TrayApp(desktop, lambda: current[0])
    tray.refresh()
    desktop.gate.clear()
    tray.act(EVICT)
    assert desktop.asking.wait(5)
    current[0] = second
    tray.refresh()
    assert EVICT not in last_actions(desktop)
    tray.act(EVICT)
    desktop.gate.set()
    finish()
    assert len(desktop.asked) == 1
    assert (first.performed, second.performed) == ([EVICT], [])


def test_a_failure_becomes_the_note_and_a_notice() -> None:
    desktop = FakeDesktop()
    session = FakeSession(ActionFailed("Refused: no"))
    tray = TrayApp(desktop, lambda: session)
    tray.refresh()
    tray.act(EVICT)
    finish()
    assert desktop.notices == ["Refused: no"]
    assert desktop.shown[-1][2][1] == Entry("Refused: no")
    assert EVICT in last_actions(desktop)


def test_an_unexpected_error_still_ends_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    raised: list[object] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: raised.append(args.exc_type))
    desktop = FakeDesktop()
    session = FakeSession(RuntimeError("boom"))
    tray = TrayApp(desktop, lambda: session)
    tray.refresh()
    tray.act(EVICT)
    finish()
    assert raised == [RuntimeError]
    assert EVICT in last_actions(desktop)
    assert "Working\u2026" not in [e.text for e in desktop.shown[-1][2]]


def test_an_unchanged_view_is_shown_once() -> None:
    desktop = FakeDesktop()
    tray = TrayApp(desktop, FakeSession)
    tray.refresh()
    tray.refresh()
    assert len(desktop.shown) == 1


def test_dashboard_quit_and_clicks_before_a_connection() -> None:
    desktop = FakeDesktop()
    tray = TrayApp(desktop, FakeSession)
    tray.act(EVICT)
    assert desktop.asked == []
    url = session_for(f"http://{USERINFO}@127.0.0.1:9").dashboard
    assert url == "http://127.0.0.1:9/ui"
    tray.act(OpenDashboard(url))
    tray.act(Quit())
    assert desktop.opened == [url]
    assert desktop.stopped


def test_run_polls_until_the_desktop_ends() -> None:
    desktop = FakeDesktop()
    TrayApp(desktop, FakeSession, interval_s=60).run()
    finish()
    assert [title for _, title, _ in desktop.shown] == [
        "Connecting to ballastd",
        "ballastd 1.2.3 is healthy",
    ]


class FakeMenu:
    SEPARATOR = "----"

    def __init__(self, *items: Any) -> None:
        self.items = items


class FakeItem:
    def __init__(self, text: str, action: Any, enabled: bool = True) -> None:
        self.text, self.action, self.enabled = text, action, enabled


class FakeIcon:
    HAS_MENU = True

    def __init__(self, name: str, icon: Any, title: str) -> None:
        self.name, self.icon, self.title = name, icon, title
        self.menu: Any = None
        self.visible = False
        self.notices: list[tuple[str, str]] = []
        self.stopped = False

    def run(self, setup: Callable[[Any], None]) -> None:
        setup(self)

    def notify(self, text: str, title: str) -> None:
        self.notices.append((text, title))

    def stop(self) -> None:
        self.stopped = True


def fake_module(monkeypatch: pytest.MonkeyPatch, name: str, **members: Any) -> ModuleType:
    module = ModuleType(name)
    vars(module).update(members)
    monkeypatch.setitem(sys.modules, name, module)
    return module


class GError(Exception):
    pass


def fake_gi(monkeypatch: pytest.MonkeyPatch, host: bool | None, answer: int = 1) -> list[Any]:
    dialogs: list[Any] = []

    class Dialog:
        def __init__(self, **fields: Any) -> None:
            self.fields = fields
            self.buttons: list[tuple[str, int]] = []
            self.default: int | None = None
            self.destroyed = False
            dialogs.append(self)

        def add_button(self, text: str, response: int) -> None:
            self.buttons.append((text, response))

        def set_default_response(self, response: int) -> None:
            self.default = response

        def set_keep_above(self, above: bool) -> None:
            pass

        def run(self) -> int:
            return answer

        def destroy(self) -> None:
            self.destroyed = True

    def call_sync(*_: Any) -> Any:
        if host is None:
            raise GError
        return SimpleNamespace(unpack=lambda: (host,))

    gtk = SimpleNamespace(
        MessageDialog=Dialog,
        MessageType=SimpleNamespace(WARNING=2),
        ButtonsType=SimpleNamespace(NONE=0),
        ResponseType=SimpleNamespace(OK=1, CANCEL=0),
    )
    gio = SimpleNamespace(
        bus_get_sync=lambda *_: SimpleNamespace(call_sync=call_sync),
        BusType=SimpleNamespace(SESSION=1),
        DBusCallFlags=SimpleNamespace(NONE=0),
    )
    glib = SimpleNamespace(Error=GError, Variant=lambda *a: a, idle_add=lambda f: f())
    fake_module(monkeypatch, "gi.repository", GLib=glib, Gtk=gtk, Gio=gio)
    return dialogs


def on_system(monkeypatch: pytest.MonkeyPatch, system: str) -> None:
    monkeypatch.setattr(hostos, "is_windows", lambda: system == "windows")
    monkeypatch.setattr(hostos, "is_macos", lambda: system == "macos")
    monkeypatch.setattr(hostos, "is_linux", lambda: system == "linux")


def fake_pystray(monkeypatch: pytest.MonkeyPatch, icon: type[FakeIcon] = FakeIcon) -> None:
    fake_module(monkeypatch, "pystray", Icon=icon, Menu=FakeMenu, MenuItem=FakeItem)


def opened(monkeypatch: pytest.MonkeyPatch, system: str, warnings: list[str] | None = None) -> Any:
    fake_pystray(monkeypatch)
    on_system(monkeypatch, system)
    return desktop_module.open_desktop((warnings if warnings is not None else []).append)


@pytest.mark.parametrize("missing", ["pystray", "PIL"])
def test_without_the_extra_the_tray_says_what_to_install(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    fake_pystray(monkeypatch)
    for name in [n for n in sys.modules if n.split(".")[0] == missing]:
        monkeypatch.delitem(sys.modules, name)

    class Absent:
        def find_spec(self, name: str, *_: object) -> None:
            if name == missing:
                raise ModuleNotFoundError(name=name)

    monkeypatch.setattr(sys, "meta_path", [Absent(), *sys.meta_path])
    with pytest.raises(desktop_module.DesktopUnavailable, match=r"ballastd\[tray\]"):
        desktop_module.open_desktop(lambda _: None)
    done = CliRunner().invoke(main, ["tray", "--url", "http://127.0.0.1:1"])
    assert done.exit_code == EXIT_INVALID
    assert "tray_unavailable" in done.stderr
    assert "ballastd[tray]" in done.stderr


@pytest.mark.parametrize("system", ["linux", "windows"])
def test_a_backend_that_fails_to_load_is_explained(
    monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    on_system(monkeypatch, system)

    def fail(name: str) -> None:
        if name == "pystray":
            raise OSError("no display")

    monkeypatch.setattr("importlib.import_module", fail)
    with pytest.raises(desktop_module.DesktopUnavailable, match="OSError"):
        desktop_module.open_desktop(lambda _: None)


def test_a_backend_without_menus_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    class Plain(FakeIcon):
        HAS_MENU = False

    fake_pystray(monkeypatch, Plain)
    on_system(monkeypatch, "linux")
    with pytest.raises(desktop_module.DesktopUnavailable, match="AppIndicator"):
        desktop_module.open_desktop(lambda _: None)


@pytest.mark.parametrize(("host", "warned"), [(True, False), (False, True), (None, True)])
def test_linux_warns_if_no_program_shows_tray_icons(
    monkeypatch: pytest.MonkeyPatch, host: bool | None, warned: bool
) -> None:
    fake_gi(monkeypatch, host)
    warnings: list[str] = []
    opened(monkeypatch, "linux", warnings)
    assert warnings == ([desktop_module.NO_HOST] if warned else [])


@pytest.mark.parametrize(("answer", "agreed"), [(1, True), (0, False), (-4, False)])
def test_linux_dialog_has_no_as_default(
    monkeypatch: pytest.MonkeyPatch, answer: int, agreed: bool
) -> None:
    dialogs = fake_gi(monkeypatch, True, answer)
    desktop = opened(monkeypatch, "linux")
    assert desktop.confirm(Confirmation("T?", "text", "Go")) is agreed
    (dialog,) = dialogs
    assert dialog.buttons == [("Cancel", 0), ("Go", 1)]
    assert dialog.default == 0
    assert dialog.destroyed
    assert dialog.fields["secondary_text"] == "text"


def test_menu_items_click_inform_and_nest(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_gi(monkeypatch, True)
    desktop = opened(monkeypatch, "linux")
    clicked: list[Action] = []
    ready: list[bool] = []
    desktop.run(lambda: ready.append(True), clicked.append)
    icon = desktop._icon
    assert ready == [True]
    assert icon.visible
    menu = (
        Entry("A & B"),
        SEPARATOR,
        Entry("go", EVICT),
        Entry("sub", children=(Entry("q", Quit()),)),
    )
    desktop.show(Health.LOW, "t" * 300, menu)
    info, separator, go, sub = icon.menu.items
    assert (info.text, info.action, info.enabled) == ("A & B", None, False)
    assert separator == FakeMenu.SEPARATOR
    go.action(icon, go)
    sub.action.items[0].action(icon, None)
    assert clicked == [EVICT, Quit()]
    assert len(icon.title) == 127
    assert icon.title.endswith("\u2026")
    desktop.notify("n" * 255)
    desktop.notify("n" * 256)
    assert [len(text) for text, _ in icon.notices] == [255, 255]
    assert icon.notices[0][0] == "n" * 255
    assert icon.notices[1][0].endswith("\u2026")
    opened_urls: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened_urls.append)
    desktop.open_url("http://127.0.0.1:1/ui")
    desktop.stop()
    assert opened_urls == ["http://127.0.0.1:1/ui"]
    assert icon.stopped


def test_macos_changes_wait_for_the_main_loop_in_the_default_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocks: list[tuple[str, str, Callable[[], None]]] = []
    woken: list[str] = []
    fake_module(
        monkeypatch,
        "CoreFoundation",
        CFRunLoopGetMain=lambda: "main",
        CFRunLoopPerformBlock=lambda loop, mode, block: blocks.append((loop, mode, block)),
        CFRunLoopWakeUp=woken.append,
        kCFRunLoopDefaultMode="default",
    )
    desktop = opened(monkeypatch, "macos")
    desktop.run(lambda: None, lambda _: None)
    desktop.show(Health.HEALTHY, "title", (Entry("x"),))
    icon = desktop._icon
    assert (icon.visible, icon.title, icon.menu) == (False, "ballastd", None)
    assert [(loop, mode) for loop, mode, _ in blocks] == [("main", "default")] * 2
    assert woken == ["main"] * 2
    for _, _, block in blocks:
        block()
    assert (icon.visible, icon.title) == (True, "title")
    assert icon.menu.items[0].text == "x"


@pytest.mark.parametrize(
    ("code", "out", "agreed"), [(0, "Go\n", True), (0, "Cancel\n", False), (1, "", False)]
)
def test_macos_texts_are_arguments_and_never_part_of_the_script(
    monkeypatch: pytest.MonkeyPatch, code: int, out: str, agreed: bool
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert not kwargs.get("shell")
        calls.append(argv)
        return subprocess.CompletedProcess(argv, code, out, "")

    monkeypatch.setattr("subprocess.run", run)
    desktop = opened(monkeypatch, "macos")
    hostile = '-e" & (do shell script "x") & "'
    assert desktop.confirm(Confirmation(hostile, f"text {hostile}", "Go")) is agreed
    desktop.notify(hostile)
    for argv, texts in zip(
        calls, ([hostile, f"text {hostile}", "Go"], [hostile, "ballastd"]), strict=True
    ):
        assert argv[0] == "/usr/bin/osascript"
        split = argv.index("--")
        assert argv[split + 1 :] == texts
        assert hostile not in " ".join(argv[:split])
    assert 'default button "Cancel"' in " ".join(calls[0])


def test_windows_labels_escape_ampersands(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = opened(monkeypatch, "windows")
    desktop.show(Health.HEALTHY, "t", (Entry("a&b", children=(Entry("c & d", Quit()),)),))
    (outer,) = desktop._icon.menu.items
    assert outer.text == "a&&b"
    assert outer.action.items[0].text == "c && d"


@pytest.mark.parametrize(("answer", "agreed"), [(1, True), (2, False), (0, False)])
def test_windows_dialog_has_no_as_default(
    monkeypatch: pytest.MonkeyPatch, answer: int, agreed: bool
) -> None:
    calls: list[tuple[Any, ...]] = []

    def message_box(*args: Any) -> int:
        calls.append(args)
        return answer

    user32 = SimpleNamespace(MessageBoxW=message_box)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_, **__: user32, raising=False)
    desktop = opened(monkeypatch, "windows")
    assert desktop.confirm(Confirmation("T?", "text", "Go")) is agreed
    ((_, text, _, style),) = calls
    assert text == "T?\n\ntext"
    assert style & 0xF == 1
    assert style & 0xF00 == 0x100


def test_the_three_icons_differ_in_colour_and_in_shape() -> None:
    icons = [desktop_module.draw_icon(health).convert("RGBA") for health in Health]
    colours = {icon.getpixel((10, 32)) for icon in icons}
    assert len(colours) == 3
    white = (255, 255, 255, 255)
    shapes = {
        tuple(icon.getpixel((x, y)) == white for x in range(64) for y in range(64))
        for icon in icons
    }
    assert len(shapes) == 3
    assert all(any(shape) for shape in shapes)


def test_cli_runs_the_tray_and_warns_once(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = FakeDesktop()

    def open_desktop(warn: Callable[[str], None]) -> FakeDesktop:
        warn("same")
        warn("same")
        return desktop

    monkeypatch.setattr(desktop_module, "open_desktop", open_desktop)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        done = CliRunner().invoke(main, ["tray", "--url", url, "--interval", "60"])
        finish()
    assert done.exit_code == 0, done.output
    assert done.stderr.count("same") == 1
    assert desktop.shown[-1][1] == "ballastd is not reachable"


@pytest.mark.parametrize(
    "args",
    [["--url", "ftp://x"], ["--uds", ""], ["--timeout", "-1"], ["--interval", "0.5"]],
)
def test_cli_refuses_unusable_options(args: list[str]) -> None:
    assert CliRunner().invoke(main, ["tray", *args]).exit_code == EXIT_INVALID
