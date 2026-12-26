"""How a client asks the daemon for the ownership settings and finds out who it works for."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import ValidationError

from ballastd.client import ApiError, BallastClient
from ballastd.ownership import Detected, OwnershipSettings, detect

__all__ = ["find_identity"]


def find_identity(
    client: BallastClient,
    environ: Mapping[str, str],
    given: Mapping[str, Any],
    *,
    command: Sequence[str] = (),
    pid: int | None = None,
) -> Detected:
    """Who the caller works for. Nothing for a daemon without these settings: it is older, and
    refuses a request with a field that it does not know. Of a newer one, the settings that are
    known here count; if they cannot be read, nothing is looked for."""
    try:
        answer = client.call("GET", "/ownership")
    except ApiError as exc:
        if exc.status not in (404, 405):
            raise
        return Detected(identity=None)
    try:
        known = {k: v for k, v in answer["settings"].items() if k in OwnershipSettings.model_fields}
        settings = OwnershipSettings.model_validate(known)
    except (AttributeError, KeyError, TypeError, ValidationError):
        settings = OwnershipSettings(detect=False, record_command=False)
    return detect(settings, environ, given, command=command, pid=pid)
