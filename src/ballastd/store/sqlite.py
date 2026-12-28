"""Atomic, fail-closed SQLite (WAL) state store.

Guarantees:

* **Explicit creation only.** :meth:`StateStore.create` creates a new file
  exclusively (``O_EXCL``) and refuses if the database or any of its
  ``-wal``/``-shm``/``-journal`` siblings already exist. :meth:`StateStore.open`
  never creates anything.
* **Fail closed.** Opening validates, inside one read transaction: the SQLite
  header, ``application_id``, schema version, ``quick_check``, the *exact*
  schema (so weakened constraints are rejected), ``foreign_key_check``, every
  row through the strict models, and the cross-table lifecycle invariants
  (formal ``LeaseRecovery``/``VerifiedTimers``):

  - every workload has at least one charge;
  - a workload holds a lease iff it is charged (RESERVED/STARTING/RUNNING/
    STOPPING); the lease is armed and owned by the workload's owner;
  - RUNNING leases are bound to a process (STARTING may be unbound: the daemon
    may have crashed between launch and bind); a RESERVED lease is never bound
    (nothing was launched yet);
  - an unbound STOPPING lease is never written (:meth:`transition_workload`), but
    versions up to 0.6.4 could leave one after a store error. It opens, with its
    charge, so that recovery can prove its scope empty and only then close it;
  - every memory reservation row is a valid :class:`~ballastd.reservation.Reservation`.

  Any failure raises a :class:`~ballastd.errors.StateStoreError`; state is
  never silently recreated or wiped.
* **Trusted paths.** The database file must be a regular file reached without
  a symlink, and must keep its identity (device + inode) from the header check
  through connecting, for creation, migration and reopening alike.
* **Classified errors.** Lock contention (``StateStoreBusy``), I/O/permission/
  disk-full (``StateStoreUnavailable``), constraint conflicts
  (``StateStoreConflict``) and corruption (``StateStoreCorrupt``) are distinct.
  No raw ``sqlite3``/``OSError`` escapes the public API.
* **Atomicity.** WAL journal mode, ``synchronous=FULL``, foreign keys on.
  Every mutation runs in ``BEGIN IMMEDIATE``; nested :meth:`transaction` blocks
  are SQLite savepoints, so an inner failure caught by the caller rolls back
  only the inner block's writes.
* **Domain operations only.** Leases change through guarded operations
  (create-on-reserve, bind once, owner-checked renew/release) with a revision
  counter that rejects stale writers; lifecycle changes go through
  state-machine-checked operations that keep workloads and leases consistent.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Annotated, Self

from pydantic import BeforeValidator, Field, ValidationError, model_validator

from ballastd import hostos
from ballastd.errors import (
    InvalidTransition,
    LeaseConflict,
    LeaseError,
    ReservationConflict,
    StateStoreBusy,
    StateStoreConflict,
    StateStoreCorrupt,
    StateStoreError,
    StateStoreExists,
    StateStoreMissing,
    StateStoreSchemaMismatch,
    StateStoreUnavailable,
    UnknownLease,
    UnknownReservation,
    UnknownWorkload,
)
from ballastd.launchfingerprint import LaunchFingerprint
from ballastd.lease import (
    BootId,
    CgroupPath,
    Lease,
    ProcessIdentity,
    bind,
    check_release,
    renew,
)
from ballastd.lifecycle import (
    CHARGED_STATES,
    LAUNCHED_STATES,
    TERMINAL_STATES,
    WorkloadState,
    check_transition,
    require_state,
)
from ballastd.reservation import CgroupTarget, PidTarget, Reservation, check_owner
from ballastd.reservation import attribute as attribute_reservation
from ballastd.reservation import renew as renew_reservation
from ballastd.store.lock import check_state_dir
from ballastd.store.schema import (
    APPLICATION_ID,
    SCHEMA_STATEMENTS,
    SCHEMA_VERSION,
    reference_schema,
    schema_rows,
)
from ballastd.strict import (
    ByteCount,
    Identifier,
    NonEmptyFrozenMap,
    StrictModel,
    TimestampNs,
    enum_input,
)

START_TIMES_KEPT = 5
"""How many times of successful starts are kept per profile."""

__all__ = [
    "LAUNCHES_KEPT",
    "START_TIMES_KEPT",
    "CacheUse",
    "ScopeBreach",
    "StateStore",
    "WorkloadRecord",
    "check_db_file",
    "classify_sqlite_error",
    "validate_contents",
]

_FEATURE = "the local state store"
_SQLITE_MAGIC = b"SQLite format 3\x00"
_SIDECARS = ("-wal", "-shm", "-journal")
_S = WorkloadState
_BOUND_REQUIRED = frozenset({_S.RUNNING, _S.STOPPING})

_INSERT_WORKLOAD = (
    "INSERT INTO workloads (workload_id, spec_name, owner, state, created_at_ns, updated_at_ns)"
    " VALUES (?, ?, ?, ?, ?, ?)"
)
_SELECT_WORKLOAD = (
    "SELECT workload_id, spec_name, owner, state, created_at_ns, updated_at_ns"
    " FROM workloads WHERE workload_id = ?"
)
_SELECT_WORKLOADS = (
    "SELECT workload_id, spec_name, owner, state, created_at_ns, updated_at_ns"
    " FROM workloads ORDER BY created_at_ns, workload_id"
)
_INSERT_LEASE = (
    "INSERT INTO leases (lease_id, workload_id, owner, created_at_ns, ttl_s, idle_ttl_s,"
    " boot_id, pid, start_time_ticks, cgroup_path, armed_at_ns, last_renewed_at_ns, revision)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SELECT_LEASE_BY_ID = (
    "SELECT lease_id, workload_id, owner, created_at_ns, ttl_s, idle_ttl_s, boot_id, pid,"
    " start_time_ticks, cgroup_path, armed_at_ns, last_renewed_at_ns, revision"
    " FROM leases WHERE lease_id = ?"
)
_SELECT_LEASE_BY_WORKLOAD = (
    "SELECT lease_id, workload_id, owner, created_at_ns, ttl_s, idle_ttl_s, boot_id, pid,"
    " start_time_ticks, cgroup_path, armed_at_ns, last_renewed_at_ns, revision"
    " FROM leases WHERE workload_id = ?"
)
_SELECT_LEASES = (
    "SELECT lease_id, workload_id, owner, created_at_ns, ttl_s, idle_ttl_s, boot_id, pid,"
    " start_time_ticks, cgroup_path, armed_at_ns, last_renewed_at_ns, revision"
    " FROM leases ORDER BY lease_id"
)
_RESERVATION_FIELDS = (
    "reservation_id",
    "pool_id",
    "bytes",
    "owner",
    "label",
    "boot_id",
    "ttl_s",
    "created_at_ns",
    "renewed_at_ns",
    "expires_at_ns",
    "revision",
)
_INSERT_RESERVATION = (
    "INSERT INTO reservations (reservation_id, pool_id, bytes, owner, label, boot_id, ttl_s,"
    " created_at_ns, renewed_at_ns, expires_at_ns, revision,"
    " target_cgroup, target_inode, target_pid, target_start, identity)"
    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SELECT_RESERVATION = (
    "SELECT reservation_id, pool_id, bytes, owner, label, boot_id, ttl_s, created_at_ns,"
    " renewed_at_ns, expires_at_ns, revision,"
    " target_cgroup, target_inode, target_pid, target_start, identity"
    " FROM reservations WHERE reservation_id = ?"
)
_SELECT_RESERVATIONS = (
    "SELECT reservation_id, pool_id, bytes, owner, label, boot_id, ttl_s, created_at_ns,"
    " renewed_at_ns, expires_at_ns, revision,"
    " target_cgroup, target_inode, target_pid, target_start, identity"
    " FROM reservations ORDER BY created_at_ns, reservation_id"
)


class _StartTime(StrictModel):
    spec_name: Identifier
    seq: Annotated[int, Field(strict=True, ge=0)]
    elapsed_ns: TimestampNs


_Count = Annotated[int, Field(strict=True, ge=0, lt=2**63)]
_Size = Annotated[int, Field(strict=True, gt=0, lt=2**63)]


class CacheUse(StrictModel):
    """What was seen of the KV cache of a profile under one launch configuration."""

    spec_name: Identifier
    launch: LaunchFingerprint
    reserved_bytes: _Size
    conversation_bytes: _Size
    """What one conversation of the greatest length takes."""
    peak_bytes: _Count = 0
    watched_ns: _Count = 0
    busy_readings: _Count = 0


class ScopeBreach(StrictModel):
    """A process escaped the scope of this workload, so an empty or missing scope proves
    nothing until the host boots again or an operator has acknowledged it."""

    workload_id: Identifier
    boot_id: BootId
    scope: CgroupPath


class WorkloadRecord(StrictModel):
    workload_id: Identifier
    spec_name: Identifier
    owner: Identifier
    state: Annotated[WorkloadState, Field(strict=False), BeforeValidator(enum_input)]
    charges: NonEmptyFrozenMap[Identifier, ByteCount]
    created_at_ns: TimestampNs
    updated_at_ns: TimestampNs
    launch: LaunchFingerprint | None = None
    """Of the command it was admitted with, whatever the configuration says later. ``None``:
    not known, as it was admitted before schema v8."""

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.updated_at_ns < self.created_at_ns:
            raise ValueError("updated_at_ns precedes created_at_ns")
        return self


# -- error classification ------------------------------------------------------------

_BUSY = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
_CORRUPT = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})
_UNAVAILABLE = frozenset(
    {
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_PERM,
        sqlite3.SQLITE_AUTH,
        sqlite3.SQLITE_NOLFS,
    }
)


def classify_sqlite_error(exc: sqlite3.Error, context: str) -> StateStoreError:
    """Map a raw :mod:`sqlite3` error onto the :class:`StateStoreError` hierarchy."""
    code = getattr(exc, "sqlite_errorcode", None)
    primary = None if code is None else code & 0xFF
    message = f"{context}: {exc}"
    if isinstance(exc, sqlite3.IntegrityError) or primary == sqlite3.SQLITE_CONSTRAINT:
        return StateStoreConflict(message)
    if primary in _BUSY:
        return StateStoreBusy(message)
    if primary in _UNAVAILABLE:
        return StateStoreUnavailable(message)
    if primary in _CORRUPT:
        return StateStoreCorrupt(message)
    if isinstance(exc, sqlite3.DatabaseError):
        return StateStoreCorrupt(message)
    return StateStoreError(message)


@contextmanager
def _wrapped(context: str) -> Iterator[None]:
    """Translate raw sqlite3/OS errors into the StateStoreError hierarchy."""
    try:
        yield
    except sqlite3.Error as exc:
        raise classify_sqlite_error(exc, context) from exc
    except OverflowError as exc:
        raise StateStoreConflict(f"{context}: value out of SQLite integer range") from exc
    except OSError as exc:
        raise StateStoreUnavailable(f"{context}: {exc}") from exc


def check_db_file(path: Path) -> tuple[int, int]:
    """Validate an existing database file; return its ``(st_dev, st_ino)`` identity.

    Refuses a missing file, a symlink, a non-regular file and anything without
    the SQLite header. The file is opened without following links and inspected via
    the same descriptor, so the identity returned is the file that was checked.
    """
    try:
        check_state_dir(path.parent)
        fd = hostos.open_private(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0), _FEATURE)
    except FileNotFoundError as exc:
        raise StateStoreMissing(f"state store {path} does not exist") from exc
    except OSError as exc:
        if path.is_symlink():
            raise StateStoreCorrupt(f"state store {path} is a symlink; refusing it") from exc
        if path.is_dir():
            raise StateStoreCorrupt(f"state store {path} is not a regular file") from exc
        raise StateStoreUnavailable(f"cannot read state store {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise StateStoreCorrupt(f"state store {path} is not a regular file")
        if not hostos.owned_by_user(st, _FEATURE, writable=0o022) or st.st_nlink != 1:
            raise StateStoreCorrupt(f"unsafe owner, permissions or hard links on {path}")
        header = os.read(fd, len(_SQLITE_MAGIC))
    except OSError as exc:
        raise StateStoreUnavailable(f"cannot read state store {path}: {exc}") from exc
    finally:
        os.close(fd)
    if header != _SQLITE_MAGIC:
        raise StateStoreCorrupt(
            f"state store {path} is not an SQLite database (empty, truncated or overwritten)"
        )
    return st.st_dev, st.st_ino


def require_identity(path: Path, identity: tuple[int, int]) -> None:
    """Fail if ``path`` no longer names the file whose identity was checked."""
    try:
        st = path.lstat()
    except OSError as exc:
        raise StateStoreUnavailable(f"cannot stat state store {path}: {exc}") from exc
    if hostos.is_redirect(st) or (st.st_dev, st.st_ino) != identity:
        raise StateStoreConflict(f"state store {path} was replaced while it was being opened")


def _connect(path: Path, *, read_only: bool) -> sqlite3.Connection:
    mode = "ro" if read_only else "rw"  # never let sqlite create a file implicitly
    conn = sqlite3.connect(
        f"{path.absolute().as_uri()}?mode={mode}",
        uri=True,
        isolation_level=None,
        check_same_thread=True,
    )
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _in_transaction(conn: sqlite3.Connection) -> bool:
    return conn.in_transaction


def _pragma(conn: sqlite3.Connection, name: str) -> object:
    row = conn.execute(f"PRAGMA {name}").fetchone()
    return None if row is None else row[0]


class StateStore:
    """Single-connection store. Not thread-safe; owned by the daemon's state task."""

    def __init__(self, conn: sqlite3.Connection, path: Path, *, read_only: bool) -> None:
        self._conn: sqlite3.Connection | None = conn
        self._path = path
        self._read_only = read_only
        self._savepoints = 0

    # -- lifecycle ------------------------------------------------------------------

    @classmethod
    def create(cls, path: Path) -> Self:
        """Create and initialise a brand-new store. Refuses to touch existing files."""
        check_state_dir(path.parent)
        sidecars = [Path(f"{path}{s}") for s in _SIDECARS]
        for candidate in (path, *sidecars):
            if candidate.exists() or candidate.is_symlink():
                raise StateStoreExists(f"refusing to create state store: {candidate} exists")
        try:
            fd = hostos.open_private(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, _FEATURE)
        except FileExistsError as exc:
            raise StateStoreExists(f"refusing to create state store: {path} exists") from exc
        except OSError as exc:
            raise StateStoreUnavailable(f"cannot create state store {path}: {exc}") from exc
        try:
            st = os.fstat(fd)
        finally:
            os.close(fd)
        identity = (st.st_dev, st.st_ino)

        conn: sqlite3.Connection | None = None
        try:
            with _wrapped(f"initialising {path}"):
                conn = _connect(path, read_only=False)
                cur = path.stat()
                if (cur.st_dev, cur.st_ino) != identity:
                    raise StateStoreConflict(f"{path} was replaced during initialisation")
                conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                mode = _pragma(conn, "journal_mode = WAL")
                if mode != "wal":
                    raise StateStoreUnavailable(f"could not enable WAL mode (got {mode!r})")
                conn.execute("BEGIN IMMEDIATE")
                for stmt in SCHEMA_STATEMENTS:
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                conn.execute("COMMIT")
                store = cls(conn, path, read_only=False)
                store._configure()
        except BaseException:
            if conn is not None:
                conn.close()
            cls._remove_own_files(path, identity, sidecars)
            raise
        return store

    @staticmethod
    def _remove_own_files(path: Path, identity: tuple[int, int], sidecars: list[Path]) -> None:
        """Remove only artifacts of this failed initialisation (verified by inode)."""
        with suppress(OSError):
            st = path.stat()
            if (st.st_dev, st.st_ino) != identity:
                return
            path.unlink()
        for leftover in sidecars:  # none existed before create() started
            with suppress(OSError):
                leftover.unlink()

    @classmethod
    def open(cls, path: Path, *, read_only: bool = False) -> Self:
        """Open and fully validate an existing store, failing closed on anything unexpected.

        ``read_only=True`` opens with ``mode=ro`` and changes nothing on disk (no
        journal-mode switch); use it for inspection such as ``ballast state check``.
        """
        identity = check_db_file(path)
        conn: sqlite3.Connection | None = None
        try:
            with _wrapped(f"opening {path}"):
                conn = _connect(path, read_only=read_only)
                require_identity(path, identity)
                store = cls(conn, path, read_only=read_only)
                store._configure()
                store.validate()
        except BaseException:
            if conn is not None:
                conn.close()
            raise
        return store

    def _configure(self) -> None:
        conn = self._live()
        conn.execute("PRAGMA foreign_keys = ON")
        if _pragma(conn, "foreign_keys") != 1:
            raise StateStoreUnavailable("could not enable foreign key enforcement")
        if self._read_only:
            return
        mode = _pragma(conn, "journal_mode = WAL")
        if mode != "wal":
            raise StateStoreUnavailable(f"could not enable WAL mode (got {mode!r})")
        conn.execute("PRAGMA synchronous = FULL")

    def validate(self) -> None:
        """Run every structural and semantic check in one consistent read transaction."""
        conn = self._live()
        with _wrapped(f"validating {self._path}"):
            app_id = _pragma(conn, "application_id")
            if app_id != APPLICATION_ID:
                raise StateStoreSchemaMismatch(
                    f"{self._path} is not a ballastd state store (application_id={app_id!r})"
                )
            version = _pragma(conn, "user_version")
            if version != SCHEMA_VERSION:
                raise StateStoreSchemaMismatch(
                    f"{self._path} has schema version {version!r}; "
                    f"this build supports {SCHEMA_VERSION}"
                )
            conn.execute("BEGIN")
            try:
                validate_contents(conn, self._path)
            finally:
                conn.execute("ROLLBACK")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _live(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StateStoreUnavailable("state store connection is closed or was retired")
        return self._conn

    @property
    def path(self) -> Path:
        return self._path

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def schema_version(self) -> int:
        with _wrapped("reading schema version"):
            version = _pragma(self._live(), "user_version")
        assert isinstance(version, int)  # noqa: S101 - validated on open
        return version

    @property
    def journal_mode(self) -> str:
        with _wrapped("reading journal mode"):
            return str(_pragma(self._live(), "journal_mode"))

    # -- transactions -------------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Run the block atomically.

        The outermost block is ``BEGIN IMMEDIATE`` ... ``COMMIT``; nested blocks
        are savepoints, so if an inner block raises, only its writes are undone
        even when the caller catches the exception. If a rollback itself fails,
        the connection is retired and every later call raises
        :class:`~ballastd.errors.StateStoreUnavailable`.
        """
        conn = self._live()
        if self._read_only:
            raise StateStoreUnavailable("state store is open read-only")
        if conn.in_transaction:
            self._savepoints += 1
            name = f"sp_{self._savepoints}"
            with _wrapped("savepoint"):
                conn.execute(f"SAVEPOINT {name}")
            try:
                yield
            except BaseException:
                self._undo(f"ROLLBACK TO {name}", also=f"RELEASE {name}")
                raise
            else:
                with _wrapped("releasing savepoint"):
                    conn.execute(f"RELEASE {name}")
            finally:
                self._savepoints -= 1
            return

        with _wrapped("begin"):
            conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            with _wrapped("commit"):
                conn.execute("COMMIT")
        except BaseException:
            if _in_transaction(conn):
                self._undo("ROLLBACK")
            raise

    def _undo(self, statement: str, also: str | None = None) -> None:
        conn = self._live()
        try:
            conn.execute(statement)
            if also is not None:
                conn.execute(also)
        except sqlite3.Error:
            self.close()  # retire: the transaction state is unknown

    # -- workloads ---------------------------------------------------------------------

    def insert_workload(self, record: WorkloadRecord) -> None:
        """Persist a new request. Only PENDING workloads may be inserted."""
        if record.state is not _S.PENDING:
            raise StateStoreConflict("new workloads must be inserted as pending")
        with self.transaction(), _wrapped(f"inserting workload {record.workload_id}"):
            conn = self._live()
            if self._get_workload(conn, record.workload_id) is not None:
                raise StateStoreConflict(f"workload {record.workload_id} already exists")
            conn.execute(
                _INSERT_WORKLOAD,
                (
                    record.workload_id,
                    record.spec_name,
                    record.owner,
                    record.state.value,
                    record.created_at_ns,
                    record.updated_at_ns,
                ),
            )
            conn.executemany(
                "INSERT INTO workload_charges (workload_id, domain_id, charge_bytes)"
                " VALUES (?, ?, ?)",
                [(record.workload_id, d, b) for d, b in sorted(record.charges.items())],
            )
            if record.launch is not None:
                conn.execute(
                    "INSERT INTO workload_launches (workload_id, launch) VALUES (?, ?)",
                    (record.workload_id, record.launch.digest),
                )

    def get_workload(self, workload_id: str) -> WorkloadRecord | None:
        with _wrapped(f"reading workload {workload_id}"):
            return self._get_workload(self._live(), workload_id)

    def list_workloads(self) -> tuple[WorkloadRecord, ...]:
        with _wrapped("listing workloads"):
            return _read_workloads(self._live())

    def transition_workload(
        self, workload_id: str, dst: WorkloadState, *, now_ns: int
    ) -> WorkloadRecord:
        """Persist an ungated lifecycle step (EVICTING, STARTING, RUNNING, STOPPING).

        Reservation and terminal states have dedicated operations because they
        change the lease too. RUNNING and STOPPING require the lease to be bound to a
        process: a start without one ends in FAILED, once its scope is proven empty.
        """
        dst = require_state(dst, "dst")
        if dst is _S.RESERVED or dst in TERMINAL_STATES:
            raise InvalidTransition(f"use the dedicated operation to reach {dst.value}")
        with self.transaction():
            current = self._require_workload(workload_id)
            check_transition(current.state, dst)
            if dst in _BOUND_REQUIRED:
                lease = self._lease_for(workload_id)
                if lease is None or lease.process is None:
                    raise StateStoreConflict(
                        f"{workload_id} cannot be {dst.value} without a bound lease"
                    )
            return self._set_state(current, dst, now_ns)

    def reserve_workload(self, workload_id: str, lease: Lease, *, now_ns: int) -> WorkloadRecord:
        """Formal ``Admit``: PENDING/EVICTING -> RESERVED and create its armed lease, atomically."""
        if lease.workload_id != workload_id:
            raise StateStoreConflict("lease is for a different workload")
        if lease.armed_at_ns is None or lease.process is not None or lease.revision != 0:
            raise StateStoreConflict("a new lease must be armed, unbound and at revision 0")
        with self.transaction():
            current = self._require_workload(workload_id)
            check_transition(current.state, _S.RESERVED)
            if lease.owner != current.owner:
                raise StateStoreConflict("lease owner differs from the workload owner")
            if self._lease_for(workload_id) is not None:
                raise StateStoreConflict(f"{workload_id} already holds a lease")
            with _wrapped(f"creating lease {lease.lease_id}"):
                self._live().execute(
                    _INSERT_LEASE,
                    self._lease_params(lease),
                )
            return self._set_state(current, _S.RESERVED, now_ns)

    def finish_workload(
        self, workload_id: str, final_state: WorkloadState, *, now_ns: int
    ) -> WorkloadRecord:
        """Daemon-privileged: move to STOPPED/FAILED and drop the lease, atomically.

        For a launched workload the caller must already have verified its
        release with the ledger (``ChargeLedger.verify_release``).
        """
        final_state = require_state(final_state, "final_state")
        if final_state not in TERMINAL_STATES:
            raise InvalidTransition(f"{final_state.value} is not terminal")
        with self.transaction():
            current = self._require_workload(workload_id)
            check_transition(current.state, final_state)
            with _wrapped(f"dropping lease of {workload_id}"):
                self._live().execute("DELETE FROM leases WHERE workload_id = ?", (workload_id,))
                self._live().execute(
                    "DELETE FROM scope_breaches WHERE workload_id = ?", (workload_id,)
                )
            return self._set_state(current, final_state, now_ns)

    def record_breach(self, breach: ScopeBreach) -> None:
        """Remember a breach until the workload is finished or an operator acknowledges it."""
        with self.transaction(), _wrapped(f"recording a breach of {breach.workload_id}"):
            current = self._require_workload(breach.workload_id)
            if current.state not in LAUNCHED_STATES:
                raise StateStoreConflict(
                    f"{breach.workload_id} is {current.state.value}; it has no scope"
                )
            self._live().execute(
                "INSERT OR IGNORE INTO scope_breaches (workload_id, boot_id, scope)"
                " VALUES (?, ?, ?)",
                (breach.workload_id, breach.boot_id, breach.scope),
            )

    def get_breach(self, workload_id: str) -> ScopeBreach | None:
        return next((b for b in self.list_breaches() if b.workload_id == workload_id), None)

    def list_breaches(self) -> tuple[ScopeBreach, ...]:
        with _wrapped("listing breaches"):
            return _read_breaches(self._live())

    def acknowledge_breach(self, workload_id: str) -> ScopeBreach:
        """Operator only: whoever calls this has made sure that nothing of the workload runs."""
        with self.transaction(), _wrapped(f"acknowledging the breach of {workload_id}"):
            found = self.get_breach(workload_id)
            if found is None:
                raise StateStoreConflict(f"no breach of {workload_id} is recorded")
            self._live().execute("DELETE FROM scope_breaches WHERE workload_id = ?", (workload_id,))
            return found

    def add_start_time(self, spec_name: str, elapsed_ns: int) -> None:
        """Keep how long a successful start of a profile took, and only the last few."""
        with self.transaction(), _wrapped(f"keeping a start time of {spec_name}"):
            conn = self._live()
            row = conn.execute(
                "SELECT MAX(seq) FROM start_times WHERE spec_name = ?", (spec_name,)
            ).fetchone()
            seq = 0 if row[0] is None else row[0] + 1
            start = _StartTime(spec_name=spec_name, seq=seq, elapsed_ns=elapsed_ns)
            conn.execute(
                "INSERT INTO start_times (spec_name, seq, elapsed_ns) VALUES (?, ?, ?)",
                (start.spec_name, start.seq, start.elapsed_ns),
            )
            conn.execute(
                "DELETE FROM start_times WHERE spec_name = ? AND seq <= ?",
                (spec_name, seq - START_TIMES_KEPT),
            )

    def start_times(self, spec_name: str) -> tuple[int, ...]:
        """Nanoseconds of the last successful starts of a profile, oldest first."""
        with _wrapped(f"reading start times of {spec_name}"):
            rows = self._live().execute(
                "SELECT elapsed_ns FROM start_times WHERE spec_name = ? ORDER BY seq",
                (spec_name,),
            )
            return tuple(row[0] for row in rows.fetchall())

    def keep_cache_use(self, use: CacheUse) -> None:
        """Replace what is known of the KV cache of a profile under one launch configuration.
        Only the :data:`LAUNCHES_KEPT` configurations that were kept last stay."""
        with self.transaction(), _wrapped(f"keeping the cache use of {use.spec_name}"):
            conn = self._live()
            conn.execute(
                "INSERT OR REPLACE INTO cache_use (spec_name, launch, reserved_bytes,"
                " conversation_bytes, peak_bytes, watched_ns, busy_readings)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    use.spec_name,
                    use.launch.digest,
                    use.reserved_bytes,
                    use.conversation_bytes,
                    use.peak_bytes,
                    use.watched_ns,
                    use.busy_readings,
                ),
            )
            conn.execute(
                "DELETE FROM cache_use WHERE spec_name = ? AND rowid NOT IN ("
                "SELECT rowid FROM cache_use WHERE spec_name = ? ORDER BY rowid DESC LIMIT ?)",
                (use.spec_name, use.spec_name, LAUNCHES_KEPT),
            )

    def cache_use(self, spec_name: str, launch: LaunchFingerprint) -> CacheUse | None:
        """What was seen under exactly this launch configuration."""
        with _wrapped(f"reading the cache use of {spec_name}"):
            found = _read_cache_use(self._live(), spec_name)
        return next((use for use in found if use.launch == launch), None)

    # -- leases --------------------------------------------------------------------------

    def get_lease(self, lease_id: str) -> Lease | None:
        with _wrapped(f"reading lease {lease_id}"):
            row = self._live().execute(_SELECT_LEASE_BY_ID, (lease_id,)).fetchone()
        return None if row is None else _lease_from_row(row)

    def get_lease_by_workload(self, workload_id: str) -> Lease | None:
        with _wrapped(f"reading lease of {workload_id}"):
            return self._lease_for(workload_id)

    def list_leases(self) -> tuple[Lease, ...]:
        with _wrapped("listing leases"):
            return _read_leases(self._live())

    def bind_lease(self, lease_id: str, *, owner: str, process: ProcessIdentity) -> Lease:
        """Bind the launched process to the lease, exactly once, while STARTING."""
        with self.transaction():
            current = self._require_lease(lease_id)
            check_release(current, owner=owner)
            bound = bind(current, process)
            workload = self._require_workload(current.workload_id)
            if workload.state is not _S.STARTING:
                raise InvalidTransition(
                    f"{workload.workload_id} is {workload.state.value}; "
                    "a process is bound only while starting"
                )
            return self._write_lease(current, bound)

    def renew_lease(self, lease_id: str, *, owner: str, now_ns: int, boot_id: str) -> Lease:
        """Owner-checked renewal against the persisted lease (no resurrection)."""
        with self.transaction():
            current = self._require_lease(lease_id)
            return self._write_lease(
                current, renew(current, owner=owner, now_ns=now_ns, boot_id=boot_id)
            )

    def request_release(
        self, lease_id: str, *, owner: str, workload_id: str, now_ns: int
    ) -> WorkloadRecord:
        """Owner releases a lease: cancel a reservation, or ask a launched workload to stop.

        A RESERVED workload has no process, so it is closed immediately (lease
        dropped). A STARTING/RUNNING workload with a process moves to STOPPING and
        keeps its lease until the daemon verifies the release and calls
        :meth:`finish_workload`.
        """
        with self.transaction():
            lease = self._require_lease(lease_id)
            check_release(lease, owner=owner)
            if lease.workload_id != workload_id:
                raise LeaseConflict(f"lease {lease_id} is not for workload {workload_id}")
            current = self._require_workload(workload_id)
            if current.state is _S.RESERVED:
                return self.finish_workload(workload_id, _S.STOPPED, now_ns=now_ns)
            if current.state is _S.STOPPING:
                return current
            return self.transition_workload(workload_id, _S.STOPPING, now_ns=now_ns)

    # -- memory reservations ---------------------------------------------------------------

    def insert_reservation(self, reservation: Reservation) -> Reservation:
        """Persist a newly admitted reservation (revision 0, unique id)."""
        if reservation.revision != 0:
            raise StateStoreConflict("a new reservation must be at revision 0")
        with self.transaction(), _wrapped(f"inserting reservation {reservation.reservation_id}"):
            conn = self._live()
            if conn.execute(_SELECT_RESERVATION, (reservation.reservation_id,)).fetchone():
                raise StateStoreConflict(f"reservation {reservation.reservation_id} already exists")
            conn.execute(
                _INSERT_RESERVATION,
                (
                    *(getattr(reservation, f) for f in _RESERVATION_FIELDS),
                    *_target_columns(reservation),
                    None
                    if reservation.identity is None
                    else reservation.identity.model_dump_json(exclude_none=True),
                ),
            )
        return reservation

    def get_reservation(self, reservation_id: str) -> Reservation | None:
        with _wrapped(f"reading reservation {reservation_id}"):
            row = self._live().execute(_SELECT_RESERVATION, (reservation_id,)).fetchone()
        return None if row is None else _reservation_from_row(row)

    def list_reservations(self) -> tuple[Reservation, ...]:
        with _wrapped("listing reservations"):
            return _read_reservations(self._live())

    def renew_reservation(
        self,
        reservation_id: str,
        *,
        owner: str,
        now_ns: int,
        boot_id: str,
        ttl_s: float | None = None,
    ) -> Reservation:
        """Owner-checked renewal against the persisted row (no resurrection, CAS on revision)."""
        with self.transaction():
            current = self._require_reservation(reservation_id)
            updated = renew_reservation(
                current, owner=owner, now_ns=now_ns, boot_id=boot_id, ttl_s=ttl_s
            )
            with _wrapped(f"updating reservation {reservation_id}"):
                cur = self._live().execute(
                    "UPDATE reservations SET ttl_s = ?, renewed_at_ns = ?, expires_at_ns = ?,"
                    " revision = ? WHERE reservation_id = ? AND revision = ?",
                    (
                        updated.ttl_s,
                        updated.renewed_at_ns,
                        updated.expires_at_ns,
                        updated.revision,
                        reservation_id,
                        current.revision,
                    ),
                )
            if cur.rowcount != 1:
                raise ReservationConflict(f"reservation {reservation_id} changed concurrently")
            return updated

    def attribute_reservation(
        self,
        reservation_id: str,
        target: CgroupTarget | PidTarget,
        *,
        owner: str,
        now_ns: int,
        boot_id: str,
    ) -> Reservation:
        """Owner-checked, once-only: record what uses the reservation (CAS on revision)."""
        with self.transaction():
            current = self._require_reservation(reservation_id)
            updated = attribute_reservation(
                current, target, owner=owner, now_ns=now_ns, boot_id=boot_id
            )
            if updated is current:
                return current
            with _wrapped(f"updating reservation {reservation_id}"):
                cur = self._live().execute(
                    "UPDATE reservations SET target_cgroup = ?, target_inode = ?, target_pid = ?,"
                    " target_start = ?, revision = ? WHERE reservation_id = ? AND revision = ?",
                    (
                        *_target_columns(updated),
                        updated.revision,
                        reservation_id,
                        current.revision,
                    ),
                )
            if cur.rowcount != 1:
                raise ReservationConflict(f"reservation {reservation_id} changed concurrently")
            return updated

    def delete_reservation(self, reservation_id: str, *, owner: str | None) -> Reservation:
        """Remove a reservation. ``owner=None`` is daemon-privileged (expiry, drain)."""
        with self.transaction():
            current = self._require_reservation(reservation_id)
            if owner is not None:
                check_owner(current, owner)
            with _wrapped(f"deleting reservation {reservation_id}"):
                self._live().execute(
                    "DELETE FROM reservations WHERE reservation_id = ?", (reservation_id,)
                )
            return current

    # -- internals -------------------------------------------------------------------------

    def _require_reservation(self, reservation_id: str) -> Reservation:
        reservation = self.get_reservation(reservation_id)
        if reservation is None:
            raise UnknownReservation(reservation_id)
        return reservation

    def _require_workload(self, workload_id: str) -> WorkloadRecord:
        with _wrapped(f"reading workload {workload_id}"):
            record = self._get_workload(self._live(), workload_id)
        if record is None:
            raise UnknownWorkload(workload_id)
        return record

    def _require_lease(self, lease_id: str) -> Lease:
        lease = self.get_lease(lease_id)
        if lease is None:
            raise UnknownLease(lease_id)
        return lease

    def _lease_for(self, workload_id: str) -> Lease | None:
        row = self._live().execute(_SELECT_LEASE_BY_WORKLOAD, (workload_id,)).fetchone()
        return None if row is None else _lease_from_row(row)

    def _set_state(
        self, current: WorkloadRecord, dst: WorkloadState, now_ns: int
    ) -> WorkloadRecord:
        with _wrapped(f"updating workload {current.workload_id}"):
            self._live().execute(
                "UPDATE workloads SET state = ?, updated_at_ns = ? WHERE workload_id = ?",
                (dst.value, max(now_ns, current.updated_at_ns), current.workload_id),
            )
        return self._require_workload(current.workload_id)

    def _write_lease(self, current: Lease, updated: Lease) -> Lease:
        """Compare-and-swap on ``revision``: a stale writer changes nothing."""
        if (
            updated.lease_id != current.lease_id
            or updated.workload_id != current.workload_id
            or updated.owner != current.owner
            or updated.created_at_ns != current.created_at_ns
            or updated.revision != current.revision + 1
        ):
            raise LeaseError("lease identity fields are immutable")
        with _wrapped(f"updating lease {current.lease_id}"):
            cur = self._live().execute(
                "UPDATE leases SET boot_id = ?, pid = ?, start_time_ticks = ?, cgroup_path = ?,"
                " last_renewed_at_ns = ?, revision = ? WHERE lease_id = ? AND revision = ?",
                (
                    *self._process_params(updated.process),
                    updated.last_renewed_at_ns,
                    updated.revision,
                    current.lease_id,
                    current.revision,
                ),
            )
        if cur.rowcount != 1:
            raise LeaseConflict(f"lease {current.lease_id} changed concurrently")
        return self._require_lease(current.lease_id)

    @staticmethod
    def _process_params(
        process: ProcessIdentity | None,
    ) -> tuple[str | None, int | None, int | None, str | None]:
        if process is None:
            return (None, None, None, None)
        return (process.boot_id, process.pid, process.start_time_ticks, process.cgroup_path)

    @classmethod
    def _lease_params(cls, lease: Lease) -> tuple[object, ...]:
        return (
            lease.lease_id,
            lease.workload_id,
            lease.owner,
            lease.created_at_ns,
            lease.ttl_s,
            lease.idle_ttl_s,
            *cls._process_params(lease.process),
            lease.armed_at_ns,
            lease.last_renewed_at_ns,
            lease.revision,
        )

    def _get_workload(self, conn: sqlite3.Connection, workload_id: str) -> WorkloadRecord | None:
        row = conn.execute(_SELECT_WORKLOAD, (workload_id,)).fetchone()
        return None if row is None else _workload_from_row(conn, row)


def validate_contents(conn: sqlite3.Connection, path: Path) -> None:
    """Full integrity, exact-schema, row and lifecycle validation of a v-current store.

    Must run inside a transaction the caller owns on ``conn`` (a read
    transaction for inspection, or a migration's write transaction before its
    ``COMMIT``), so every check sees one consistent snapshot. Raises
    :class:`~ballastd.errors.StateStoreCorrupt` (or a classified ``sqlite3``
    error) and never writes.
    """
    check = [row[0] for row in conn.execute("PRAGMA quick_check").fetchall()]
    if check != ["ok"]:
        raise StateStoreCorrupt(f"{path} failed integrity check: {check[:5]}")
    if schema_rows(conn) != reference_schema():
        raise StateStoreCorrupt(f"{path} schema differs from schema v{SCHEMA_VERSION}")
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk:
        raise StateStoreCorrupt(f"{path} has foreign key violations: {fk[:5]}")

    workloads = {w.workload_id: w for w in _read_workloads(conn)}
    leases = {lease.workload_id: lease for lease in _read_leases(conn)}
    for wid, record in workloads.items():
        lease = leases.get(wid)
        if record.state in CHARGED_STATES:
            if lease is None:
                raise StateStoreCorrupt(f"{record.state.value} workload {wid} has no lease")
            if lease.owner != record.owner:
                raise StateStoreCorrupt(f"lease of {wid} is not owned by its owner")
            if record.state is _S.RUNNING and lease.process is None:
                raise StateStoreCorrupt(f"{record.state.value} workload {wid} has no process")
            if record.state is _S.RESERVED and lease.process is not None:
                raise StateStoreCorrupt(f"reserved workload {wid} is bound to a process")
        elif lease is not None:
            raise StateStoreCorrupt(f"{record.state.value} workload {wid} still holds a lease")
    _read_reservations(conn)  # every row must be a valid reservation
    _read_start_times(conn)
    _read_cache_use(conn)
    _check_breaches(conn, workloads, leases)


def _check_breaches(
    conn: sqlite3.Connection,
    workloads: Mapping[str, WorkloadRecord],
    leases: Mapping[str, Lease],
) -> None:
    for breach in _read_breaches(conn):
        wid = breach.workload_id
        if wid not in workloads or workloads[wid].state not in LAUNCHED_STATES:
            raise StateStoreCorrupt(f"a breach is recorded of {wid}, which has no scope")
        process = leases[wid].process
        if process is not None and (process.boot_id, process.cgroup_path) != (
            breach.boot_id,
            breach.scope,
        ):
            raise StateStoreCorrupt(f"the breach recorded of {wid} is about another scope")


def _read_breaches(conn: sqlite3.Connection) -> tuple[ScopeBreach, ...]:
    """Every row must be valid."""
    rows = conn.execute(
        "SELECT workload_id, boot_id, scope FROM scope_breaches ORDER BY workload_id"
    ).fetchall()
    try:
        return tuple(ScopeBreach(workload_id=w, boot_id=b, scope=s) for w, b, s in rows)
    except ValidationError as exc:
        raise StateStoreCorrupt(f"invalid breach: {exc}") from exc


def _read_cache_use(conn: sqlite3.Connection, spec_name: str | None = None) -> list[CacheUse]:
    """Every row must be valid."""
    fields = tuple(CacheUse.model_fields)[2:]
    rows = conn.execute(
        "SELECT spec_name, launch, reserved_bytes, conversation_bytes, peak_bytes, watched_ns,"
        " busy_readings FROM cache_use WHERE ? IS NULL OR spec_name = ?",
        (spec_name, spec_name),
    ).fetchall()
    try:
        return [
            CacheUse(
                spec_name=name,
                launch=LaunchFingerprint(digest=launch),
                **dict(zip(fields, figures, strict=True)),
            )
            for name, launch, *figures in rows
        ]
    except ValidationError as exc:
        raise StateStoreCorrupt(f"invalid cache use: {exc}") from exc


def _read_start_times(conn: sqlite3.Connection) -> None:
    """Every row must be a valid start time."""
    for spec_name, seq, elapsed_ns in conn.execute(
        "SELECT spec_name, seq, elapsed_ns FROM start_times"
    ).fetchall():
        try:
            _StartTime(spec_name=spec_name, seq=seq, elapsed_ns=elapsed_ns)
        except ValidationError as exc:
            raise StateStoreCorrupt(f"invalid start time of {spec_name!r}: {exc}") from exc


def _read_reservations(conn: sqlite3.Connection) -> tuple[Reservation, ...]:
    rows = conn.execute(_SELECT_RESERVATIONS).fetchall()
    return tuple(_reservation_from_row(r) for r in rows)


def _target_columns(
    reservation: Reservation,
) -> tuple[str | None, int | None, int | None, int | None]:
    target = reservation.target
    if isinstance(target, PidTarget):
        return None, None, target.pid, target.start_time_ticks
    if target is None:
        return None, None, None, None
    return target.cgroup_path, target.cgroup_inode, None, None


def _reservation_from_row(row: tuple[object, ...]) -> Reservation:
    *fields, cgroup, inode, pid, start, identity = row
    target: dict[str, object] | None = None
    if cgroup is not None:
        target = {"kind": "cgroup", "cgroup_path": cgroup, "cgroup_inode": inode}
    elif pid is not None:
        target = {"kind": "pid", "pid": pid, "start_time_ticks": start}
    try:
        return Reservation.model_validate(
            {
                **dict(zip(_RESERVATION_FIELDS, fields, strict=True)),
                "target": target,
                "identity": None if identity is None else json.loads(str(identity)),
            }
        )
    except (ValidationError, ValueError) as exc:
        raise StateStoreCorrupt(f"invalid reservation row {row[0]!r}: {exc}") from exc


def _read_workloads(conn: sqlite3.Connection) -> tuple[WorkloadRecord, ...]:
    rows = conn.execute(_SELECT_WORKLOADS).fetchall()
    return tuple(_workload_from_row(conn, r) for r in rows)


def _read_leases(conn: sqlite3.Connection) -> tuple[Lease, ...]:
    rows = conn.execute(_SELECT_LEASES).fetchall()
    return tuple(_lease_from_row(r) for r in rows)


def _workload_from_row(conn: sqlite3.Connection, row: tuple[object, ...]) -> WorkloadRecord:
    charges = dict(
        conn.execute(
            "SELECT domain_id, charge_bytes FROM workload_charges WHERE workload_id = ?",
            (row[0],),
        ).fetchall()
    )
    launch = conn.execute(
        "SELECT launch FROM workload_launches WHERE workload_id = ?", (row[0],)
    ).fetchone()
    try:
        return WorkloadRecord.model_validate(
            {
                "workload_id": row[0],
                "spec_name": row[1],
                "owner": row[2],
                "state": row[3],
                "created_at_ns": row[4],
                "updated_at_ns": row[5],
                "charges": charges,
                "launch": None if launch is None else LaunchFingerprint(digest=launch[0]),
            }
        )
    except ValidationError as exc:
        raise StateStoreCorrupt(f"invalid workload row {row[0]!r}: {exc}") from exc


def _lease_from_row(row: tuple[object, ...]) -> Lease:
    try:
        process_cols = row[6:10]
        if all(c is None for c in process_cols):
            process = None
        else:
            process = ProcessIdentity.model_validate(
                dict(
                    zip(
                        ("boot_id", "pid", "start_time_ticks", "cgroup_path"),
                        process_cols,
                        strict=True,
                    )
                )
            )
        return Lease.model_validate(
            {
                "lease_id": row[0],
                "workload_id": row[1],
                "owner": row[2],
                "created_at_ns": row[3],
                "ttl_s": row[4],
                "idle_ttl_s": row[5],
                "process": process,
                "armed_at_ns": row[10],
                "last_renewed_at_ns": row[11],
                "revision": row[12],
            }
        )
    except ValidationError as exc:
        raise StateStoreCorrupt(f"invalid lease row {row[0]!r}: {exc}") from exc


LAUNCHES_KEPT = 8
"""Launch configurations per profile whose use of the KV cache is kept."""
