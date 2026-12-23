"""The complete one-hop link operation allowlist."""

import re

_READ = re.compile(
    r"/(?:status|about|activity|profiles|leases|reservations|ready|workloads(?:/[a-z0-9._:-]+)?)"
)
_WRITE = re.compile(
    r"/(?:leases|leases/[a-z0-9._:-]+/renew|workloads/[a-z0-9._:-]+/stop|optimise/apply|drain"
    r"|reservations|reservations/[a-z0-9._:-]+/renew)"
)
_DELETE = re.compile(r"/(?:reservations|leases)/[a-z0-9._:-]+")


def operation(method: str, path: str) -> str | None:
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
