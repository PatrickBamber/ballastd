"""``ballast guard -- CMD``: ask until the command may start, run it with fewer workers,
and tell the daemon when it has ended.

Without a daemon it works alone, with the local ``[guard]`` settings and one lock file for
each running command. Its own texts go to stderr and name only the program: stdout belongs to
the command, and its arguments can hold secrets.
"""

from __future__ import annotations

import os
import secrets
import signal
import subprocess
import threading
import time
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

import click
from pydantic import ValidationError

from ballastd import hostos
from ballastd.client import BallastClient, DaemonUnreachable, quote_segment
from ballastd.clientconf import CONFIG_FILENAME, user_config_dir
from ballastd.errors import BallastError
from ballastd.guard import caps, pressure, slots
from ballastd.guard.model import GuardHost
from ballastd.guard.settings import GuardBook, GuardSettings
from ballastd.guard.wire import TicketAnswer, TicketRequest, TicketView
from ballastd.ownership import program_name

__all__ = ["GuardRun", "local_settings", "run"]

EXIT_UNREACHABLE: Final = 3
EXIT_REFUSED: Final = 4
EXIT_AUTH: Final = 5
EXIT_NOT_EXECUTABLE: Final = 127
TICKET_ENV: Final = "BALLAST_GUARD_TICKET"
WORKERS_ENV: Final = "BALLAST_GUARD_WORKERS"
ASK_EVERY_S: Final = 1.0
_CALL_TIMEOUT_S: Final = 5.0


@dataclass(frozen=True, slots=True)
class GuardRun:
    command: tuple[str, ...]
    workers: int | None = None
    """The most it may get, if the caller says so."""
    memory_bytes: int | None = None
    wait_s: float | None = None
    """How long to wait for a start; ``None``: as long as it takes."""
    require_daemon: bool = False


class _NoDaemon(Exception):
    def __init__(self, why: str, code: int) -> None:
        super().__init__(why)
        self.code = code


class _Done(Exception):
    def __init__(self, code: int) -> None:
        super().__init__()
        self.code = code


def _say(message: str) -> None:
    click.echo(f"ballast guard: {message}", err=True)


def local_settings(environ: Mapping[str, str] | None = None) -> GuardSettings:
    """``[guard]`` of this user's configuration and the saved changes, without a daemon."""
    path = user_config_dir(environ=environ) / CONFIG_FILENAME
    if not path.is_file():
        return GuardSettings()
    try:
        with path.open("rb") as file:
            found = tomllib.load(file)
        configured = GuardSettings.model_validate(found.get("guard", {}))
        state = found.get("state_dir")
        if not isinstance(state, str):
            return configured
        return GuardBook(configured, path.parent / state).current
    except (OSError, ValueError) as exc:
        _say(f"the local [guard] settings cannot be used ({type(exc).__name__}); using defaults")
        return GuardSettings()


def _most(*values: int | None) -> int | None:
    return min((each for each in values if each is not None), default=None)


class _Session:
    def __init__(self, client: BallastClient, request: GuardRun) -> None:
        self.client = client
        self.request = request
        self.plan = caps.plan(request.command, os.environ)
        self.name = program_name(request.command) or "the command"
        self.stop = threading.Event()
        self.received: list[int] = []
        self.child: subprocess.Popen[bytes] | None = None
        self.started_at = time.monotonic()
        self.said: str | None = None
        self.host: GuardHost | None = None

    def _forward(self, signum: int, _frame: object) -> None:
        self.received.append(signum)
        self._signal_child(signum)
        self.stop.set()

    def _signal_child(self, signum: int) -> None:
        if self.child is None or self.child.poll() is not None:
            return
        if hostos.is_windows():
            self.child.terminate()
        else:
            self.child.send_signal(signum)

    def run(self) -> int:
        previous = {s: signal.signal(s, self._forward) for s in (signal.SIGINT, signal.SIGTERM)}
        try:
            return self._run()
        except _Done as done:
            return done.code
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def _run(self) -> int:
        if os.environ.get(TICKET_ENV):
            text = os.environ.get(WORKERS_ENV, "")
            granted = int(text) if text.isdigit() and int(text) > 0 else None
            limit = _most(granted, self.request.workers)
            return self.execute(limit or local_settings().max_workers, {})
        try:
            return self._guarded()
        except _NoDaemon as gone:
            if self.request.require_daemon:
                _say(str(gone))
                return gone.code
            _say(f"{gone}; working without it")
            return self._alone()

    def _asked(self) -> int | None:
        if self.request.workers is None:
            return self.plan.workers
        return min(self.plan.workers or self.request.workers, self.request.workers, 4096)

    def _wait(self, reason: str) -> None:
        """Say why once for each reason, and sleep a little; ends the run if time is up."""
        if reason != self.said:
            self.said = reason
            _say(f"waiting: {reason}")
        limit = self.request.wait_s
        if limit is not None and time.monotonic() - self.started_at >= limit:
            _say(f"not started: {reason}")
            raise _Done(EXIT_REFUSED)
        self.stop.wait(ASK_EVERY_S)
        self._interrupted()

    def _interrupted(self) -> None:
        if self.received:
            raise _Done(128 + self.received[0])

    def _call(self, method: str, path: str, body: object = None) -> tuple[int, Any]:
        response = self.client.request(method, path, body, timeout=_CALL_TIMEOUT_S)
        return response.status, response.data

    def _ask(self, body: dict[str, Any]) -> TicketAnswer:
        try:
            status, data = self._call("POST", "/guard/tickets", body)
        except DaemonUnreachable:
            raise _NoDaemon("no daemon answers", EXIT_UNREACHABLE) from None
        if status in (401, 403):
            raise _NoDaemon("the daemon refuses this token", EXIT_AUTH)
        if status in (404, 405):
            raise _NoDaemon("this daemon has no guard", EXIT_UNREACHABLE)
        if status >= 500:
            raise _NoDaemon("the daemon cannot answer now", EXIT_UNREACHABLE)
        if not 200 <= status < 300:
            error = data.get("error", {}) if isinstance(data, dict) else {}
            _say(f"refused: {error.get('message') or status}")
            raise _Done(EXIT_REFUSED)
        try:
            return TicketAnswer.model_validate(data)
        except ValidationError:
            raise _NoDaemon("the daemon's answer makes no sense", EXIT_UNREACHABLE) from None

    def _guarded(self) -> int:
        try:
            body = TicketRequest(
                waiter=secrets.token_hex(16),
                program=self.plan.program,
                kind=self.plan.kind,
                workers=self._asked(),
                memory_bytes=self.request.memory_bytes,
                waiting=self.request.wait_s != 0,
            )
        except ValidationError:
            body = TicketRequest(
                waiter=secrets.token_hex(16),
                kind=self.plan.kind,
                workers=self._asked(),
                memory_bytes=self.request.memory_bytes,
                waiting=self.request.wait_s != 0,
            )
        wire = body.model_dump(mode="json", exclude_none=True)
        while True:
            self._interrupted()
            answer = self._ask(wire)
            if answer.admitted and answer.ticket is not None:
                return self._held(answer.ticket, answer.ttl_s)
            reason = answer.reason or "the daemon does not say why"
            if answer.position is None or not body.waiting:
                _say(f"not started: {reason}")
                return EXIT_REFUSED
            self._wait(reason)

    def _configured_workers(self) -> int:
        try:
            status, data = self._call("GET", "/settings/guard")
            if status == 200:
                for each in data["settings"]:
                    if each["name"] == "max_workers":
                        return int(each["value"])
        except (DaemonUnreachable, KeyError, TypeError, ValueError):
            pass
        return local_settings().max_workers

    def _held(self, ticket: TicketView, ttl_s: float) -> int:
        path = f"/guard/tickets/{quote_segment(ticket.ticket_id)}"
        ended = threading.Event()
        renewer: threading.Thread | None = None

        def started(pid: int) -> None:
            nonlocal renewer
            renewer = threading.Thread(
                target=self._renew,
                args=(path, pid, max(0.1, ttl_s / 3), ended),
                name="ballast-guard-renew",
                daemon=True,
            )
            renewer.start()

        try:
            self._interrupted()
            granted = ticket.workers or _most(self.request.workers, self._configured_workers())
            return self.execute(granted or 1, {TICKET_ENV: ticket.ticket_id}, started)
        finally:
            ended.set()
            if renewer is not None:
                renewer.join(timeout=_CALL_TIMEOUT_S)
            try:
                self._call("DELETE", path)
            except DaemonUnreachable:
                _say("the daemon is gone; it forgets this launch by itself")

    def _renew(self, path: str, pid: int, every_s: float, ended: threading.Event) -> None:
        from ballastd.guard import processes

        try:
            started = processes.started(pid)
        except (BallastError, OSError):
            started = None
        body: dict[str, int] = {} if started is None else {"pid": pid, "pid_start": started}
        lost = False
        while not ended.is_set():
            try:
                status, _ = self._call("POST", f"{path}/renew", body)
            except DaemonUnreachable:
                status = 0
            if 200 <= status < 300:
                body = {}
            elif status in (401, 403, 404):
                if not lost:
                    _say("the daemon no longer holds this launch; the command runs on")
                return
            elif status == 409 and body:
                _say("the daemon cannot follow the processes of this command")
                body = {}
                continue
            elif not lost:
                lost = True
                _say("the daemon does not answer; the command runs on")
            ended.wait(every_s)

    def _alone(self) -> int:
        settings = local_settings()
        workers = _most(self._asked(), settings.max_workers)
        if not settings.enabled or not settings.admission:
            return self.execute(workers or settings.max_workers, {TICKET_ENV: "standalone"})
        while True:
            self._interrupted()
            found = self._admit(settings, workers)
            if isinstance(found, str):
                self._wait(found)
                continue
            slot, granted = found
            try:
                env = {TICKET_ENV: "standalone"}
                return self.execute(granted or settings.max_workers, env)
            finally:
                slot.close()

    def _admit(
        self, settings: GuardSettings, workers: int | None
    ) -> tuple[slots.Slot, int | None] | str:
        """A slot and the workers it gets, or why it has to wait."""
        from ballastd.guard import platforms

        count = settings.max_guarded
        reading = None
        try:
            self.host = self.host or platforms.host_for_this_system()
            if self.host is not None:
                reading = self.host.sampler.read_host()
        except (BallastError, OSError):
            pass
        granted = workers
        if reading is None:
            count = 1
        else:
            budget = reading.total * settings.memory_budget_percent / 100
            needed = self.request.memory_bytes or settings.worker_bytes
            if needed > budget:
                _say("not started: it needs more memory than guarded launches may ever take")
                raise _Done(EXIT_REFUSED)
            if pressure.signals(reading, settings):
                return "memory is short"
            free = reading.available - reading.total * settings.warning_available_percent / 100
            room = min(budget, free)
            if self.request.memory_bytes is None and workers is not None:
                granted = min(workers, int(room // settings.worker_bytes))
                needed = max(1, granted) * settings.worker_bytes
            if needed > room:
                return "not enough memory is free"
        try:
            slot = slots.acquire(count)
        except slots.UnsafeSlotDirectory as exc:
            _say(f"not started: {exc}")
            raise _Done(EXIT_REFUSED) from None
        if slot is None:
            return f"{count} guarded commands run already"
        return slot, granted

    def execute(
        self,
        workers: int,
        extra: Mapping[str, str],
        started: Callable[[int], None] = lambda _: None,
    ) -> int:
        argv, env = self.plan.apply(workers)
        env.update(extra)
        env[WORKERS_ENV] = str(max(1, workers))
        if self.plan.workers is not None and workers < self.plan.workers:
            _say(f"{self.name} gets {workers} workers")
        self._interrupted()
        try:
            self.child = subprocess.Popen(argv, env=env)
        except OSError as exc:
            _say(f"cannot run {self.name}: {exc.strerror or type(exc).__name__}")
            return EXIT_NOT_EXECUTABLE
        if self.received:
            self._signal_child(self.received[0])
        started(self.child.pid)
        code = self.child.wait()
        return 128 - code if code < 0 else code


def run(client: BallastClient, request: GuardRun) -> int:
    """Run the command under the guard and return its exit status."""
    return _Session(client, request).run()
