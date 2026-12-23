"""The tray itself: poll the daemon, show the result, confirm and perform actions."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Protocol

from ballastd.tray.model import Health, Offline, Snapshot
from ballastd.tray.session import ActionFailed, Session
from ballastd.tray.view import (
    Action,
    Confirmation,
    Destructive,
    Entry,
    OpenDashboard,
    Quit,
    build_menu,
    confirmation,
)

__all__ = ["Desktop", "TrayApp"]


class Desktop(Protocol):
    """What the tray needs from the desktop it runs on."""

    def run(self, on_ready: Callable[[], None], on_action: Callable[[Action], None]) -> None:
        """Show the icon and handle clicks until :meth:`stop`. Needs the main thread."""

    def show(self, health: Health, title: str, menu: tuple[Entry, ...]) -> None: ...

    def confirm(self, question: Confirmation) -> bool:
        """Ask, with "no" as the default. Blocks; never called on the main thread."""

    def notify(self, text: str) -> None: ...

    def open_url(self, url: str) -> None: ...

    def stop(self) -> None: ...


class TrayApp:
    def __init__(
        self, desktop: Desktop, connect: Callable[[], Session], *, interval_s: float = 5.0
    ) -> None:
        self._desktop = desktop
        self._connect = connect
        self._interval_s = interval_s
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._closing = threading.Event()
        self._session: Session | None = None
        self._snapshot = Snapshot.offline(Offline("Connecting to ballastd"))
        self._note: str | None = None
        self._busy = False
        self._shown: tuple[Health, str, tuple[Entry, ...]] | None = None

    def run(self) -> None:
        self._desktop.run(self._start, self.act)
        self._closing.set()
        self._wake.set()

    def _start(self) -> None:
        self._render()
        threading.Thread(target=self._poll, name="ballast-tray-poll", daemon=True).start()

    def _poll(self) -> None:
        while not self._closing.is_set():
            self._wake.clear()
            self.refresh()
            self._wake.wait(self._interval_s)

    def refresh(self) -> None:
        """Read the daemon once. Endpoint and tokens are resolved again each time."""
        session = None
        try:
            session = self._connect()
            snapshot = session.snapshot()
        except ValueError:
            snapshot = Snapshot.offline(Offline("The address or token of ballastd is not usable"))
        with self._lock:
            self._session, self._snapshot = session, snapshot
        self._render()

    def _render(self) -> None:
        with self._lock:
            session, snapshot = self._session, self._snapshot
            dashboard = None if session is None else session.dashboard
            menu = build_menu(snapshot, dashboard=dashboard, busy=self._busy, note=self._note)
            view = (snapshot.health, snapshot.summary, menu)
            if view == self._shown:
                return
            self._shown = view
            self._desktop.show(*view)

    def act(self, action: Action) -> None:
        """Handle a click. Returns at once, as this is the thread that draws the menu."""
        match action:
            case Quit():
                self._desktop.stop()
            case OpenDashboard():
                self._desktop.open_url(action.url)
            case _:
                with self._lock:
                    session = self._session
                    if self._busy or session is None:
                        return
                    self._busy = True
                threading.Thread(
                    target=self._perform,
                    args=(session, action),
                    name="ballast-tray-act",
                    daemon=True,
                ).start()

    def _perform(self, session: Session, action: Destructive) -> None:
        note = None
        try:
            if self._desktop.confirm(confirmation(action)):
                self._set_note("Working\u2026")
                note = session.perform(action)
        except ActionFailed as failure:
            note = str(failure)
        finally:
            with self._lock:
                self._busy = False
                self._note = note
            self._render()
            self._wake.set()
        if note is not None:
            self._desktop.notify(note)

    def _set_note(self, note: str) -> None:
        with self._lock:
            self._note = note
        self._render()
