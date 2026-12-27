"""Local administrator state for pinned links: keys, grants, peers and proposals."""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import ipaddress
import os
import re
import secrets
import ssl
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from ballastd import hostos

Fingerprint = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Access = Literal["read", "control"]
Preference = Literal["prefer", "normal", "less", "manual"]
Offer = Literal["none", "pending", "needs_update", "done"]
RouteKind = Literal["tailscale", "lan", "direct", "loopback"]


MAX_ROUTES = 8
MAX_PROPOSALS = 16
MAX_PER_INTRODUCER = 8
_LONGEST_NAME = 64
_LONGEST_CERTIFICATE = 4096
_HOST = re.compile(r"[A-Za-z0-9._:%\[\]-]{1,255}")
_TAILSCALE: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.IPv4Network((0x64400000, 10)),
    ipaddress.IPv6Network((0xFD7A115CA1E0 << 80, 48)),
)
_PATIENCE_S = 1.0
_READ_PATIENCE_S = 0.2
_BUSY = "another change of the links is under way: try again"
_IN_USE = (
    "links.json is open in another program or write-protected, so nothing was changed: try again"
)
_T = TypeVar("_T")
_RANDOM_NAME = re.compile("[0-9a-f]{32}")


class LinkError(OSError):
    """A failure that may be reported without exposing the invite or private material."""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Address(Strict):
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(ge=1, le=65535)


class Listener(Address):
    identity: Fingerprint


class Grant(Strict):
    certificate: str
    access: Access | None = None
    expires: float
    machine: Fingerprint | None = None
    """The listener of the machine that holds this key, once it has proven to be that one."""
    introduced_by: str = ""
    expects_offer: bool = False
    """Made by an introduction: the way back that follows needs no second approval."""


class Peer(Listener):
    name: str = Field(min_length=1, max_length=80)
    certificate: str
    access: Access = "read"
    routes: list[Address] = Field(default_factory=list)
    """Further addresses that the machine named for itself."""
    offer: Offer = "none"
    """How far the way back is: that machine seeing this one."""
    offer_access: Access | None = None
    renew: bool = False
    """Ask for a new key with the next offer."""
    asked: bool = False
    """The next offer was asked for by the user, not repeated by itself."""
    introduced_by: str = ""
    named_here: bool = False
    """The user chose the name, so the machine cannot change it."""

    def addresses(self) -> list[Address]:
        return [Address(host=self.host, port=self.port), *self.routes]

    def ways(self) -> list[Address]:
        """The addresses to try. A machine whose listener is on loopback, behind a proxy, may
        name that address. From here it is this computer, unless that machine was paired over
        loopback as well."""
        near = classify(self.host) == "loopback"
        first, *further = self.addresses()
        return [first, *(a for a in further if near or classify(a.host) != "loopback")]


class Proposal(Strict):
    """Something another machine suggests, which nothing trusts before it is approved here."""

    kind: Literal["offer", "introduction"]
    grant: Fingerprint
    """Through which approved dashboard it came."""
    machine: Fingerprint
    certificate: str
    addresses: list[Address]
    name: str
    from_name: str = ""
    access: Access | None = None
    expires: float
    state: Literal["waiting", "approved", "refused"] = "waiting"
    code: str = ""
    """Of an introduction, on the side that redeems it."""
    code_hash: str = ""
    """Of an introduction, on the side where it is redeemed."""

    def open_for(self, code: str) -> bool:
        return (
            self.state == "approved"
            and bool(self.code_hash)
            and time.time() < self.expires
            and hmac.compare_digest(self.code_hash, digest(code.encode()))
        )


class State(Strict):
    listener: Listener | None = None
    invite_hash: str = ""
    expires: float = 0
    grants: dict[Fingerprint, Grant] = Field(default_factory=dict)
    peers: dict[Fingerprint, Peer] = Field(default_factory=dict)
    advertised: list[Address] = Field(default_factory=list)
    """Addresses that the user named as the ones others reach this machine at."""
    proposals: dict[str, Proposal] = Field(default_factory=dict)
    preferences: dict[str, Preference] = Field(default_factory=dict)

    def inviting(self) -> bool:
        return bool(self.invite_hash) and time.time() < self.expires

    def introduced(self) -> bool:
        """May somebody without a known key redeem an approved introduction?"""
        return any(
            p.state == "approved" and p.code_hash and time.time() < p.expires
            for p in self.proposals.values()
        )

    def current(self) -> dict[str, Proposal]:
        now = time.time()
        return {key: found for key, found in self.proposals.items() if now < found.expires}

    def two_way(self, machine: str) -> bool:
        return machine in self.peers and any(
            grant.access and grant.machine == machine for grant in self.grants.values()
        )

    def advertise(self, address: Address) -> None:
        if wildcard(address.host):
            return
        others = [found for found in self.advertised if found != address]
        self.advertised = [address, *others][:MAX_ROUTES]


def wildcard(host: str) -> bool:
    """Is this every address of a machine, and so none that another one can use?"""
    name = host.strip("[]")
    try:
        return ipaddress.ip_address(name).is_unspecified
    except ValueError:
        return not name


def usable(address: Address) -> bool:
    """Is this an address that another machine may name for itself?"""
    return _HOST.fullmatch(address.host) is not None and not wildcard(address.host)


def classify(host: str) -> RouteKind:
    """What kind of way an address is. Says nothing about whether it works."""
    name = host.strip("[]").partition("%")[0].lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        if name == "localhost":
            return "loopback"
        if name.endswith(".ts.net"):
            return "tailscale"
        return "lan" if name.endswith(".local") else "direct"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return "loopback"
    if any(ip in network for network in _TAILSCALE):
        return "tailscale"
    return "lan" if ip.is_private or ip.is_link_local else "direct"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check(info: os.stat_result, place: int | Path, *, directory: bool = False) -> None:
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not expected(info.st_mode)
        or hostos.is_redirect(info)
        or not hostos.owned_by_user(info, "links", writable=0o077)
    ):
        raise LinkError("links require a private directory and files owned by this user")
    problem = hostos.windows_access_problem(place, "links") if hostos.is_windows() else None
    if problem is not None:
        raise LinkError(
            f"the links directory or a file in it {problem}: it holds keys and must be accessible "
            "only to your user, SYSTEM and Administrators"
        )


def _files_block() -> bool:
    """Does an open file stop another program from replacing it, as on Windows?"""
    return hostos.is_windows()


def _once_free(action: Callable[[], _T], patience_s: float) -> _T:
    """Windows neither replaces a file that somebody has open, nor opens one that is just being
    replaced. Both last a moment only, so ``action`` is tried again for that long."""
    deadline = time.monotonic() + patience_s
    while True:
        try:
            return action()
        except PermissionError:
            if not _files_block() or time.monotonic() >= deadline:
                raise
        time.sleep(0.01)


def _ensure_private_place(directory: Path) -> None:
    """On Windows, ``links_dir`` belongs into the user's own profile."""
    if not hostos.is_windows():
        return
    profile = os.environ.get("USERPROFILE")
    if not profile or not directory.resolve().is_relative_to(Path(profile).resolve()):
        raise LinkError("on Windows links_dir has to be inside your user profile")


def _crypto(name: str) -> Any:
    try:
        return importlib.import_module(f"cryptography.{name}")
    except ImportError:
        raise LinkError("linking machines needs the extra ballastd[links]") from None


def owner_of(certificate: str) -> str:
    """The name that the maker of a certificate gave it. Anybody can take any name: it only
    helps to tell requests apart, and the fingerprint decides. Empty if there is none."""
    try:
        x509 = _crypto("x509")
        found = x509.load_pem_x509_certificate(certificate.encode()).subject
        name = str(found.get_attributes_for_oid(x509.NameOID.COMMON_NAME)[0].value)
    except (LinkError, ValueError, LookupError):
        return ""
    return name[:_LONGEST_NAME] if name.isprintable() and not _RANDOM_NAME.fullmatch(name) else ""


def certificate_identity(pem: str) -> str:
    """The fingerprint of a certificate that another machine sent, if it may be trusted as
    the one key that it names: one well-formed certificate, which cannot issue others."""
    if len(pem) > _LONGEST_CERTIFICATE:
        raise LinkError("invalid certificate")
    x509 = _crypto("x509")
    ec = _crypto("hazmat.primitives.asymmetric.ec")
    der = ssl.PEM_cert_to_DER_cert(pem)
    if ssl.DER_cert_to_PEM_cert(der) != pem:
        raise LinkError("invalid certificate")
    found = x509.load_pem_x509_certificate(pem.encode())
    if not isinstance(found.public_key(), ec.EllipticCurvePublicKey):
        raise LinkError("invalid certificate")
    if not any(
        isinstance(limit.value, x509.BasicConstraints) and not limit.value.ca
        for limit in found.extensions
    ):
        raise LinkError("a linked machine's certificate may not issue others")
    probe = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    probe.load_verify_locations(cadata=pem)
    return digest(der)


def _statement(purpose: str, speaker: str, target: str) -> bytes:
    return f"ballast-link\n{purpose}\n{speaker}\n{target}".encode()


def proven(certificate: str, proof: str, purpose: str, speaker: str, target: str) -> bool:
    """Did the holder of ``certificate``'s key say that ``speaker`` speaks for it to ``target``?"""
    x509 = _crypto("x509")
    hashes = _crypto("hazmat.primitives.hashes")
    ec = _crypto("hazmat.primitives.asymmetric.ec")
    invalid = _crypto("exceptions").InvalidSignature
    key = x509.load_pem_x509_certificate(certificate.encode()).public_key()
    try:
        key.verify(
            base64.b64decode(proof, validate=True),
            _statement(purpose, speaker, target),
            ec.ECDSA(hashes.SHA256()),
        )
    except (invalid, ValueError):
        return False
    return True


class Store:
    def __init__(self, directory: Path) -> None:
        _ensure_private_place(directory)
        self.directory = directory
        if directory.exists():
            _check(directory.lstat(), directory, directory=True)
        self.path = directory / "links.json"
        self._editing = threading.Lock()

    def _ensure_directory(self) -> None:
        """Made on the first change, so that who links nothing has no directory for it."""
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check(self.directory.lstat(), self.directory, directory=True)

    def read(self) -> State:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = _once_free(
                lambda: hostos.open_private(self.path, flags, "links"), _READ_PATIENCE_S
            )
        except FileNotFoundError:
            return State()
        with os.fdopen(fd, "rb") as stream:
            _check(os.fstat(fd), fd)
            return State.model_validate_json(stream.read())

    @contextmanager
    def edit(self) -> Iterator[State]:
        """Change the links. Waits a moment for another change, here or of ``ballast link``."""
        self._ensure_directory()
        if not self._editing.acquire(timeout=_PATIENCE_S):
            raise LinkError(_BUSY)
        try:
            with self._edit_alone() as state:
                yield state
        finally:
            self._editing.release()

    @contextmanager
    def _edit_alone(self) -> Iterator[State]:
        fd = hostos.open_private(self.directory / "lock", os.O_RDWR | os.O_CREAT, "links")
        with os.fdopen(fd, "r+b"):
            _check(os.fstat(fd), fd)
            deadline = time.monotonic() + _PATIENCE_S
            while True:
                try:
                    hostos.flock_exclusive(fd, "links")
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LinkError(_BUSY) from None
                time.sleep(0.02)
            state = self.read()
            yield state
            self._write(state)
            hostos.sync_directory(self.directory)

    def _write(self, state: State) -> None:
        """Only while the lock is held. A failure leaves the file as it was, and nothing else."""
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as output:
            path = Path(output.name)
            try:
                output.write(state.model_dump_json(exclude_defaults=True).encode())
                output.flush()
                os.fsync(output.fileno())
                output.close()
                _once_free(lambda: path.replace(self.path), _PATIENCE_S)
            except BaseException as exc:
                with suppress(OSError):
                    output.close()
                with suppress(OSError):
                    _once_free(lambda: path.unlink(missing_ok=True), _READ_PATIENCE_S)
                if isinstance(exc, PermissionError) and _files_block():
                    raise LinkError(_IN_USE) from exc
                raise

    def key(self, identity: str) -> Path:
        path = self.directory / f"{identity}.pem"
        _check(path.lstat(), path)
        return path

    def certificate(self, identity: str) -> str:
        """The certificate that goes with the key of ``identity``."""
        text = self.key(identity).read_text("ascii")
        return text[text.index("-----BEGIN CERTIFICATE-----") :]

    def prove(self, identity: str, purpose: str, speaker: str, target: str) -> str:
        """Say with the key of ``identity`` that ``speaker`` speaks for it to ``target``."""
        hashes = _crypto("hazmat.primitives.hashes")
        serialization = _crypto("hazmat.primitives.serialization")
        ec = _crypto("hazmat.primitives.asymmetric.ec")
        private = serialization.load_pem_private_key(self.key(identity).read_bytes(), None)
        signature = private.sign(_statement(purpose, speaker, target), ec.ECDSA(hashes.SHA256()))
        return base64.b64encode(signature).decode()

    def forget_key(self, identity: str) -> None:
        """Delete a key, also one that is no longer private and so may not be used."""
        (self.directory / f"{identity}.pem").unlink(missing_ok=True)

    def generate(self, owner: str = "") -> tuple[str, str]:
        """A key, and a certificate that carries ``owner``'s name if it has one."""
        self._ensure_directory()
        x509 = _crypto("x509")
        hashes = _crypto("hazmat.primitives.hashes")
        serialization = _crypto("hazmat.primitives.serialization")
        ec = _crypto("hazmat.primitives.asymmetric.ec")

        private = ec.generate_private_key(ec.SECP256R1())
        common = owner[:_LONGEST_NAME] if owner.isprintable() else ""
        name = x509.Name(
            [
                x509.NameAttribute(
                    x509.NameOID.COMMON_NAME, common.strip() or secrets.token_hex(16)
                ),
                x509.NameAttribute(x509.NameOID.SERIAL_NUMBER, secrets.token_hex(16)),
            ]
        )
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(private.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .sign(private, hashes.SHA256())
        )
        identity = cert.fingerprint(hashes.SHA256()).hex()
        pem = cert.public_bytes(serialization.Encoding.PEM)
        path = self.directory / f"{identity}.pem"
        fd = hostos.open_private(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, "links")
        with os.fdopen(fd, "wb") as output:
            output.write(
                private.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
            output.write(pem)
            output.flush()
            os.fsync(fd)
        return identity, pem.decode()

    def invite(self) -> tuple[str, str]:
        code = secrets.token_urlsafe(32)
        with self.edit() as state:
            if not state.listener:
                raise LinkError("configure a link listener first")
            state.invite_hash = digest(code.encode())
            state.expires = time.time() + 300
            return state.listener.identity, code

    def enroll(self, code: str, pem: str, proof: str = "") -> str:
        """Take the key of who knows the invitation, or an approved introduction."""
        with self.edit() as state:
            invited = state.inviting() and hmac.compare_digest(
                state.invite_hash, digest(code.encode())
            )
            introduction = next(
                (key for key, found in state.proposals.items() if found.open_for(code)), None
            )
            if not invited and introduction is None:
                raise LinkError("invalid or expired invitation")
            identity = certificate_identity(pem)
            if identity in state.grants:
                raise LinkError("invalid or duplicate identity")
            state.grants = {
                key: grant
                for key, grant in state.grants.items()
                if grant.access or time.time() < grant.expires
            }
            if introduction is None:
                state.grants[identity] = Grant(certificate=pem, expires=time.time() + 300)
                state.invite_hash = ""
                state.expires = 0
                return identity
            found = state.proposals.pop(introduction)
            here = state.listener.identity if state.listener else ""
            if not proven(found.certificate, proof, "enroll", identity, here):
                raise LinkError("not the machine that was introduced")
            state.grants = {
                key: grant for key, grant in state.grants.items() if grant.machine != found.machine
            }
            state.grants[identity] = Grant(
                certificate=pem,
                access=found.access,
                expires=0,
                machine=found.machine,
                introduced_by=found.from_name,
                expects_offer=True,
            )
            return identity
