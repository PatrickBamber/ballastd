"""The tray itself: poll the daemon, show the result, confirm and perform actions."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from functools import partial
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

log = logging.getLogger("ballastd.tray")

_NOTE_S = 60.0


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
        with self._lock:
            self._session, self._snapshot = session, snapshot
        self._render()

    def _render(self) -> None:
        with self._lock:
            if not self._busy and time.monotonic() >= self._note_until:
                self._note = None
            session, snapshot = self._session, self._snapshot
            dashboard = None if session is None else session.dashboard
            menu = build_menu(snapshot, dashboard=dashboard, busy=self._busy, note=self._note)
            view = (snapshot.health, snapshot.summary, menu)
            if self._shown == (session, *view):
                return
            self._desktop.show(*view, partial(self.act, session))
            self._shown = (session, *view)

    def act(self, session: Session | None, action: Action) -> None:
        """Handle a click on a menu made from the figures of ``session``.

        Returns at once, as this is the thread that draws the menu.
        """
        match action:
            case Quit():
                self._desktop.stop()
            case OpenDashboard():
                self._desktop.open_url(action.url)
            case _:
                with self._lock:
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
                self._note_until = time.monotonic() + _NOTE_S
            self._redraw()
            self._wake.set()
        if note is not None:
            self._desktop.notify(note)

    def _set_note(self, note: str) -> None:
        with self._lock:
            self._note = note
        self._redraw()
