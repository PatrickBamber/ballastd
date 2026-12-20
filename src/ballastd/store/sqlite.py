"""Atomic, fail-closed SQLite (WAL) state store.

Guarantees:

* **Explicit creation only.** :meth:`StateStore.create` creates a new file
  exclusively (``O_EXCL``) and refuses if the database or any of its
  ``-wal``/``-shm``/``-journal`` siblings already exist.
  :meth:`StateStore.open` never creates anything.
* **Fail closed.** Opening a file that is missing, not SQLite, truncated,
  corrupt, not a ballastd database, or of an unknown schema version raises a
  :class:`~ballastd.errors.StateStoreError`. State is never silently recreated
  or wiped; the operator decides what to do with the file.
* **Atomicity.** WAL journal mode, ``synchronous=FULL``, foreign keys on, and
  every mutation runs inside ``BEGIN IMMEDIATE`` ... ``COMMIT``.
* Rows read back are re-validated through the strict models; a row that does
  not validate is treated as corruption.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Annotated, Self

from pydantic import Field, ValidationError

from ballastd.errors import (
    StateStoreCorrupt,
    StateStoreError,
    StateStoreExists,
    StateStoreMissing,
    StateStoreSchemaMismatch,
    UnknownWorkload,
)
from ballastd.lease import Lease, ProcessIdentity
from ballastd.lifecycle import WorkloadState, check_transition
from ballastd.store.schema import (
    APPLICATION_ID,
    EXPECTED_TABLES,
    SCHEMA_STATEMENTS,
    SCHEMA_VERSION,
)
from ballastd.strict import ByteCount, Identifier, StrictModel, TimestampNs

__all__ = ["StateStore", "WorkloadRecord"]

_SQLITE_MAGIC = b"SQLite format 3\x00"
_SIDECARS = ("-wal", "-shm", "-journal")


class WorkloadRecord(StrictModel):
    workload_id: Identifier
    spec_name: Identifier
    state: Annotated[WorkloadState, Field(strict=False)]
    charges: dict[Identifier, ByteCount]
    created_at_ns: TimestampNs
    updated_at_ns: TimestampNs


def _connect(path: Path) -> sqlite3.Connection:
    # mode=rw: never let sqlite create a file implicitly.
    conn = sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=rw",
        uri=True,
        isolation_level=None,
        check_same_thread=True,
    )
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _pragma(conn: sqlite3.Connection, name: str) -> object:
    row = conn.execute(f"PRAGMA {name}").fetchone()
    return None if row is None else row[0]


class StateStore:
    """Single-connection store. Not thread-safe; owned by the daemon's state task."""

    def __init__(self, conn: sqlite3.Connection, path: Path) -> None:
        self._conn = conn
        self._path = path

    # -- lifecycle ------------------------------------------------------------------

    @classmethod
    def create(cls, path: Path) -> Self:
        """Create and initialise a brand-new store. Refuses to touch existing files."""
        for candidate in (path, *(Path(f"{path}{s}") for s in _SIDECARS)):
            if candidate.exists() or candidate.is_symlink():
                raise StateStoreExists(f"refusing to create state store: {candidate} exists")
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise StateStoreExists(f"refusing to create state store: {path} exists") from exc
        os.close(fd)

        conn: sqlite3.Connection | None = None
        try:
            conn = _connect(path)
            conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            mode = _pragma(conn, "journal_mode = WAL")
            if mode != "wal":
                raise StateStoreError(f"could not enable WAL mode (got {mode!r})")
            conn.execute("BEGIN IMMEDIATE")
            for stmt in SCHEMA_STATEMENTS:
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            # Only ever removes the file this call itself just created.
            if conn is not None:
                conn.close()
            for leftover in (path, *(Path(f"{path}{s}") for s in _SIDECARS)):
                with suppress(FileNotFoundError):
                    leftover.unlink()
            raise
        store = cls(conn, path)
        store._configure()
        return store

    @classmethod
    def open(cls, path: Path) -> Self:
        """Open an existing store, failing closed on anything unexpected."""
        if not path.exists():
            raise StateStoreMissing(f"state store {path} does not exist")
        if not path.is_file():
            raise StateStoreCorrupt(f"state store {path} is not a regular file")
        with path.open("rb") as fh:
            header = fh.read(len(_SQLITE_MAGIC))
        if header != _SQLITE_MAGIC:
            raise StateStoreCorrupt(
                f"state store {path} is not an SQLite database (empty, truncated or overwritten)"
            )

        conn = _connect(path)
        try:
            cls._validate(conn, path)
            store = cls(conn, path)
            store._configure()
        except sqlite3.DatabaseError as exc:
            conn.close()
            raise StateStoreCorrupt(f"state store {path} is unreadable: {exc}") from exc
        except BaseException:
            conn.close()
            raise
        return store

    @staticmethod
    def _validate(conn: sqlite3.Connection, path: Path) -> None:
        app_id = _pragma(conn, "application_id")
        if app_id != APPLICATION_ID:
            raise StateStoreSchemaMismatch(
                f"{path} is not a ballastd state store (application_id={app_id!r})"
            )
        version = _pragma(conn, "user_version")
        if version != SCHEMA_VERSION:
            raise StateStoreSchemaMismatch(
                f"{path} has schema version {version!r}; this build supports {SCHEMA_VERSION}"
            )
        check = [row[0] for row in conn.execute("PRAGMA quick_check").fetchall()]
        if check != ["ok"]:
            raise StateStoreCorrupt(f"{path} failed integrity check: {check[:5]}")
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if tables != EXPECTED_TABLES:
            raise StateStoreCorrupt(f"{path} has unexpected tables {sorted(tables)}")

    def _configure(self) -> None:
        mode = _pragma(self._conn, "journal_mode = WAL")
        if mode != "wal":
            raise StateStoreError(f"could not enable WAL mode (got {mode!r})")
        self._conn.execute("PRAGMA synchronous = FULL")
        self._conn.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def schema_version(self) -> int:
        version = _pragma(self._conn, "user_version")
        assert isinstance(version, int)  # noqa: S101 - validated on open
        return version

    @property
    def journal_mode(self) -> str:
        return str(_pragma(self._conn, "journal_mode"))

    # -- transactions -------------------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Run the block atomically. Nested use joins the outer transaction."""
        if self._conn.in_transaction:
            yield
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # -- workloads ---------------------------------------------------------------------

    def insert_workload(self, record: WorkloadRecord) -> None:
        with self.transaction():
            self._conn.execute(
                "INSERT INTO workloads (workload_id, spec_name, state, created_at_ns,"
                " updated_at_ns) VALUES (?, ?, ?, ?, ?)",
                (
                    record.workload_id,
                    record.spec_name,
                    record.state.value,
                    record.created_at_ns,
                    record.updated_at_ns,
                ),
            )
            self._conn.executemany(
                "INSERT INTO workload_charges (workload_id, domain_id, charge_bytes)"
                " VALUES (?, ?, ?)",
                [(record.workload_id, d, b) for d, b in sorted(record.charges.items())],
            )

    def get_workload(self, workload_id: str) -> WorkloadRecord | None:
        row = self._conn.execute(
            "SELECT workload_id, spec_name, state, created_at_ns, updated_at_ns"
            " FROM workloads WHERE workload_id = ?",
            (workload_id,),
        ).fetchone()
        return None if row is None else self._workload_from_row(row)

    def list_workloads(self) -> tuple[WorkloadRecord, ...]:
        rows = self._conn.execute(
            "SELECT workload_id, spec_name, state, created_at_ns, updated_at_ns"
            " FROM workloads ORDER BY created_at_ns, workload_id"
        ).fetchall()
        return tuple(self._workload_from_row(r) for r in rows)

    def transition_workload(
        self, workload_id: str, dst: WorkloadState, *, now_ns: int
    ) -> WorkloadRecord:
        """Persist a lifecycle transition, validated against the state machine."""
        with self.transaction():
            current = self.get_workload(workload_id)
            if current is None:
                raise UnknownWorkload(workload_id)
            check_transition(current.state, dst)
            self._conn.execute(
                "UPDATE workloads SET state = ?, updated_at_ns = ? WHERE workload_id = ?",
                (dst.value, max(now_ns, current.updated_at_ns), workload_id),
            )
            updated = self.get_workload(workload_id)
        assert updated is not None  # noqa: S101 - row updated in this transaction
        return updated

    def _workload_from_row(self, row: tuple[object, ...]) -> WorkloadRecord:
        charges = dict(
            self._conn.execute(
                "SELECT domain_id, charge_bytes FROM workload_charges WHERE workload_id = ?",
                (row[0],),
            ).fetchall()
        )
        try:
            return WorkloadRecord.model_validate(
                {
                    "workload_id": row[0],
                    "spec_name": row[1],
                    "state": row[2],
                    "created_at_ns": row[3],
                    "updated_at_ns": row[4],
                    "charges": charges,
                }
            )
        except ValidationError as exc:
            raise StateStoreCorrupt(f"invalid workload row {row[0]!r}: {exc}") from exc

    # -- leases --------------------------------------------------------------------------

    def put_lease(self, lease: Lease) -> None:
        proc = lease.process
        with self.transaction():
            self._conn.execute(
                "INSERT INTO leases (lease_id, workload_id, owner, created_at_ns, ttl_s,"
                " idle_ttl_s, boot_id, pid, start_time_ticks, cgroup_path, armed_at_ns,"
                " last_renewed_at_ns) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (lease_id) DO UPDATE SET"
                "  ttl_s = excluded.ttl_s, idle_ttl_s = excluded.idle_ttl_s,"
                "  boot_id = excluded.boot_id, pid = excluded.pid,"
                "  start_time_ticks = excluded.start_time_ticks,"
                "  cgroup_path = excluded.cgroup_path, armed_at_ns = excluded.armed_at_ns,"
                "  last_renewed_at_ns = excluded.last_renewed_at_ns"
                " WHERE leases.workload_id = excluded.workload_id"
                "   AND leases.owner = excluded.owner",
                (
                    lease.lease_id,
                    lease.workload_id,
                    lease.owner,
                    lease.created_at_ns,
                    lease.ttl_s,
                    lease.idle_ttl_s,
                    None if proc is None else proc.boot_id,
                    None if proc is None else proc.pid,
                    None if proc is None else proc.start_time_ticks,
                    None if proc is None else proc.cgroup_path,
                    lease.armed_at_ns,
                    lease.last_renewed_at_ns,
                ),
            )
            stored = self.get_lease(lease.lease_id)
            if stored != lease:
                raise StateStoreError(
                    f"lease {lease.lease_id} conflicts with the stored lease (owner/workload)"
                )

    def get_lease(self, lease_id: str) -> Lease | None:
        row = self._conn.execute(
            "SELECT lease_id, workload_id, owner, created_at_ns, ttl_s, idle_ttl_s, boot_id,"
            " pid, start_time_ticks, cgroup_path, armed_at_ns, last_renewed_at_ns"
            " FROM leases WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            process = (
                None
                if row[7] is None
                else ProcessIdentity(
                    boot_id=row[6], pid=row[7], start_time_ticks=row[8], cgroup_path=row[9]
                )
            )
            return Lease(
                lease_id=row[0],
                workload_id=row[1],
                owner=row[2],
                created_at_ns=row[3],
                ttl_s=row[4],
                idle_ttl_s=row[5],
                process=process,
                armed_at_ns=row[10],
                last_renewed_at_ns=row[11],
            )
        except ValidationError as exc:
            raise StateStoreCorrupt(f"invalid lease row {row[0]!r}: {exc}") from exc

    def delete_lease(self, lease_id: str) -> bool:
        with self.transaction():
            cur = self._conn.execute("DELETE FROM leases WHERE lease_id = ?", (lease_id,))
        return cur.rowcount == 1
