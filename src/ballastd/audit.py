"""Structured decision audit log (``ballastd.audit``, INFO).

Every admission, eviction, lease/reservation transition, workload lifecycle
transition and drain emits exactly one line::

    event=workload.ready workload_id=vllm-3f2a spec=vllm pool=unified elapsed_s=174.8

``event`` comes first; the other fields follow in call order as ``key=value``.
A value that is empty or contains whitespace, ``"``, ``=`` or a control
character is JSON-quoted, so a line always parses back unambiguously and never
spans lines (journald). The same fields are attached to the record as
``record.audit`` (a dict) for structured consumers and tests.

Every ``reservation.*`` line also carries its pool's telemetry just after the
decision, as ``pool:bytes`` values: ``observed_available``, ``debt``,
``reserved`` (nominal size of all reservations), ``reservation_debt`` (what they
still owe), ``observed_headroom`` (before reservations), ``headroom`` (what every
gate uses: ``observed_headroom - reservation_debt``) and ``floor``. ``attribution``
is ``cgroup``, ``pid`` or ``unattributed`` (held in full). ``thread_id``, ``run_id`` and
``job_id`` are there if the caller named them: claims, not verified. Observed amounts come
from the last probe sweep, so memory an external job just allocated or freed shows up on a
later line.
A reservation dropped by crash recovery is logged before the first sweep, with
every amount unknown (``pool:-``).

Only identifiers, sizes, states, durations and reasons are logged: callers
never pass tokens, environment values or argv, and :func:`audit` takes no
free-form message.

:func:`listen` hands every decision to a callback as well, also while the logger is off.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from typing import Literal

__all__ = ["AUDIT_LOGGER", "AuditEvent", "AuditValue", "audit", "format_fields", "listen"]

#: Child of the ``ballastd`` logger; ``ballast serve`` always lets its INFO lines through.
AUDIT_LOGGER = "ballastd.audit"

AuditEvent = Literal[
    "link.request",
    "link.pair",
    "link.offer",
    "link.introduce",
    "link.unlink",
    "lease.acquire",
    "lease.renew",
    "lease.release",
    "lease.expire",
    "reservation.create",
    "reservation.attribute",
    "reservation.attribute_refused",
    "reservation.renew",
    "reservation.release",
    "reservation.expire",
    "eviction",
    "workload.reserved",
    "workload.starting",
    "workload.ready",
    "workload.breached",
    "workload.stopping",
    "workload.stopped",
    "workload.failed",
    "workload.start_failed",
    "drain.begin",
    "drain.end",
    "optimise.reclaim",
    "optimise.settings",
    "ownership.settings",
    "settings.advanced",
    "guard.refuse",
    "guard.clear",
]

AuditValue = str | int | float | bool | None

_log = logging.getLogger(AUDIT_LOGGER)
_trouble = logging.getLogger("ballastd")


class _Listener:
    def __init__(self, callback: Callable[[AuditEvent, Mapping[str, AuditValue]], None]) -> None:
        self.callback = callback
        self.complained = False

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: type[BaseException] | None, *_: object) -> bool:
        if kind is None or not issubclass(kind, Exception):
            return False
        if not self.complained:
            self.complained = True
            _trouble.warning("an audit listener failed (%s)", kind.__name__)
        return True


_listeners: dict[_Listener, None] = {}


def listen(
    callback: Callable[[AuditEvent, Mapping[str, AuditValue]], None],
) -> Callable[[], None]:
    """Call ``callback`` with every decision until the returned function is called.

    It runs inside the decision, so it must be quick and must not block."""
    listener = _Listener(callback)
    _listeners[listener] = None

    def stop() -> None:
        _listeners.pop(listener, None)

    return stop


def _tell(event: AuditEvent, fields: dict[str, AuditValue]) -> None:
    for listener in tuple(_listeners):
        with listener:
            listener.callback(event, dict(fields))


def _render(value: AuditValue) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    text = str(value)
    # isprintable() is False for C0/C1 controls (incl. 8-bit CSI), DEL and line separators.
    if not text or any(c.isspace() or c in '"=' or not c.isprintable() for c in text):
        return json.dumps(text)
    return text


def format_fields(event: AuditEvent, fields: dict[str, AuditValue]) -> str:
    """``event=<event> k=v ...`` with unambiguous quoting (see the module docs)."""
    parts = [f"event={event}"]
    parts += [f"{key}={_render(value)}" for key, value in fields.items()]
    return " ".join(parts)


def audit(event: AuditEvent, /, **fields: AuditValue) -> None:
    """Emit one structured INFO audit line on :data:`AUDIT_LOGGER` and tell the listeners."""
    if _log.isEnabledFor(logging.INFO):
        _log.info("%s", format_fields(event, fields), extra={"audit": {"event": event, **fields}})
    _tell(event, fields)
