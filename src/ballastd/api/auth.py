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
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlsplit

from ballastd.errors import ConfigError

__all__ = [
    "MIN_TOKEN_LENGTH",
    "AuthConfig",
    "Origin",
    "Scope",
    "Sessions",
    "bearer_token",
    "browser_refusal",
    "ensure_bind_allowed",
    "ensure_origins_allowed",
    "is_loopback_host",
]

MIN_TOKEN_LENGTH = 16


class Scope(StrEnum):
    READ = "read"
    MUTATE = "mutate"


class Sessions(Protocol):
    """Browsers that a client with a token has signed in."""

    def scopes_for(self, token: str) -> frozenset[Scope] | None: ...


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
    sessions: Sessions | None = field(default=None, compare=False, repr=False)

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
        """Scopes granted to ``token``, a configured one or that of a signed-in browser."""
        scopes = self.configured_scopes(token)
        if scopes is None and token is not None and self.sessions is not None:
            return self.sessions.scopes_for(token)
        return scopes

    def configured_scopes(self, token: str | None) -> frozenset[Scope] | None:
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


def ensure_origins_allowed(origins: Collection[Origin], auth: AuthConfig) -> None:
    """Without tokens, a page of an allowed origin could change anything at once."""
    if origins and not auth.enabled:
        raise ConfigError(
            "[api] allowed_origins needs bearer-token auth; configure a read and/or mutate token "
            "(BALLASTD_READ_TOKEN / BALLASTD_MUTATE_TOKEN) or remove allowed_origins"
        )


_NAME_RE = re.compile(r"[a-z0-9_]([a-z0-9._-]*[a-z0-9_.])?")
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True, slots=True)
class Origin:
    """Where a web page came from, as a browser sends it in ``Origin``."""

    scheme: str
    host: str
    port: int

    @classmethod
    def parse(cls, text: str) -> Origin | None:
        """``None`` for anything but ``http(s)://host[:port]`` (so also for ``null``)."""
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            return None
        default = _DEFAULT_PORTS.get(parts.scheme)
        if default is None or not parts.hostname or "@" in parts.netloc:
            return None
        if not _is_host(parts.hostname) or parts.netloc.endswith(":") or port == 0:
            return None
        if text.lower() != f"{parts.scheme}://{parts.netloc}".lower() or not text.isascii():
            return None
        return cls(parts.scheme, parts.hostname, default if port is None else port)

    def serves(self, host: str | None) -> bool:
        """Is ``host``, a ``Host`` header, the address this origin was loaded from?

        The scheme is not compared: behind a proxy with TLS, the page has ``https`` and the
        daemon sees ``http``.
        """
        return host is not None and Origin.parse(f"{self.scheme}://{host}") == self


def _is_host(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return _NAME_RE.fullmatch(name) is not None
    return True


def _hostname(host: str) -> str | None:
    try:
        return urlsplit(f"//{host}").hostname
    except ValueError:
        return None


_ORIGIN_NEEDS_TOKENS = (
    "origin not allowed: without bearer tokens, only pages opened on the daemon's own machine "
    "(localhost) may change anything. Configure tokens to use the dashboard from elsewhere"
)
_ORIGIN_UNKNOWN = (
    "origin not allowed: this page was not loaded from the daemon's own address. Add its origin "
    "(scheme, host and port) to allowed_origins under [api] in ballastd.toml and restart the daemon"
)
_HOST_NEEDS_TOKENS = (
    "host not allowed: without bearer tokens, the daemon may only be addressed as localhost, "
    "127.0.0.1 or [::1]"
)


def browser_refusal(
    origin: str | None,
    host: str | None,
    *,
    auth_enabled: bool,
    over_tcp: bool,
    allowed_origins: Collection[Origin] = (),
) -> str | None:
    """Why a request that may change state must be refused, or ``None``.

    * **CSRF**: browsers send ``Origin`` with every POST/DELETE, so one that names
      a foreign page is refused. Other clients send none. Pages of loopback hosts are
      not foreign. With tokens, neither is the page that the daemon itself served
      (``Origin`` and ``Host`` name the same address) nor one of ``allowed_origins``.
      The token stays required: this check only runs after authentication.
    * **DNS rebinding**: a page whose own name was re-pointed at 127.0.0.1 is
      same-origin for the browser, but its ``Host`` still carries that name. Without
      tokens the daemon only ever listens on loopback, so any other ``Host`` is
      refused, and equal ``Origin`` and ``Host`` prove nothing. With tokens (which
      such a page does not have) the daemon may be reached under any name. No browser
      can open a Unix socket.
    """
    if origin is not None:
        page = Origin.parse(origin)
        own = page is not None and is_loopback_host(page.host)
        if auth_enabled and page is not None:
            own = own or page.serves(host) or page in allowed_origins
        if not own:
            return _ORIGIN_UNKNOWN if auth_enabled else _ORIGIN_NEEDS_TOKENS
    if host is not None and over_tcp and not auth_enabled:
        name = _hostname(host)
        if name is None or not is_loopback_host(name):
            return _HOST_NEEDS_TOKENS
    return None
