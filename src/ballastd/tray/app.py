"""The tray itself: poll the daemon, show the result, confirm and perform actions."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from functools import partial
from typing import Protocol

from ballastd.client import ApiError, DaemonUnreachable
from ballastd.tray.local import LocalDaemon
from ballastd.tray.model import Health, Local, Offline, Snapshot
from ballastd.tray.session import ActionFailed, Session
from ballastd.tray.setup import Blocked, NewComputer
from ballastd.tray.view import (
    Action,
    AnswerLink,
    Confirmation,
    Confirmed,
    Entry,
    OpenDashboard,
    Quit,
    SetUpLocal,
    StartLocal,
    build_menu,
    confirmation,
    sign_in_question,
)

__all__ = ["Desktop", "TrayApp"]

log = logging.getLogger("ballastd.tray")

Here = LocalDaemon | NewComputer | Blocked

_NOTE_S = 60.0
_CLAIM_S = 120.0
_CLAIM_POLL_S = 0.4


class Desktop(Protocol):
    """What the tray needs from the desktop it runs on."""

    def run(self, on_ready: Callable[[], None]) -> None:
        """Show the icon and handle clicks until :meth:`stop`. Needs the main thread."""

    def show(
        self,
        health: Health,
        title: str,
        menu: tuple[Entry, ...],
        on_action: Callable[[Action], None],
    ) -> None:
        """Replace what is shown. A click on this menu goes to this ``on_action``."""

    def confirm(self, question: Confirmation) -> bool:
        """Ask, with "no" as the default. Blocks; never called on the main thread."""

    def notify(self, text: str) -> None: ...

    def open_url(self, url: str) -> None: ...

    def stop(self) -> None: ...


def _in_background(work: Callable[..., None], *arguments: object) -> None:
    threading.Thread(target=work, args=arguments, name="ballast-tray-act", daemon=True).start()


class TrayApp:
    def __init__(
        self,
        desktop: Desktop,
        connect: Callable[[], Session],
        *,
        find_local: Callable[[], Here | None] = lambda: None,
        interval_s: float = 5.0,
    ) -> None:
        self._desktop = desktop
        self._connect = connect
        self._find_local = find_local
        self._interval_s = interval_s
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._closing = threading.Event()
        self._session: Session | None = None
        self._snapshot = Snapshot.offline(Offline("Connecting to ballastd"))
        self._local: tuple[Here, Local] | None = None
        self._welcomed = False
        self._announced: frozenset[str] = frozenset()
        self._sign_ins = 0
        self._note: str | None = None
        self._note_until = 0.0
        self._busy = False
        self._shown: tuple[object, ...] | None = None

    def run(self) -> None:
        self._desktop.run(self._start)
        self._closing.set()
        self._wake.set()

    def _start(self) -> None:
        self._render()
        threading.Thread(target=self._poll, name="ballast-tray-poll", daemon=True).start()

    def _poll(self) -> None:
        while not self._closing.is_set():
            self._wake.clear()
            try:
                self.refresh()
            except Exception as exc:  # noqa: BLE001
                log.warning("cannot update the tray: %s", type(exc).__name__)
            self._wake.wait(self._interval_s)

    def _redraw(self) -> None:
        """Draw during an action, which must go on even if the desktop cannot draw."""
        try:
            self._render()
        except Exception as exc:  # noqa: BLE001
            log.warning("cannot update the tray: %s", type(exc).__name__)

    def refresh(self) -> None:
        """Read the daemon once. Endpoint and tokens are resolved again each time."""
        session = None
        try:
            session = self._connect()
            snapshot = session.snapshot()
        except ValueError:
            snapshot = Snapshot.offline(Offline("The address or token of ballastd is not usable"))
        except Exception as exc:  # noqa: BLE001
            snapshot = Snapshot.offline(Offline(f"The tray failed ({type(exc).__name__})"))
        local = self._look_here(session)
        with self._lock:
            self._session, self._snapshot, self._local = session, snapshot, local
        self._render()
        self._announce(local)

    def _look_here(self, watched: Session | None) -> tuple[Here, Local] | None:
        try:
            daemon = self._find_local()
            return None if daemon is None else (daemon, daemon.look(watched))
        except Exception as exc:  # noqa: BLE001
            log.warning("cannot tell how ballastd is on this computer: %s", type(exc).__name__)
            return None

    def _announce(self, local: tuple[Here, Local] | None) -> None:
        """Once per request: a menu that nobody opens tells nobody."""
        if local is not None and local[1].new and not self._welcomed:
            self._welcomed = True
            self._desktop.notify("Welcome! Click this icon to set up ballastd on this computer")
        requests = () if local is None else local[1].requests
        new = [r for r in requests if r.fingerprint not in self._announced]
        self._announced = frozenset(r.fingerprint for r in requests)
        for request in new:
            name = request.name or "A dashboard"
            self._desktop.notify(f"{name} asks to link with this computer. Answer in this menu")

    def _render(self) -> None:
        with self._lock:
            if not self._busy and time.monotonic() >= self._note_until:
                self._note = None
            session, snapshot = self._session, self._snapshot
            dashboard = None if session is None else session.dashboard
            daemon, local = self._local or (None, None)
            menu = build_menu(
                snapshot, dashboard=dashboard, local=local, busy=self._busy, note=self._note
            )
            health, title = snapshot.health, snapshot.summary
            if local is not None and local.new:
                title, health = "ballastd is not set up on this computer yet", Health.LOW
            elif local is not None and not local.running:
                title = f"ballastd is not running on this computer. {title}"
                health = Health.LOW if health is Health.HEALTHY else health
            view = (health, title, menu)
            if self._shown == (session, daemon, *view):
                return
            self._desktop.show(*view, partial(self.act, session, daemon=daemon))
            self._shown = (session, daemon, *view)

    def act(self, session: Session | None, action: Action, daemon: Here | None = None) -> None:
        """Handle a click on a menu made from the figures of ``session`` and ``daemon``.

        Returns at once, as this is the thread that draws the menu.
        """
        match action:
            case Quit():
                self._desktop.stop()
            case OpenDashboard():
                with self._lock:
                    self._sign_ins += 1
                    turn = self._sign_ins
                whose = daemon.session if action.local and daemon is not None else session
                _in_background(self._open, whose, action.url, turn)
            case StartLocal():
                if daemon is not None:
                    self._begin(daemon.start)
            case SetUpLocal():
                if daemon is not None:
                    self._begin(daemon.start, action)
            case AnswerLink():
                if daemon is not None:
                    question = None if action.access is None else action
                    self._begin(partial(daemon.answer, action), question)
            case _:
                if session is not None:
                    self._begin(partial(session.perform, action), action)

    def _begin(self, work: Callable[[], str], ask: Confirmed | None = None) -> None:
        with self._lock:
            if self._busy:
                return
            self._busy = True
        _in_background(self._perform, work, ask)

    def _open(self, session: Session | None, url: str, turn: int) -> None:
        """Open the page and sign it in, if the user confirms the number that it shows.

        The address holds the ID of the sign-in, never a token. A later click takes over.
        """
        sign_in = None if session is None else session.begin_sign_in()
        self._desktop.open_url(url if sign_in is None else f"{url}#sign-in={sign_in.key}")
        if sign_in is None:
            return
        deadline = time.monotonic() + _CLAIM_S
        try:
            number = sign_in.number()
            while number is None and time.monotonic() < deadline and turn == self._sign_ins:
                if self._closing.wait(_CLAIM_POLL_S):
                    return
                number = sign_in.number()
            if number is not None and self._desktop.confirm(sign_in_question(number)):
                sign_in.approve(number)
            else:
                sign_in.refuse()
        except (ApiError, DaemonUnreachable, ValueError):
            self._desktop.notify("The browser was not signed in. Open the dashboard again")

    def _perform(self, work: Callable[[], str], ask: Confirmed | None) -> None:
        note = None
        try:
            if ask is None or self._desktop.confirm(confirmation(ask)):
                self._set_note("Working\u2026")
                note = work()
        except ActionFailed as failure:
            note = str(failure)
        finally:
            with self._lock:
                self._busy = False
                self._note = note
                self._note_until = time.monotonic() + _NOTE_S
            self._redraw()
            self._wake.set()
        if note is not None:
            self._desktop.notify(note)

    def _set_note(self, note: str) -> None:
        with self._lock:
            self._note = note
        self._redraw()
