"""Local administrator state for one-way, pinned links."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import os
import re
import secrets
import ssl
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ballastd import hostos

Fingerprint = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Access = Literal["read", "control"]


_LONGEST_NAME = 64
_PATIENCE_S = 1.0
_BUSY = "another change of the links is under way: try again"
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


class Peer(Listener):
    name: str = Field(min_length=1, max_length=80)
    certificate: str
    access: Access = "read"


class State(Strict):
    listener: Listener | None = None
    invite_hash: str = ""
    expires: float = 0
    grants: dict[Fingerprint, Grant] = Field(default_factory=dict)
    peers: dict[Fingerprint, Peer] = Field(default_factory=dict)

    def inviting(self) -> bool:
        return bool(self.invite_hash) and time.time() < self.expires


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
        try:
            fd = hostos.open_private(self.path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0), "links")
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
            with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as output:
                path = Path(output.name)
                output.write(state.model_dump_json().encode())
                output.flush()
                os.fsync(output.fileno())
            path.replace(self.path)
            hostos.sync_directory(self.directory)

    def key(self, identity: str) -> Path:
        path = self.directory / f"{identity}.pem"
        _check(path.lstat(), path)
        return path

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
            [x509.NameAttribute(x509.NameOID.COMMON_NAME, common.strip() or secrets.token_hex(16))]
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

    def enroll(self, code: str, pem: str) -> str:
        with self.edit() as state:
            if not state.inviting() or not hmac.compare_digest(
                state.invite_hash, digest(code.encode())
            ):
                raise LinkError("invalid or expired invitation")
            der = ssl.PEM_cert_to_DER_cert(pem)
            identity = digest(der)
            if identity in state.grants or ssl.DER_cert_to_PEM_cert(der) != pem:
                raise LinkError("invalid or duplicate identity")
            x509 = _crypto("x509")
            limits = x509.load_pem_x509_certificate(pem.encode()).extensions
            if not any(
                isinstance(found.value, x509.BasicConstraints) and not found.value.ca
                for found in limits
            ):
                raise LinkError("a dashboard's certificate may not issue others")
            probe = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            probe.load_verify_locations(cadata=pem)
            state.grants = {
                key: grant
                for key, grant in state.grants.items()
                if grant.access or time.time() < grant.expires
            }
            state.grants[identity] = Grant(certificate=pem, expires=time.time() + 300)
            state.invite_hash = ""
            state.expires = 0
            return identity
