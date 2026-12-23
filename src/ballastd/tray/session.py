"""The tray's requests to the daemon, with the endpoint and tokens every client uses."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import ValidationError

from ballastd.client import ApiError, BallastClient, DaemonUnreachable, quote_segment
from ballastd.clientconf import Connection, resolve_connection
from ballastd.tray.model import Offline, Readiness, Snapshot, Status
from ballastd.tray.view import Destructive, Drain, Evict, Stop

__all__ = ["ActionFailed", "Session", "connect", "dashboard_url"]

READ_TIMEOUT_S = 10.0
_DENIED = frozenset({401, 403})


class ActionFailed(Exception):
    """An action did not succeed. The text is shown to the user."""


def dashboard_url(connection: Connection) -> str | None:
    """``/ui`` of the daemon, without credentials; ``None`` for a Unix socket."""
    if connection.uds is not None:
        return None
    parts = urlsplit(connection.url)
    netloc = parts.netloc.rpartition("@")[2]
    return urlunsplit((parts.scheme, netloc, f"{parts.path.rstrip('/')}/ui", "", ""))


@dataclass(frozen=True, slots=True)
class Session:
    """One endpoint and its tokens. An action uses the session whose figures the user saw."""

    reader: BallastClient
    actor: BallastClient
    dashboard: str | None

    def snapshot(self) -> Snapshot:
        try:
            return self._snapshot()
        except DaemonUnreachable:
            return Snapshot.offline(Offline("ballastd is not reachable"))
        except ApiError as exc:
            if exc.status in _DENIED:
                return Snapshot.offline(Offline("ballastd did not accept the token"))
            return Snapshot.offline(Offline(f"ballastd failed to answer (HTTP {exc.status})"))
        except ValidationError:
            return Snapshot.offline(Offline("The answer did not come from a known ballastd"))

    def _snapshot(self) -> Snapshot:
        self.reader.without_token().call("GET", "/health", timeout=READ_TIMEOUT_S)
        status = Status.model_validate(self._read("/status"))
        ready = self.reader.request("GET", "/ready", timeout=READ_TIMEOUT_S)
        if ready.status not in (200, 503):
            raise ApiError(ready)
        return Snapshot.judge(status, Readiness.model_validate(ready.data))

    def _read(self, path: str) -> Any:
        return self.reader.call("GET", path, timeout=READ_TIMEOUT_S)

    def perform(self, action: Destructive) -> str:
        """Do what the user confirmed and say how it ended, or raise :class:`ActionFailed`."""
        try:
            match action:
                case Stop():
                    path = f"/leases/{quote_segment(action.lease_id)}"
                    reply = self.actor.call("DELETE", path, {"owner": action.owner})
                    return _ended(action.workload_id, reply)
                case Evict():
                    path = f"/workloads/{quote_segment(action.workload_id)}/stop"
                    return _ended(action.workload_id, self.actor.call("POST", path, {"wait": True}))
                case Drain():
                    return self._drain(action)
        except DaemonUnreachable:
            raise ActionFailed("ballastd did not answer. Check what is still running.") from None
        except ApiError as exc:
            if exc.status in _DENIED:
                raise ActionFailed("Not allowed: this needs a token that may change") from None
            raise ActionFailed(f"Refused: {exc.message}") from None
        except ValidationError:
            raise ActionFailed("The answer did not come from a known ballastd") from None

    def _drain(self, action: Drain) -> str:
        if Status.model_validate(self._read("/status")).holders != action.holders:
            raise ActionFailed("Nothing was drained: leases or reservations have changed")
        reply = self.actor.call("POST", "/drain", {"close": False})
        errors = reply.get("errors") if isinstance(reply, dict) else None
        if errors is None:
            raise ActionFailed("The answer did not come from a known ballastd")
        if errors:
            raise ActionFailed(f"The drain did not finish: {len(errors)} could not be released")
        return "Drained"


def _ended(workload_id: str, reply: object) -> str:
    state = reply.get("state") if isinstance(reply, dict) else None
    return f"{workload_id} is {state or 'ending'}"


def connect(
    *,
    url: str | None,
    uds: str | None,
    token: str | None,
    timeout: float,
    warn: Callable[[str], None],
) -> Session:
    """Resolve endpoint and tokens as the CLI does; ``ValueError`` if they cannot be used."""
    read = resolve_connection("read", url=url, uds=uds, token=token, warn=warn)
    mutate = resolve_connection("mutate", url=url, uds=uds, token=token, warn=warn)
    if (read.url, read.uds) != (mutate.url, mutate.uds):
        raise ValueError("the configuration changed while it was read")
    return Session(
        reader=BallastClient(read.url, uds=read.uds, token=read.token, timeout=timeout),
        actor=BallastClient(mutate.url, uds=mutate.uds, token=mutate.token, timeout=timeout),
        dashboard=dashboard_url(read),
    )
