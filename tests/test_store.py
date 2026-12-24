"""SQLite WAL state store: atomic domain operations and fail-closed opening."""

from __future__ import annotations

import contextlib
import errno
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from ballastd.errors import (
    InvalidTransition,
    LeaseAlreadyBound,
    LeaseConflict,
    LeaseExpired,
    LeaseOwnerMismatch,
    StateStoreBusy,
    StateStoreConflict,
    StateStoreCorrupt,
    StateStoreError,
    StateStoreExists,
    StateStoreMissing,
    StateStoreSchemaMismatch,
    StateStoreUnavailable,
    UnknownLease,
    UnknownWorkload,
)
from ballastd.lease import Lease, ProcessIdentity, arm
from ballastd.lifecycle import WorkloadState
from ballastd.store import DB_FILENAME, SCHEMA_VERSION, StateStore, WorkloadRecord
from tests.helpers import BOOT_ID

needs_file_modes = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs enforced POSIX file modes"
)

GIB = 2**30
S = WorkloadState
NS = 1_000_000_000


def _record(wid: str = "w1", owner: str = "agent-a") -> WorkloadRecord:
    return WorkloadRecord(
        workload_id=wid,
        spec_name="llama",
        owner=owner,
        state=S.PENDING,
        charges={"gpu0": 40 * GIB, "host": 4 * GIB},
        created_at_ns=1,
        updated_at_ns=1,
    )


def _lease(wid: str = "w1", lid: str = "l1", owner: str = "agent-a", at: int = 5) -> Lease:
    return arm(
        Lease(lease_id=lid, workload_id=wid, owner=owner, created_at_ns=at, idle_ttl_s=60.0),
        eviction_verified_at_ns=at,
    ).model_copy(update={"revision": 0})


def _proc(pid: int = 10) -> ProcessIdentity:
    return ProcessIdentity(
        boot_id=BOOT_ID, pid=pid, start_time_ticks=3, cgroup_path="/ballast.slice/w1.scope"
    )


def _running(store: StateStore, wid: str = "w1", lid: str = "l1") -> None:
    store.insert_workload(_record(wid))
    store.reserve_workload(wid, _lease(wid, lid), now_ns=5)
    store.transition_workload(wid, S.STARTING, now_ns=6)
    store.bind_lease(lid, owner="agent-a", process=_proc())
    store.transition_workload(wid, S.RUNNING, now_ns=7)


def _populated(tmp_path: Path) -> Path:
    path = tmp_path / DB_FILENAME
    with StateStore.create(path) as s:
        for i in range(30):
            s.insert_workload(_record(f"w{i}"))
        _running(s, "run", "lrun")
    return path


def _tamper(path: Path, *sql: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = OFF")
    for stmt in sql:
        conn.execute(stmt)
    conn.commit()
    conn.close()


class TestHappyPath:
    def test_create_uses_wal_and_records_version(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            assert s.journal_mode == "wal"
            assert s.schema_version == SCHEMA_VERSION

    def test_full_lifecycle_roundtrip(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        with StateStore.create(path) as s:
            _running(s)
            s.renew_lease("l1", owner="agent-a", now_ns=8, boot_id=BOOT_ID)
        with StateStore.open(path) as s:
            rec = s.get_workload("w1")
            assert rec is not None
            assert rec.state is S.RUNNING
            lease = s.get_lease_by_workload("w1")
            assert lease is not None
            assert lease.process == _proc()
            assert lease.last_renewed_at_ns == 8
            assert s.list_leases() == (lease,)
            s.request_release("l1", owner="agent-a", workload_id="w1", now_ns=9)
            s.finish_workload("w1", S.STOPPED, now_ns=10)
            assert s.get_lease("l1") is None
        with StateStore.open(path) as s:
            assert s.list_leases() == ()

    def test_release_of_reservation_closes_immediately(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            s.insert_workload(_record())
            s.reserve_workload("w1", _lease(), now_ns=5)
            rec = s.request_release("l1", owner="agent-a", workload_id="w1", now_ns=6)
            assert rec.state is S.STOPPED
            assert s.list_leases() == ()

    def test_transition_is_validated(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            s.insert_workload(_record())
            s.transition_workload("w1", S.EVICTING, now_ns=10)
            with pytest.raises(InvalidTransition):
                s.transition_workload("w1", S.RUNNING, now_ns=11)
            with pytest.raises(TypeError):
                s.transition_workload("w1", "reserved", now_ns=11)  # type: ignore[arg-type]
            with pytest.raises(InvalidTransition):
                s.transition_workload("w1", S.RESERVED, now_ns=11)


class TestLeaseWrites:
    """P0-05 (Astra) / Gemini #2: lease state changes only through guarded operations."""

    def test_no_unrestricted_upsert(self) -> None:
        assert not hasattr(StateStore, "put_lease")
        assert not hasattr(StateStore, "delete_lease")

    def test_cannot_rebind_or_unbind(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            _running(s)
            with pytest.raises(LeaseAlreadyBound):
                s.bind_lease("l1", owner="agent-a", process=_proc(pid=11))
            lease = s.get_lease("l1")
            assert lease is not None
            assert lease.process == _proc()

    def test_bind_and_renew_are_owner_checked(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            s.insert_workload(_record())
            s.reserve_workload("w1", _lease(), now_ns=5)
            with pytest.raises(InvalidTransition):
                s.bind_lease("l1", owner="agent-a", process=_proc())
            with pytest.raises(LeaseOwnerMismatch):
                s.bind_lease("l1", owner="agent-b", process=_proc())
            with pytest.raises(LeaseOwnerMismatch):
                s.renew_lease("l1", owner="agent-b", now_ns=6, boot_id=BOOT_ID)
            with pytest.raises(LeaseOwnerMismatch):
                s.request_release("l1", owner="agent-b", workload_id="w1", now_ns=6)
            with pytest.raises(LeaseConflict):
                s.request_release("l1", owner="agent-a", workload_id="w2", now_ns=6)

    def test_expired_lease_cannot_be_renewed_in_store(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            _running(s)
            with pytest.raises(LeaseExpired):
                s.renew_lease("l1", owner="agent-a", now_ns=5 + 60 * NS, boot_id=BOOT_ID)
            lease = s.get_lease("l1")
            assert lease is not None
            assert lease.last_renewed_at_ns is None

    def test_stale_writer_rejected(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        with StateStore.create(path) as s:
            s.insert_workload(_record())
            s.reserve_workload("w1", _lease(), now_ns=5)
        with StateStore.open(path) as a, StateStore.open(path) as b:
            stale = a.get_lease("l1")
            assert stale is not None
            b.renew_lease("l1", owner="agent-a", now_ns=7, boot_id=BOOT_ID)
            with a.transaction(), pytest.raises(LeaseConflict):
                a._write_lease(stale, stale.model_copy(update={"revision": 1}))

    def test_reserve_requires_fresh_armed_lease_for_same_owner(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            s.insert_workload(_record())
            unarmed = Lease(lease_id="l1", workload_id="w1", owner="agent-a", created_at_ns=5)
            with pytest.raises(StateStoreConflict):
                s.reserve_workload("w1", unarmed, now_ns=5)
            with pytest.raises(StateStoreConflict):
                s.reserve_workload("w1", _lease(owner="agent-b"), now_ns=5)
            with pytest.raises(StateStoreConflict):
                s.reserve_workload("w1", _lease(wid="w2"), now_ns=5)
            assert s.list_leases() == ()

    def test_unknown_lease(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s, pytest.raises(UnknownLease):
            s.renew_lease("nope", owner="a", now_ns=1, boot_id=BOOT_ID)


class TestLifecycleInvariants:
    """P0-06 (Astra) / Gemini #3: persisted lifecycle and leases stay consistent."""

    def test_running_requires_bound_lease(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            s.insert_workload(_record())
            s.reserve_workload("w1", _lease(), now_ns=5)
            s.transition_workload("w1", S.STARTING, now_ns=6)
            with pytest.raises(StateStoreConflict):
                s.transition_workload("w1", S.RUNNING, now_ns=7)

    def test_only_pending_can_be_inserted(self, tmp_path: Path) -> None:
        rec = _record().model_copy(update={"state": S.STARTING})
        with StateStore.create(tmp_path / DB_FILENAME) as s, pytest.raises(StateStoreConflict):
            s.insert_workload(rec)

    def test_record_requires_charges(self) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            WorkloadRecord.model_validate({**_record().model_dump(), "charges": {}})

    def test_duplicate_insert_is_a_conflict(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            s.insert_workload(_record())
            with pytest.raises(StateStoreConflict):
                s.insert_workload(_record())

    @pytest.mark.parametrize(
        ("sql", "match"),
        [
            (("DELETE FROM workload_charges WHERE workload_id = 'w3'",), "invalid workload row"),
            (("DELETE FROM leases WHERE workload_id = 'run'",), "has no lease"),
            (
                (
                    "UPDATE leases SET boot_id = NULL, pid = NULL, start_time_ticks = NULL,"
                    " cgroup_path = NULL WHERE workload_id = 'run'",
                ),
                "has no process",
            ),
            (("UPDATE workloads SET state = 'stopped' WHERE workload_id = 'run'",), "still holds"),
            (("UPDATE leases SET owner = 'agent-z' WHERE workload_id = 'run'",), "not owned"),
            (("UPDATE leases SET owner = 'INVALID OWNER!!' WHERE workload_id = 'run'",), "lease"),
            (("DELETE FROM workloads WHERE workload_id = 'run'",), "foreign key"),
            (
                ("INSERT INTO workload_charges VALUES ('ghost', 'gpu0', 1)",),
                "foreign key",
            ),
        ],
    )
    def test_open_rejects_inconsistent_state(
        self, tmp_path: Path, sql: tuple[str, ...], match: str
    ) -> None:
        path = _populated(tmp_path)
        _tamper(path, *sql)
        with pytest.raises(StateStoreCorrupt, match=match):
            StateStore.open(path)
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path, read_only=True)


class TestTransactions:
    """P1-04 (Astra) / Gemini #4: savepoint nesting and guarded commit/rollback."""

    def test_caught_inner_failure_rolls_back_only_inner_writes(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            with s.transaction():
                s.insert_workload(_record("a"))
                try:
                    with s.transaction():
                        s.insert_workload(_record("b"))
                        raise RuntimeError("inner")
                except RuntimeError:
                    pass
                s.insert_workload(_record("c"))
            assert [r.workload_id for r in s.list_workloads()] == ["a", "c"]

    def test_failing_domain_op_inside_outer_transaction_leaves_no_trace(
        self, tmp_path: Path
    ) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            s.insert_workload(_record())
            with s.transaction(), contextlib.suppress(StateStoreConflict):
                s.reserve_workload("w1", _lease(owner="agent-b"), now_ns=5)
            rec = s.get_workload("w1")
            assert rec is not None
            assert rec.state is S.PENDING
            assert s.list_leases() == ()

    def test_outer_failure_rolls_back_everything(self, tmp_path: Path) -> None:
        def run(s: StateStore) -> None:
            with s.transaction():
                s.insert_workload(_record("a"))
                with s.transaction():
                    s.insert_workload(_record("b"))
                raise RuntimeError("boom")

        with StateStore.create(tmp_path / DB_FILENAME) as s:
            with pytest.raises(RuntimeError, match="boom"):
                run(s)
            assert s.list_workloads() == ()

    def test_failed_commit_rolls_back_and_raises_store_error(self, tmp_path: Path) -> None:
        class FailingCommit:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self.conn = conn

            def __getattr__(self, name: str) -> object:
                return getattr(self.conn, name)

            def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
                if sql == "COMMIT":
                    raise sqlite3.OperationalError("disk I/O error")
                return self.conn.execute(sql, *args)

        with StateStore.create(tmp_path / DB_FILENAME) as s:
            real = s._live()
            s._conn = FailingCommit(real)  # type: ignore[assignment]
            with pytest.raises(StateStoreError):
                s.insert_workload(_record("a"))
            assert not real.in_transaction
            s._conn = real
            assert s.list_workloads() == ()
            s.insert_workload(_record("b"))  # the connection is still usable

    def test_busy_is_not_reported_as_corruption(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        StateStore.create(path).close()
        writer = sqlite3.connect(path, isolation_level=None)
        writer.execute("BEGIN IMMEDIATE")
        try:
            with StateStore.open(path) as s:
                s._live().execute("PRAGMA busy_timeout = 0")
                with pytest.raises(StateStoreBusy):
                    s.insert_workload(_record())
                assert not s._live().in_transaction
                assert s.list_workloads() == ()
        finally:
            writer.execute("ROLLBACK")
            writer.close()

    def test_read_only_store_rejects_writes(self, tmp_path: Path) -> None:
        path = _populated(tmp_path)
        with StateStore.open(path, read_only=True) as s, pytest.raises(StateStoreUnavailable):
            s.insert_workload(_record("new"))


class TestFailClosed:
    def test_open_missing_does_not_create(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        with pytest.raises(StateStoreMissing):
            StateStore.open(path)
        assert not path.exists()

    def test_create_refuses_existing_file(self, tmp_path: Path) -> None:
        path = _populated(tmp_path)
        before = path.read_bytes()
        with pytest.raises(StateStoreExists):
            StateStore.create(path)
        assert path.read_bytes() == before

    def test_create_refuses_leftover_wal(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        Path(f"{path}-wal").write_bytes(b"x")
        with pytest.raises(StateStoreExists):
            StateStore.create(path)
        assert not path.exists()

    def test_create_in_missing_directory_is_wrapped(self, tmp_path: Path) -> None:
        with pytest.raises(StateStoreUnavailable):
            StateStore.create(tmp_path / "missing" / DB_FILENAME)

    def test_empty_file(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        path.write_bytes(b"")
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path)
        assert path.read_bytes() == b""

    def test_garbage_file(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        path.write_bytes(b"not a database at all\n" * 100)
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path)

    @pytest.mark.parametrize("keep", [16, 100, 4096, 0.5])
    def test_truncated_file(self, tmp_path: Path, keep: float) -> None:
        path = _populated(tmp_path)
        data = path.read_bytes()
        cut = int(len(data) * keep) if isinstance(keep, float) else int(keep)
        path.write_bytes(data[:cut])
        with pytest.raises(StateStoreError):
            StateStore.open(path)
        assert path.read_bytes() == data[:cut]

    def test_corrupted_pages(self, tmp_path: Path) -> None:
        path = _populated(tmp_path)
        data = bytearray(path.read_bytes())
        page_size = int.from_bytes(data[16:18], "big")
        for i in range(page_size, len(data)):
            data[i] = 0xA5
        path.write_bytes(bytes(data))
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path)

    def test_unknown_schema_version(self, tmp_path: Path) -> None:
        path = _populated(tmp_path)
        _tamper(path, f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        with pytest.raises(StateStoreSchemaMismatch, match="schema version"):
            StateStore.open(path)

    def test_foreign_sqlite_database(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        _tamper(path, "CREATE TABLE something (x INTEGER)")
        with pytest.raises(StateStoreSchemaMismatch, match="not a ballastd"):
            StateStore.open(path)

    @pytest.mark.parametrize(
        "sql",
        [
            ("DROP TABLE leases",),
            ("CREATE INDEX extra ON workloads (owner)",),
            # Weakened constraints with the same table names (P1-03).
            (
                "PRAGMA writable_schema = ON",
                "UPDATE sqlite_schema SET sql = replace(sql, 'CHECK (charge_bytes >= 0)', '')"
                " WHERE name = 'workload_charges'",
            ),
        ],
    )
    def test_schema_must_match_exactly(self, tmp_path: Path, sql: tuple[str, ...]) -> None:
        path = _populated(tmp_path)
        _tamper(path, *sql)
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path)

    def test_directory_instead_of_file(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        path.mkdir()
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path)

    def test_directory_that_cannot_be_opened_as_on_windows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / DB_FILENAME
        path.mkdir()

        def denied(*_args: object, **_kwargs: object) -> int:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))

        monkeypatch.setattr(os, "open", denied)
        with pytest.raises(StateStoreCorrupt, match="not a regular file"):
            StateStore.open(path)
        path.rmdir()
        path.write_bytes(b"")
        with pytest.raises(StateStoreUnavailable):
            StateStore.open(path)

    @needs_file_modes
    def test_unreadable_file_is_unavailable_not_corrupt(self, tmp_path: Path) -> None:
        path = _populated(tmp_path)
        path.chmod(0)
        try:
            with pytest.raises(StateStoreUnavailable):
                StateStore.open(path)
        finally:
            path.chmod(0o600)

    @needs_file_modes
    def test_read_only_open_works_on_read_only_file_and_changes_nothing(
        self, tmp_path: Path
    ) -> None:
        path = _populated(tmp_path)
        before = path.read_bytes()
        path.chmod(0o444)
        try:
            with StateStore.open(path, read_only=True) as s:
                assert len(s.list_workloads()) == 31
            assert path.read_bytes() == before
        finally:
            path.chmod(0o600)


def test_no_raw_sqlite_errors_escape(tmp_path: Path) -> None:
    """Gemini #6: CRUD failures surface as domain errors, never raw sqlite3 errors."""
    path = _populated(tmp_path)
    with StateStore.open(path) as s:
        with pytest.raises(StateStoreConflict):
            s.insert_workload(_record("run"))
        with pytest.raises(UnknownWorkload):
            s.reserve_workload("ghost", _lease("ghost"), now_ns=1)
        with pytest.raises(StateStoreConflict):  # lease_id collision with an existing lease
            s.reserve_workload("w0", _lease("w0", lid="lrun"), now_ns=1)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks and modes")
def test_store_and_migration_reject_redirected_paths(tmp_path: Path) -> None:
    from ballastd.store.migrations import migrate  # noqa: PLC0415

    path = tmp_path / DB_FILENAME
    StateStore.create(path).close()
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(StateStoreCorrupt):
        StateStore.open(link)
    with pytest.raises(StateStoreCorrupt):
        migrate(link)
    tmp_path.chmod(0o770)
    with pytest.raises(StateStoreUnavailable):
        StateStore.open(path)


def test_reopen_rejects_bound_reservation(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    with StateStore.create(path) as store:
        _running(store)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE workloads SET state='reserved'")
        conn.commit()
    with pytest.raises(StateStoreCorrupt):
        StateStore.open(path)


class TestStartTimes:
    def test_only_the_last_few_of_each_profile_are_kept(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        with StateStore.create(path) as store:
            assert store.start_times("llm") == ()
            for seconds in range(1, 8):
                store.add_start_time("llm", seconds * NS)
            store.add_start_time("embed", 0)
        with StateStore.open(path) as store:
            assert store.start_times("llm") == tuple(n * NS for n in range(3, 8))
            assert store.start_times("embed") == (0,)

    def test_a_time_below_zero_is_refused(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as store:
            with pytest.raises(ValueError, match="greater than or equal to 0"):
                store.add_start_time("llm", -1)
            assert store.start_times("llm") == ()

    def test_a_row_that_was_changed_by_hand_fails_the_store_closed(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        StateStore.create(path).close()
        conn = sqlite3.connect(path)
        with contextlib.closing(conn), conn:
            conn.execute("INSERT INTO start_times VALUES ('not a name!', 0, 1)")
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path)
