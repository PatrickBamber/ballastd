"""``ballast-guard watch``: the guard in the foreground, for a host whose daemon has none.

It opens no port. One lock file for each state directory keeps a second one out. However it
ends, the engine is closed, so that all that was paused or lowered is as before.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

import click
from pydantic import ValidationError

from ballastd import hostos
from ballastd.client import BallastClient, DaemonUnreachable
from ballastd.errors import BallastError
from ballastd.guard import platforms, slots, wrapper
from ballastd.guard.engine import GuardEngine
from ballastd.guard.model import ProcessKey
from ballastd.guard.settings import GuardSettings
from ballastd.guard.wire import GuardStatus

__all__ = ["LOCK_NAME", "default_state_dir", "launches", "run"]

LOCK_NAME: Final = "watch.lock"
_DIRECTORY: Final = "guard-watch"
_ASK_S: Final = 5.0
_SLEEP_S: Final = 0.2
_EXIT_INVALID: Final = 2
_EXIT_REFUSED: Final = 4
_SIGNALS: Final = ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK")

_logger = logging.getLogger("ballastd")


def _say(message: str) -> None:
    click.echo(f"ballast-guard: {message}", err=True)


def default_state_dir() -> Path:
    return slots.default_directory().parent / _DIRECTORY


def launches() -> Mapping[ProcessKey, str]:
    """The commands that wrappers without a daemon run, so that they count as guarded."""
    try:
        found = slots.registered()
    except (BallastError, OSError):
        return {}
    return {ProcessKey(each.pid, each.pid_start): each.ticket_id for each in found if each.running}


def _daemon_guards(client: BallastClient) -> str | None:
    """Why a second guard may not start beside the daemon, if so."""
    try:
        response = client.request("GET", "/guard", timeout=_ASK_S)
    except DaemonUnreachable:
        return None
    if response.status in (401, 403):
        return "a daemon is there but refuses this token, so its guard cannot be ruled out"
    data = response.data
    if response.status != 200 or not isinstance(data, dict):
        return None
    if data.get("enabled") is True and data.get("supported") is True:
        return "the daemon guards this computer already"
    return None


def _settings(values: Mapping[str, object]) -> GuardSettings:
    return GuardSettings.model_validate(wrapper.local_settings().model_dump() | dict(values))


def _changed(status: GuardStatus) -> tuple[object, ...]:
    return (
        status.level,
        tuple((each.pid, each.effect) for each in status.held),
        status.problems,
    )


def _loop(
    engine: GuardEngine,
    interval_s: float,
    once: bool,
    show: Callable[[dict[str, Any]], None],
    ended: list[int],
) -> None:
    seen: tuple[object, ...] | None = None
    while not ended:
        try:
            engine.step()
        except Exception as exc:
            _logger.error("guard: a step failed", exc_info=True)
            _say(f"a step failed ({type(exc).__name__}); trying again")
        status = engine.status()
        now = _changed(status)
        if once or now != seen:
            seen = now
            show(status.model_dump(mode="json"))
        if once:
            return
        until = time.monotonic() + interval_s
        while not ended and time.monotonic() < until:
            time.sleep(min(_SLEEP_S, interval_s))


def _guard(
    directory: Path,
    settings: GuardSettings,
    once: bool,
    show: Callable[[dict[str, Any]], None],
) -> int:
    host = platforms.host_for_this_system()
    if host is None:
        _say("the memory guard needs Linux, macOS or Windows")
        return _EXIT_INVALID
    ended: list[int] = []
    previous: dict[int, Any] = {}
    for name in _SIGNALS:
        number = getattr(signal, name, None)
        if number is not None:
            previous[number] = signal.signal(number, lambda signum, _: ended.append(signum))
    try:
        engine = GuardEngine(host, settings, directory, launches=launches)
        try:
            engine.recover()
            _loop(engine, settings.interval_s, once, show, ended)
        finally:
            engine.close()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return 128 + ended[0] if ended else 0


def run(
    client: BallastClient,
    state_dir: Path | None,
    values: Mapping[str, object],
    once: bool,
    show: Callable[[dict[str, Any]], None],
) -> int:
    """Watch until a signal; the exit status."""
    try:
        settings = _settings(values)
    except ValidationError as exc:
        told = exc.errors()[0]["msg"].removeprefix("Value error, ")
        _say(f"the settings cannot be used: {told}")
        return _EXIT_INVALID
    guarded = _daemon_guards(client) if state_dir is None else None
    if guarded is not None:
        _say(f"{guarded}; not starting a second guard")
        return _EXIT_REFUSED
    directory = default_state_dir() if state_dir is None else state_dir
    try:
        slots.prepare(directory)
        fd = hostos.open_private(directory / LOCK_NAME, os.O_RDWR | os.O_CREAT, "the guard")
    except (slots.UnsafeSlotDirectory, OSError) as exc:
        _say(f"the state directory cannot be used ({type(exc).__name__})")
        return _EXIT_REFUSED
    try:
        try:
            hostos.flock_exclusive(fd, "the guard")
        except BlockingIOError:
            _say("another ballast-guard watch already runs with this state directory")
            return _EXIT_REFUSED
        return _guard(directory, settings, once, show)
    finally:
        os.close(fd)
