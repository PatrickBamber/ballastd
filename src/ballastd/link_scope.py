"""The complete one-hop allowlists of a link: HTTP operations, and messages of the link."""

import re

_READ = re.compile(
    r"/(?:status|about|activity|profiles|leases|reservations|ready|workloads(?:/[a-z0-9._:-]+)?)"
)
_WRITE = re.compile(
    r"/(?:leases|leases/[a-z0-9._:-]+/renew|workloads/[a-z0-9._:-]+/stop|optimise/apply|drain"
    r"|reservations|reservations/[a-z0-9._:-]+/renew)"
)
_DELETE = re.compile(r"/(?:reservations|leases)/[a-z0-9._:-]+")
_MESSAGES = {"/link/offer": "offer", "/link/introduce": "introduce", "/link/unlink": "unlink"}


def operation(method: str, path: str) -> str | None:
    """The scope that an HTTP operation of the daemon needs, if a link carries it."""
    if method == "GET" and _READ.fullmatch(path):
        return "read"
    if method == "POST":
        if path in ("/plan", "/optimise/plan"):
            return "read"
        if _WRITE.fullmatch(path):
            return "control"
    if method == "DELETE" and _DELETE.fullmatch(path):
        return "control"
    return None


def message(method: str, path: str) -> str | None:
    """The kind of a message that the link handles itself and never passes to the HTTP API."""
    return _MESSAGES.get(path) if method == "POST" else None
