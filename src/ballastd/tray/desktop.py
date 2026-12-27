"""The tray icon, dialogs and notifications of Linux, macOS and Windows.

pystray draws the icon and its menu, Pillow the image. Two things pystray leaves open are
settled here. On macOS a click is matched with the menu that is current when it is handled,
and AppKit may only be used on the main thread, so every change waits there until no menu
is open. On Windows a new menu destroys the one that is open, so changes wait there, too.
On Linux its last resort, plain X11, has no menu, so it is refused.
"""

from __future__ import annotations

import ctypes
import importlib
import io
import os
import subprocess
import threading
import webbrowser
from collections.abc import Callable
from importlib.resources import files
from queue import Empty, SimpleQueue
from typing import TYPE_CHECKING, Any

from ballastd import hostos
from ballastd.tray.model import Health
from ballastd.tray.view import SEPARATOR, Action, Confirmation, Entry

if TYPE_CHECKING:
    from PIL.Image import Image

    from ballastd.tray.app import Desktop

__all__ = ["DesktopUnavailable", "load_icon", "open_desktop", "require_backend"]

_NAME = "ballast-tray"
_TITLE = "ballastd"
_TITLE_LIMIT = 127
_NOTICE_LIMIT = 255
_COLOURS = {Health.HEALTHY: "green", Health.LOW: "amber", Health.DOWN: "red"}

_LINUX_HELP = (
    "no tray support for Python found. Install the system packages of PyGObject and "
    "AppIndicator (Debian/Ubuntu: python3-gi gir1.2-ayatanaappindicator3-0.1) and use an "
    "environment that can see them; see docs/SETUP.md"
)
NO_HOST = (
    "this desktop shows no tray icons. GNOME needs the AppIndicator extension. Until then, "
    "use the dashboard at /ui"
)


class DesktopUnavailable(Exception):
    """This session cannot show a tray icon. The text says what to do."""


def load_icon(health: Health) -> Image:
    """The picture that the web GUI shows too: ``web/status-*.png``, to be replaced at will."""
    from PIL import Image  # noqa: PLC0415

    name = f"status-{_COLOURS[health]}.png"
    data = files("ballastd").joinpath("web", name).read_bytes()
    return Image.open(io.BytesIO(data)).convert("RGBA")


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[: limit - 1]}\u2026"


class _PystrayDesktop:
    """What the platforms share; each one brings its dialog and its thread rules."""

    def __init__(self, pystray: Any) -> None:
        self._pystray = pystray
        self._health = Health.DOWN
        self._icon = pystray.Icon(_NAME, load_icon(self._health), _TITLE)

    def run(self, on_ready: Callable[[], None]) -> None:
        def setup(icon: Any) -> None:
            self._on_main(lambda: setattr(icon, "visible", True))
            on_ready()

        self._icon.run(setup)

    def show(
        self,
        health: Health,
        title: str,
        menu: tuple[Entry, ...],
        on_action: Callable[[Action], None],
    ) -> None:
        def apply() -> None:
            self._health = health
            self._icon.icon = load_icon(health)
            self._icon.title = _shorten(title, _TITLE_LIMIT)
            self._icon.menu = self._menu(menu, on_action)

        self._on_main(apply)

    def _menu(self, entries: tuple[Entry, ...], on_action: Callable[[Action], None]) -> Any:
        return self._pystray.Menu(*(self._item(entry, on_action) for entry in entries))

    def _item(self, entry: Entry, on_action: Callable[[Action], None]) -> Any:
        if entry == SEPARATOR:
            return self._pystray.Menu.SEPARATOR
        text = self._label(entry.text)
        if entry.children:
            return self._pystray.MenuItem(text, self._menu(entry.children, on_action))
        action = entry.action
        if action is None:
            return self._pystray.MenuItem(text, None, enabled=False)
        return self._pystray.MenuItem(text, lambda _icon, _item: on_action(action))

    def _label(self, text: str) -> str:
        return text

    def _on_main(self, change: Callable[[], None]) -> None:
        change()

    def notify(self, text: str) -> None:
        self._icon.notify(_shorten(text, _NOTICE_LIMIT), _TITLE)

    def open_url(self, url: str) -> None:
        webbrowser.open(url)

    def stop(self) -> None:
        self._icon.stop()


class LinuxDesktop(_PystrayDesktop):
    def __init__(self, pystray: Any, warn: Callable[[str], None]) -> None:
        _require_menu(pystray)
        super().__init__(pystray)
        repository = importlib.import_module("gi.repository")
        self._glib, self._gtk = repository.GLib, repository.Gtk
        if not self._has_host(repository.Gio):
            warn(NO_HOST)

    def _has_host(self, gio: Any) -> bool:
        """Does any program show the icons of the StatusNotifierItem protocol?"""
        try:
            bus = gio.bus_get_sync(gio.BusType.SESSION, None)
            reply = bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "NameHasOwner",
                self._glib.Variant("(s)", ("org.kde.StatusNotifierWatcher",)),
                None,
                gio.DBusCallFlags.NONE,
                1000,
                None,
            )
        except self._glib.Error:
            return False
        return bool(reply.unpack()[0])

    def confirm(self, question: Confirmation) -> bool:
        answered = threading.Event()
        agreed = False

        def ask() -> bool:
            nonlocal agreed
            try:
                agreed = self._ask(question)
            finally:
                answered.set()
            return False

        self._glib.idle_add(ask)
        answered.wait()
        return agreed

    def _ask(self, question: Confirmation) -> bool:
        gtk = self._gtk
        dialog = gtk.MessageDialog(
            message_type=gtk.MessageType.WARNING,
            buttons=gtk.ButtonsType.NONE,
            text=question.title,
            secondary_text=question.text,
            title=_TITLE,
        )
        try:
            dialog.add_button("Cancel", gtk.ResponseType.CANCEL)
            dialog.add_button(question.button, gtk.ResponseType.OK)
            dialog.set_default_response(gtk.ResponseType.CANCEL)
            dialog.set_keep_above(True)
            return bool(dialog.run() == gtk.ResponseType.OK)
        finally:
            dialog.destroy()


_CONFIRM_SCRIPT = (
    "on run argv",
    "set answer to display dialog (item 2 of argv) with title (item 1 of argv) "
    'buttons {"Cancel", item 3 of argv} default button "Cancel" cancel button "Cancel" '
    "with icon caution",
    "return button returned of answer",
    "end run",
)
_NOTIFY_SCRIPT = (
    "on run argv",
    "display notification (item 1 of argv) with title (item 2 of argv)",
    "end run",
)


def _osascript(script: tuple[str, ...], *arguments: str) -> subprocess.CompletedProcess[str]:
    """The texts are arguments of a fixed script, never a part of it."""
    lines = [part for line in script for part in ("-e", line)]
    return subprocess.run(  # noqa: S603
        ["/usr/bin/osascript", *lines, "--", *arguments],
        capture_output=True,
        text=True,
        check=False,
    )


_ACCESSORY = 1


class MacDesktop(_PystrayDesktop):
    def __init__(self, pystray: Any) -> None:
        super().__init__(pystray)
        application = importlib.import_module("AppKit").NSApplication.sharedApplication()
        application.setActivationPolicy_(_ACCESSORY)
        self._icon._assert_image = self._draw

    def _draw(self) -> None:
        """pystray scales the picture to one pixel per point, which is blurry on a Retina
        display. AppKit gets all of its pixels and scales them for each screen. As a template
        it is black or white, whichever suits the menu bar, like the icons around it."""
        picture = io.BytesIO()
        self._icon.icon.save(picture, "png")
        images = importlib.import_module("AppKit").NSImage
        image = images.alloc().initWithData_(picture.getvalue())
        side = self._icon._status_bar.thickness()
        image.setSize_((side, side))
        image.setTemplate_(self._health is Health.HEALTHY)
        self._icon._status_item.button().setImage_(image)

    def _on_main(self, change: Callable[[], None]) -> None:
        core = importlib.import_module("CoreFoundation")
        loop = core.CFRunLoopGetMain()
        core.CFRunLoopPerformBlock(loop, core.kCFRunLoopDefaultMode, change)
        core.CFRunLoopWakeUp(loop)

    def confirm(self, question: Confirmation) -> bool:
        done = _osascript(_CONFIRM_SCRIPT, question.title, question.text, question.button)
        return done.returncode == 0 and done.stdout.strip() == question.button

    def notify(self, text: str) -> None:
        _osascript(_NOTIFY_SCRIPT, text, _TITLE)


_MB_OKCANCEL = 0x1
_MB_ICONWARNING = 0x30
_MB_DEFBUTTON2 = 0x100
_MB_SETFOREGROUND = 0x10000
_MB_TOPMOST = 0x40000
_IDOK = 1
_WM_CHANGE = 0x8001


class WindowsDesktop(_PystrayDesktop):
    """Changes are made by the thread that owns the menu, once none is open."""

    def __init__(self, pystray: Any) -> None:
        super().__init__(pystray)
        self._win32 = importlib.import_module("pystray._util.win32")
        self._changes: SimpleQueue[Callable[[], None]] = SimpleQueue()
        self._clicks = 0
        handlers = self._icon._message_handlers
        self._on_click = handlers[self._win32.WM_NOTIFY]
        handlers[self._win32.WM_NOTIFY] = self._click
        handlers[_WM_CHANGE] = self._change

    def _click(self, wparam: int, lparam: int) -> None:
        """pystray returns from this only when the menu is closed. Clicks can be nested."""
        self._clicks += 1
        try:
            self._on_click(wparam, lparam)
        finally:
            self._clicks -= 1
            self._change()

    def _change(self, _wparam: int = 0, _lparam: int = 0) -> None:
        while not self._clicks:
            try:
                change = self._changes.get_nowait()
            except Empty:
                return
            change()

    def _on_main(self, change: Callable[[], None]) -> None:
        self._changes.put(change)
        self._win32.PostMessage(self._icon._hwnd, _WM_CHANGE, 0, 0)

    def _label(self, text: str) -> str:
        return text.replace("&", "&&")

    def confirm(self, question: Confirmation) -> bool:
        user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[attr-defined]
        user32.MessageBoxW.argtypes = (
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
        )
        style = _MB_OKCANCEL | _MB_ICONWARNING | _MB_DEFBUTTON2 | _MB_SETFOREGROUND | _MB_TOPMOST
        text = f"{question.title}\n\n{question.text}"
        return bool(user32.MessageBoxW(None, text, _TITLE, style) == _IDOK)


def _require_menu(pystray: Any) -> None:
    """The backend for plain X11, which needs no system package, has no menu."""
    if not pystray.Icon.HAS_MENU:
        raise DesktopUnavailable(_LINUX_HELP)


def require_backend() -> None:
    """:class:`DesktopUnavailable` if a tray cannot start on this Linux system.

    Outside a graphical session, as over SSH, pystray never loads. Then only the system packages
    are looked for, as the entry that is about to be made is for a later session.
    """
    if not hostos.is_linux():
        return
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        _require_menu(_load_pystray())
        return
    try:
        importlib.import_module("gi").require_version("Gtk", "3.0")
    except Exception:  # noqa: BLE001
        raise DesktopUnavailable(_LINUX_HELP) from None


def open_desktop(warn: Callable[[str], None]) -> Desktop:
    """The desktop of this session; :class:`DesktopUnavailable` if it has none to offer."""
    pystray = _load_pystray()
    if hostos.is_windows():
        return WindowsDesktop(pystray)
    if hostos.is_macos():
        return MacDesktop(pystray)
    return LinuxDesktop(pystray, warn)


def _load_pystray() -> Any:
    try:
        importlib.import_module("PIL.Image")
        return importlib.import_module("pystray")
    except ModuleNotFoundError as exc:
        if exc.name in {"PIL", "pystray"}:
            raise DesktopUnavailable(
                "the tray is an optional extra: install `ballastd[tray]`"
            ) from None
        raise DesktopUnavailable(_no_backend(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise DesktopUnavailable(_no_backend(exc)) from None


def _no_backend(exc: Exception) -> str:
    if hostos.is_linux():
        return f"{_LINUX_HELP} (or there is no graphical session: {type(exc).__name__})"
    return f"cannot show a tray icon: {type(exc).__name__}"
