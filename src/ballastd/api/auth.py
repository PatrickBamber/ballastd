"""Scoped bearer-token auth and the loopback-only bind invariant.

Two scopes exist: ``read`` (status, plans, listings) and ``mutate`` (leases,
stops, profile activation). A ``mutate`` token also grants ``read``. Tokens
are compared with :func:`hmac.compare_digest` against *every* configured token
so timing does not reveal which token (or which prefix) matched.

**Invariant:** the daemon never listens on a non-loopback address unless at
least one bearer token is configured (:func:`ensure_bind_allowed`).

A loopback bind alone does not keep a web page out: the user's browser runs on
this host too. :func:`browser_refusal` rejects requests a foreign page caused.
"""

from __future__ import annotations

import hmac
import ipaddress
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from ballastd.errors import ConfigError

__all__ = [
    "MIN_TOKEN_LENGTH",
    "AuthConfig",
    "Scope",
    "bearer_token",
    "browser_refusal",
    "ensure_bind_allowed",
    "is_loopback_host",
]

MIN_TOKEN_LENGTH = 16


class Scope(StrEnum):
    READ = "read"
    MUTATE = "mutate"


def _check_token(token: str) -> bytes:
    if len(token) < MIN_TOKEN_LENGTH or token != token.strip() or not token.isprintable():
        raise ConfigError(
            f"bearer tokens must be at least {MIN_TOKEN_LENGTH} printable characters "
            "without surrounding whitespace"
        )
    return token.encode("utf-8")


@dataclass(frozen=True, slots=True)
class AuthConfig:
    read_tokens: tuple[bytes, ...] = ()
    mutate_tokens: tuple[bytes, ...] = ()

    @classmethod
    def from_tokens(cls, *, read: Iterable[str] = (), mutate: Iterable[str] = ()) -> AuthConfig:
        return cls(tuple(_check_token(t) for t in read), tuple(_check_token(t) for t in mutate))

    @classmethod
    def from_env(cls, env: Mapping[str, str], *, read_var: str, mutate_var: str) -> AuthConfig:
        """Tokens from environment variables (comma-separated lists allowed).

        A set but malformed variable (e.g. ``","`` or ``"tok,"``) is an error, never
        a silent "no auth".
        """

        def tokens(var: str) -> list[str]:
            raw = env.get(var, "")
            if not raw:
                return []
            values = raw.split(",")
            if any(not t for t in values):
                raise ConfigError(f"{var} contains an empty token (check its commas)")
            return values

        return cls.from_tokens(read=tokens(read_var), mutate=tokens(mutate_var))

    @property
    def enabled(self) -> bool:
        return bool(self.read_tokens or self.mutate_tokens)

    def scopes_for(self, token: str | None) -> frozenset[Scope] | None:
        """Scopes granted to ``token``; ``None`` if it matches no configured token."""
        if token is None:
            return None
        candidate = token.encode("utf-8")
        mutate = False
        read = False
        # Compare against every token (no early exit).
        for known in self.mutate_tokens:
            mutate |= hmac.compare_digest(candidate, known)
        for known in self.read_tokens:
            read |= hmac.compare_digest(candidate, known)
        if mutate:
            return frozenset({Scope.READ, Scope.MUTATE})
        if read:
            return frozenset({Scope.READ})
        return None


def bearer_token(authorization: str | None) -> str | None:
    """Extract the token from an ``Authorization: Bearer <token>`` header value."""
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False  # a hostname could resolve anywhere: fail closed


def ensure_bind_allowed(host: str, auth: AuthConfig) -> None:
    """Refuse to listen on a non-loopback address without bearer-token auth."""
    if not is_loopback_host(host) and not auth.enabled:
        raise ConfigError(
            f"refusing to bind non-loopback address {host!r} without bearer-token auth; "
            "configure a read and/or mutate token (BALLASTD_READ_TOKEN / BALLASTD_MUTATE_TOKEN)"
        )


def _hostname(netloc_url: str) -> str | None:
    try:
        return urlsplit(netloc_url).hostname
    except ValueError:  # e.g. an unterminated IPv6 literal
        return None


def browser_refusal(
    origin: str | None, host: str | None, *, auth_enabled: bool, over_tcp: bool
) -> str | None:
    """Why a request that may change state must be refused, or ``None``.

    * **CSRF**: browsers send ``Origin`` with every cross-origin POST/DELETE, so
      one that names anything but a loopback host is refused. Other clients send none.
    * **DNS rebinding**: a page whose own name was re-pointed at 127.0.0.1 is
      same-origin for the browser, but its ``Host`` still carries that name. Without
      tokens the daemon only ever listens on loopback, so any other ``Host`` is
      refused. With tokens (which such a page does not have) the daemon may be
      reached under any name. No browser can open a Unix socket.
    """
    if origin is not None:
        name = _hostname(origin)
        if name is None or not is_loopback_host(name):
            return "origin not allowed"
    if host is not None and over_tcp and not auth_enabled:
        name = _hostname(f"//{host}")
        if name is None or not is_loopback_host(name):
            return "host not allowed"
    return None
