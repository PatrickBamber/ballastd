"""This machine's own IPv4 addresses, read from the system. Nothing is sent, resolved or connected.

A name lookup of the host name could ask a DNS server on POSIX, so it is used on Windows only,
where the system answers it from its own list of adapters.
"""

from __future__ import annotations

import ctypes
import ipaddress
import re
import socket
import sys
from collections.abc import Iterable, Mapping
from contextlib import suppress
from pathlib import Path

from ballastd.hostos import is_windows

__all__ = ["is_tailscale", "own_addresses", "ranked"]

_ROUTES = Path("/proc/net/route")
_IFF_UP = 0x1
_IFF_LOOPBACK = 0x8
_RTF_UP = 0x1
_SHARED = ipaddress.ip_network((0x64400000, 10))
"""Where Tailscale gives out addresses."""
_SHARED_V6 = ipaddress.ip_network((0xFD7A115CA1E0 << 80, 48))
_LOCAL_ONLY_RE = re.compile(r"(?:docker|br-|veth|virbr|vmnet|vnic|cni|flannel|podman|lxc|bridge)")
"""Networks of containers and virtual machines on this host."""


class _Interface(ctypes.Structure):
    """The start of ``struct ifaddrs``, which Linux and macOS have in common."""


_Interface._fields_ = [
    ("next", ctypes.POINTER(_Interface)),
    ("name", ctypes.c_char_p),
    ("flags", ctypes.c_uint),
    ("address", ctypes.c_void_p),
]


def is_tailscale(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    return ip in _SHARED or ip in _SHARED_V6


def _family(raw: bytes) -> int:
    """``sa_family``: two bytes on Linux, on macOS the one after the length."""
    return raw[1] if sys.platform == "darwin" else int.from_bytes(raw[:2], sys.byteorder)


def _listed() -> list[tuple[str, str]]:
    """``(interface, address)`` of each interface that is up, but loopback (POSIX)."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.freeifaddrs.argtypes = [ctypes.c_void_p]
    libc.freeifaddrs.restype = None
    first = ctypes.POINTER(_Interface)()
    if libc.getifaddrs(ctypes.byref(first)) != 0:
        raise OSError(ctypes.get_errno(), "getifaddrs failed")
    found: list[tuple[str, str]] = []
    try:
        entry = first
        while entry:
            item = entry.contents
            usable = item.flags & _IFF_UP and not item.flags & _IFF_LOOPBACK
            if usable and item.name and item.address:
                family = _family(ctypes.string_at(item.address, 2))
                if family == socket.AF_INET:
                    raw = ctypes.string_at(item.address, 8)
                    found.append((item.name.decode(errors="replace"), socket.inet_ntoa(raw[4:])))
            entry = item.next
    finally:
        libc.freeifaddrs(first)
    return found


def _default_routes(table: str) -> dict[str, int]:
    """The metric of the default route of each interface that has one (``/proc/net/route``)."""
    metrics: dict[str, int] = {}
    for line in table.splitlines()[1:]:
        fields = line.split()
        with suppress(ValueError, IndexError):
            name, target, flags, metric, mask = (fields[i] for i in (0, 1, 3, 6, 7))
            if int(target, 16) == int(mask, 16) == 0 and int(flags, 16) & _RTF_UP:
                metrics[name] = min(int(metric), metrics.get(name, int(metric)))
    return metrics


def ranked(listed: Iterable[tuple[str, str]], routes: Mapping[str, int]) -> list[str]:
    """The likeliest first: towards the internet, then Tailscale's, then any other network."""
    order: list[tuple[int, int, int, str]] = []
    for place, (name, address) in enumerate(listed):
        ip = ipaddress.ip_address(address)
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
            continue
        if name in routes:
            order.append((0, routes[name], place, address))
        elif ip in _SHARED:
            order.append((1, 0, place, address))
        elif not _LOCAL_ONLY_RE.match(name):
            order.append((0 if not routes and name.startswith("en") else 2, 0, place, address))
    return list(dict.fromkeys(address for *_, address in sorted(order)))


def own_addresses() -> list[str]:
    """Addresses at which another machine may reach this one, the likeliest first."""
    if is_windows():
        with suppress(OSError):
            return ranked([("en", a) for a in socket.gethostbyname_ex(socket.gethostname())[2]], {})
        return []
    routes: dict[str, int] = {}
    with suppress(OSError):
        routes = _default_routes(_ROUTES.read_text(encoding="ascii", errors="replace"))
    try:
        return ranked(_listed(), routes)
    except (OSError, AttributeError):
        return []
