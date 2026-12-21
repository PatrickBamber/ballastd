"""Declarative workload readiness probes (``[workloads.readiness]``).

A workload with a probe stays ``STARTING`` (holding its full charge and the
pool's startup slot) after its process launched, until the probe passes; only
then is it ``RUNNING`` (formal ``FinishStart``). If the process exits or
``startup_timeout_s`` elapses first, the start fails through the usual
verified-release rollback and the last probe result is the reported reason.

Probes are data, never commands: an HTTP ``GET`` or a TCP connect to a
**loopback** endpoint (a container's published port is on the host's
loopback). There is no shell or exec probe, no redirect following, no proxy
and no credentials in URLs. Everything is validated when the config loads::

    [[workloads]]
    name = "vllm"
    startup_timeout_s = 600

    [workloads.readiness]
    kind = "http"
    url = "http://127.0.0.1:8000/v1/models"
    # status_min = 200, status_max = 299, interval_s = 2.0, timeout_s = 2.0

    # or: kind = "tcp", port = 8000 (host defaults to 127.0.0.1)
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, StrictStr, field_validator, model_validator
from pydantic.types import Strict

from ballastd.strict import StrictModel

__all__ = [
    "MAX_PROBE_SECONDS",
    "HttpReadinessProbe",
    "ProbeOutcome",
    "ReadinessProbe",
    "TcpReadinessProbe",
    "is_loopback_host",
    "run_probe",
]

#: Upper bound for a probe's ``interval_s`` and ``timeout_s``.
MAX_PROBE_SECONDS = 300.0
#: Most response bytes read from a probed endpoint (the body is never used).
_MAX_BODY = 64 * 1024

ProbeSeconds = Annotated[float, Strict(), Field(ge=0.05, le=MAX_PROBE_SECONDS)]
HttpStatus = Annotated[int, Strict(), Field(ge=100, le=599)]
Port = Annotated[int, Strict(), Field(ge=1, le=65535)]


def is_loopback_host(host: str) -> bool:
    """``localhost`` or a literal loopback address (``127.0.0.0/8``, ``::1``)."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_text(value: str, what: str) -> str:
    if not value or any(ord(c) <= 0x20 or c == "\x7f" for c in value):
        raise ValueError(f"{what} must be non-empty without whitespace, NUL or control characters")
    return value


class _ProbeTiming(StrictModel):
    interval_s: ProbeSeconds = 2.0
    """Pause between attempts."""
    timeout_s: ProbeSeconds = 2.0
    """Bound on one attempt (connect + response)."""


class HttpReadinessProbe(_ProbeTiming):
    """Ready once ``GET url`` answers with a status in ``[status_min, status_max]``."""

    kind: Literal["http"]
    url: StrictStr
    """``http://`` URL on a loopback host; no credentials, no fragment."""
    status_min: HttpStatus = 200
    status_max: HttpStatus = 299

    @field_validator("url")
    @classmethod
    def _loopback_url(cls, url: str) -> str:
        _check_text(url, "readiness url")
        parts = urlsplit(url)
        if parts.scheme != "http":
            raise ValueError("readiness url must use http:// (loopback only, no TLS)")
        if parts.username is not None or parts.password is not None:
            raise ValueError("readiness url must not contain credentials")
        if parts.fragment:
            raise ValueError("readiness url must not contain a fragment")
        if not parts.hostname or not is_loopback_host(parts.hostname):
            raise ValueError("readiness url host must be loopback (127.0.0.1, ::1 or localhost)")
        try:
            _ = parts.port
        except ValueError as exc:
            raise ValueError(f"readiness url has an invalid port: {exc}") from None
        return url

    @model_validator(mode="after")
    def _ordered_status(self) -> Self:
        if self.status_min > self.status_max:
            raise ValueError("status_min must not exceed status_max")
        return self

    @property
    def target(self) -> str:
        return self.url


class TcpReadinessProbe(_ProbeTiming):
    """Ready once a TCP connection to ``host:port`` is accepted."""

    kind: Literal["tcp"]
    host: StrictStr = "127.0.0.1"
    """Loopback host (``127.0.0.0/8``, ``::1`` or ``localhost``)."""
    port: Port

    @field_validator("host")
    @classmethod
    def _loopback_host(cls, host: str) -> str:
        _check_text(host, "readiness host")
        if not is_loopback_host(host):
            raise ValueError("readiness host must be loopback (127.0.0.1, ::1 or localhost)")
        return host

    @property
    def target(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"tcp://{host}:{self.port}"


#: One probe per workload, selected by ``kind``.
ReadinessProbe = Annotated[HttpReadinessProbe | TcpReadinessProbe, Field(discriminator="kind")]


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    ready: bool
    detail: str
    """Human-readable result, e.g. ``HTTP 503`` or ``ConnectionRefusedError: ...``."""


def run_probe(probe: HttpReadinessProbe | TcpReadinessProbe, timeout_s: float) -> ProbeOutcome:
    """One blocking attempt, bounded by ``timeout_s``; never raises for I/O failures."""
    try:
        if isinstance(probe, TcpReadinessProbe):
            with socket.create_connection((probe.host, probe.port), timeout=timeout_s):
                return ProbeOutcome(ready=True, detail="tcp connect ok")
        return _http_once(probe, timeout_s)
    except (OSError, HTTPException, ValueError) as exc:
        return ProbeOutcome(ready=False, detail=f"{type(exc).__name__}: {exc}")


def _http_once(probe: HttpReadinessProbe, timeout_s: float) -> ProbeOutcome:
    parts = urlsplit(probe.url)
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    # http.client never follows redirects or consults proxy environment variables.
    conn = HTTPConnection(parts.hostname or "127.0.0.1", parts.port, timeout=timeout_s)
    try:
        conn.request("GET", path, headers={"User-Agent": "ballastd-readiness"})
        response = conn.getresponse()
        response.read(_MAX_BODY)
        status = response.status
    finally:
        conn.close()
    ok = probe.status_min <= status <= probe.status_max
    return ProbeOutcome(ready=ok, detail=f"HTTP {status}")
