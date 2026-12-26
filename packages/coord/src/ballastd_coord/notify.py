"""Tells somebody that a job has ended: wakes the agent's thread, runs a command, calls a webhook.

It may be told twice if the supervisor ended while it did so, but never without a trace: the
record says for each way whether it worked, how often it was tried, and why not. What a hook
prints is thrown away, and a problem names no address and no argument, as they can hold secrets.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
import shlex
import signal
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from ballastd_coord.config import ConfigError
from ballastd_coord.jobs import Record

__all__ = ["Notifier", "Plan", "check_webhook", "message", "words"]

_LONGEST_URL: Final = 2048


@dataclass(frozen=True, slots=True)
class Plan:
    """Whom to tell. Kept in the memory of the supervisor only."""

    wake: tuple[str, ...] = ()
    """The command that wakes a thread, with ``{thread}``, ``{message}`` and ``{id}`` in it."""
    command: tuple[str, ...] = ()
    webhook: str = ""
    webhook_remote: bool = False
    attempts: int = 3
    timeout_s: float = 20.0
    pause_s: float = 2.0


def words(text: str, what: str) -> tuple[str, ...]:
    """A command line as arguments. No shell ever sees it."""
    try:
        return tuple(shlex.split(text))
    except ValueError as exc:
        raise ConfigError(f"{what} cannot be read as a command: {exc}") from exc


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _connect(host: str, port: int, timeout_s: float) -> socket.socket:
    """``localhost`` counts only if every address of that name is on this computer, and just those
    addresses are used: the name is not looked up a second time."""
    if host != "localhost":
        return socket.create_connection((host, port), timeout_s)
    problem = OSError("localhost has no address")
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not all(_is_loopback(str(each[4][0])) for each in found):
        raise ConfigError("localhost is not this computer here")
    for family, kind, protocol, _, address in found:
        opened = socket.socket(family, kind, protocol)
        opened.settimeout(timeout_s)
        try:
            opened.connect(address)
        except OSError as exc:
            opened.close()
            problem = exc
        else:
            return opened
    raise problem


def check_webhook(url: str, *, remote: bool) -> None:
    """Refuses an address that is not on this computer, unless ``remote`` allows it with TLS."""
    if len(url) > _LONGEST_URL or not url.isascii() or not url.isprintable() or " " in url:
        raise ConfigError("the webhook has to be a plain URL")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        raise ConfigError("the webhook has to be a plain URL") from None
    if parts.scheme not in ("http", "https") or not host or port == 0:
        raise ConfigError("the webhook has to begin with http:// or https:// and name a host")
    if parts.username is not None or parts.password is not None or parts.fragment:
        raise ConfigError("the webhook may not have a user name, a password or a fragment")
    if _is_loopback(host):
        return
    if not remote:
        raise ConfigError(
            "the webhook is not on this computer: run "
            "`bcoord config set jobs.webhook_remote true` to allow that"
        )
    if parts.scheme != "https":
        raise ConfigError("a webhook on another computer has to use https://")


def message(record: Record) -> str:
    """One line for a person or an agent. Never with output of the job in it."""
    code = "" if record.exit_code is None else f", exit code {record.exit_code}"
    took = ""
    if record.finished_at is not None:
        took = f", {record.finished_at - record.submitted_at:.0f} s after it was submitted"
    return (
        f"bcoord job {record.id} ({record.name}) ended: {record.state}{code}{took}. "
        f"Its output: bcoord output {record.id}"
    )


def _run(argv: Sequence[str], record: Record, timeout_s: float) -> str | None:
    """Why it did not work, or ``None``."""
    environment = {
        **os.environ,
        "BCOORD_JOB_ID": record.id,
        "BCOORD_JOB_NAME": record.name,
        "BCOORD_JOB_STATE": record.state,
        "BCOORD_JOB_EXIT_CODE": "" if record.exit_code is None else str(record.exit_code),
        "BCOORD_JOB_THREAD": record.thread,
    }
    try:
        process = subprocess.Popen(
            argv,
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return f"cannot be started: {exc.strerror}"
    try:
        process.communicate(json.dumps(record.shown()).encode(), timeout=timeout_s)
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        return f"took longer than {timeout_s:g} s"
    return None if process.returncode == 0 else f"ended with exit code {process.returncode}"


def _post(url: str, record: Record, timeout_s: float, *, remote: bool) -> str | None:
    """Why it did not work, or ``None``. A redirect is not followed: it could lead elsewhere."""
    check_webhook(url, remote=remote)
    parts = urlsplit(url)
    host = parts.hostname or ""
    secure = parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    headers = {"Content-Type": "application/json", "Host": parts.netloc}
    connection = http.client.HTTPConnection(host, port, timeout=timeout_s)
    connection.auto_open = 0
    turn = threading.Lock()
    late = threading.Event()
    result: list[int | str] = []

    def ask() -> None:
        try:
            opened = _connect(host, port, timeout_s)
            if secure:
                opened = ssl.create_default_context().wrap_socket(opened, server_hostname=host)
            with turn:
                connection.sock = opened
                if late.is_set():
                    return
            connection.request("POST", path, json.dumps(record.shown()).encode(), headers)
            result.append(connection.getresponse().status)
        except ConfigError as exc:
            result.append(str(exc))
        except (OSError, http.client.HTTPException) as exc:
            result.append(f"no answer ({type(exc).__name__})")
        finally:
            connection.close()

    asking = threading.Thread(target=ask, daemon=True)
    asking.start()
    asking.join(timeout_s)
    if not result:
        with turn:
            late.set()
            if connection.sock is not None:
                with suppress(OSError):
                    connection.sock.shutdown(socket.SHUT_RDWR)
        return f"took longer than {timeout_s:g} s"
    status = result[0]
    if isinstance(status, str):
        return status
    if 300 <= status < 400:
        return f"HTTP {status}: a redirect is not followed"
    return None if 200 <= status < 300 else f"HTTP {status}"


class Notifier:
    def __init__(self, plan: Plan, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self._plan = plan
        self._sleep = sleep

    def _ways(self, record: Record) -> Mapping[str, Callable[[], str | None]]:
        plan, found = self._plan, {}
        if plan.wake and record.thread:
            places = {"thread": record.thread, "message": message(record), "id": record.id}
            argv = [places.get(part[1:-1], part) if part[:1] == "{" else part for part in plan.wake]
            found["wake"] = lambda: _run(argv, record, plan.timeout_s)
        if plan.command:
            found["command"] = lambda: _run(plan.command, record, plan.timeout_s)
        if plan.webhook:
            found["webhook"] = lambda: _post(
                plan.webhook, record, plan.timeout_s, remote=plan.webhook_remote
            )
        return found

    def tell(self, record: Record) -> tuple[dict[str, Any], ...]:
        """Tries every way that did not work before. Never raises."""
        done = {each["way"]: each for each in record.notifications if each.get("delivered")}
        for way, deliver in self._ways(record).items():
            if way in done:
                continue
            problem: str | None = None
            tried = 0
            while tried < self._plan.attempts:
                if tried:
                    self._sleep(self._plan.pause_s * 2 ** (tried - 1))
                tried += 1
                try:
                    problem = deliver()
                except Exception as exc:
                    problem = type(exc).__name__
                if problem is None:
                    break
            done[way] = {
                "way": way,
                "delivered": problem is None,
                "attempts": tried,
                "problem": problem or "",
                "at": time.time(),
            }
        return tuple(done.values())
