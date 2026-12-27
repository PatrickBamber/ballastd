"""Minimal blocking HTTP client for the ballastd API (TCP or Unix domain socket)."""

from __future__ import annotations

import json
import math
import socket
from contextlib import ExitStack
from copy import copy
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from typing import Any
from urllib.parse import quote, urlsplit

from ballastd.config import DEFAULT_PORT
from ballastd.readiness import is_loopback_host

__all__ = [
    "DEFAULT_URL",
    "ApiError",
    "ApiResponse",
    "BallastClient",
    "DaemonUnreachable",
    "names_no_timer",
    "profile_acquire_timeout",
    "quote_segment",
]

DEFAULT_URL = f"http://127.0.0.1:{DEFAULT_PORT}"
_MAX_TIMEOUT_S = 365 * 86400.0


def _check_timeout(timeout: float) -> float:
    if isinstance(timeout, bool):
        raise ValueError("timeout must be a positive, finite number of seconds")
    try:
        value = float(timeout)
    except OverflowError as exc:
        raise ValueError("timeout must be a positive, finite number of seconds") from exc
    if not math.isfinite(value) or value <= 0 or value > _MAX_TIMEOUT_S:
        raise ValueError("timeout must be a positive, finite number of seconds")
    return value


class DaemonUnreachable(Exception):
    """No daemon answered (connection refused, socket missing, timeout)."""


@dataclass(frozen=True, slots=True)
class ApiResponse:
    status: int
    data: Any


class ApiError(Exception):
    """The daemon answered with an error status."""

    def __init__(self, response: ApiResponse) -> None:
        self.response = response
        error = response.data.get("error") if isinstance(response.data, dict) else None
        if isinstance(error, dict):
            self.code = str(error.get("code", "error"))
            self.message = str(error.get("message", ""))
            self.details = error.get("details", [])
        else:
            self.code = f"http_{response.status}"
            self.message = str(response.data)
            self.details = []
        super().__init__(f"{self.code}: {self.message}")

    @property
    def status(self) -> int:
        return self.response.status


class _UnixConnection(HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self._path)
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def _fits_header(token: str) -> bool:
    """Checked up front: the error of ``http.client`` for such a token quotes it."""
    try:
        token.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return token.isprintable()


def quote_segment(value: str) -> str:
    return quote(value, safe="")


def _decode(raw: bytes) -> Any:
    try:
        return json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        return raw.decode("utf-8", "replace")


class BallastClient:
    def __init__(
        self,
        url: str = DEFAULT_URL,
        *,
        uds: str | None = None,
        token: str | None = None,
        timeout: float = 600.0,
    ) -> None:
        timeout = _check_timeout(timeout)
        if uds is not None and not uds:
            raise ValueError("the Unix socket path must not be empty")
        if uds is not None and not hasattr(socket, "AF_UNIX"):
            raise ValueError("Unix domain sockets are not supported on this platform; use --url")
        if token is not None and not _fits_header(token):
            raise ValueError("the bearer token has characters that an HTTP header cannot carry")
        if uds is None and any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
            raise ValueError("invalid daemon URL: contains whitespace or control chars")
        parts = urlsplit(url)
        if uds is None:
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError("invalid daemon URL: need http(s)://host[:port]")
            _ = parts.port  # raises ValueError for a malformed or out-of-range port
        self._parts = parts
        self._uds = uds
        self._token = token
        self.timeout = timeout

    def open_stdio(self, resources: ExitStack, boot_id: str) -> str:
        """Keep a dedicated authenticated response open for the proxy's lifetime.

        Returns the key of the session; an error status raises :class:`ApiError`."""
        prefix = "" if self._uds is not None else self._parts.path.rstrip("/")
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        payload = json.dumps({"boot_id": boot_id}).encode()
        try:
            conn = self._connection(min(10.0, self.timeout))
            resources.callback(conn.close)
            conn.request("POST", prefix + "/mcp/session", body=payload, headers=headers)
            response = resources.enter_context(conn.getresponse())
            key = response.getheader("Ballast-Session")
            if response.status != 200:
                raise ApiError(ApiResponse(response.status, _decode(response.read())))
            if not key:
                raise DaemonUnreachable("the daemon opened no stdio reservation session")
            return key
        except (OSError, HTTPException) as exc:
            raise DaemonUnreachable("cannot open stdio reservation session") from exc

    def without_token(self) -> BallastClient:
        """The same endpoint for requests that are not to be authenticated."""
        other = copy(self)
        other._token = None
        return other

    @property
    def is_local(self) -> bool:
        """Whether the endpoint is a Unix socket or a loopback address."""
        return self._uds is not None or is_loopback_host(self._parts.hostname or "")

    @property
    def target(self) -> str:
        return f"unix:{self._uds}" if self._uds is not None else self._parts.geturl()

    def _connection(self, timeout: float) -> HTTPConnection:
        if self._uds is not None:
            return _UnixConnection(self._uds, timeout)
        cls = HTTPSConnection if self._parts.scheme == "https" else HTTPConnection
        port = cls.default_port if self._parts.port is None else self._parts.port
        return cls(self._parts.hostname or "127.0.0.1", port, timeout=timeout)

    def request(
        self, method: str, path: str, body: object = None, *, timeout: float | None = None
    ) -> ApiResponse:
        """One request; ``timeout`` overrides :attr:`timeout` for this call only."""
        if timeout is not None:
            timeout = _check_timeout(timeout)
        headers = {"Accept": "application/json"}
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body, allow_nan=False).encode("utf-8")  # NaN is not JSON
            headers["Content-Type"] = "application/json"
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        prefix = "" if self._uds is not None else self._parts.path.rstrip("/")
        conn: HTTPConnection | None = None
        try:
            conn = self._connection(self.timeout if timeout is None else timeout)
            conn.request(method, prefix + path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        except (OSError, HTTPException) as exc:
            raise DaemonUnreachable(f"cannot reach ballastd at {self.target}: {exc}") from exc
        finally:
            if conn is not None:
                conn.close()
        return ApiResponse(status, _decode(raw))

    def call(
        self, method: str, path: str, body: object = None, *, timeout: float | None = None
    ) -> Any:
        """Like :meth:`request` but raise :class:`ApiError` on any non-2xx status."""
        response = self.request(method, path, body, timeout=timeout)
        if not 200 <= response.status < 300:
            raise ApiError(response)
        return response.data


def _profile(client: BallastClient, workload: str) -> dict[str, Any] | None:
    profiles = client.call("GET", "/profiles")
    for profile in profiles if isinstance(profiles, list) else ():
        if isinstance(profile, dict) and profile.get("name") == workload:
            return profile
    return None


def names_no_timer(client: BallastClient, workload: str) -> bool:
    """Whether the profile is known and has neither ``ttl_s`` nor ``idle_ttl_s``.

    Raises what :meth:`BallastClient.call` raises: a guess would end a lease that has to stay."""
    profile = _profile(client, workload)
    return profile is not None and all(
        name in profile and profile[name] is None for name in ("ttl_s", "idle_ttl_s")
    )


def profile_acquire_timeout(client: BallastClient, workload: str) -> float | None:
    """The daemon's bound on ``POST /leases`` for ``workload`` (``GET /profiles``).

    ``acquire_timeout_s`` covers admission, evictions, the startup gate,
    readiness up to ``startup_timeout_s`` and a failed start's stop, so a
    client waiting that long never abandons a request the daemon still serves.
    ``None`` if the daemon is unreachable, older (no such field) or the
    profile is unknown (the acquire itself then reports the error).
    """
    try:
        profile = _profile(client, workload)
    except (ApiError, DaemonUnreachable, ValueError):
        return None
    budget = None if profile is None else profile.get("acquire_timeout_s")
    if isinstance(budget, bool) or not isinstance(budget, int | float):
        return None
    return float(budget) if math.isfinite(budget) and budget > 0 else None
