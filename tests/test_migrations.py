"""Forward-only, atomic, fail-closed schema migrations."""

from __future__ import annotations

import contextlib
import hashlib
import sqlite3
from collections.abc import Iterable
from pathlib import Path

import pytest

from ballastd.errors import (
    StateStoreConflict,
    StateStoreCorrupt,
    StateStoreError,
    StateStoreMissing,
    StateStoreSchemaMismatch,
)
from ballastd.lifecycle import WorkloadState
from ballastd.store import DB_FILENAME, SCHEMA_VERSION, StateStore
from ballastd.store.migrations import (
    LEGACY_OWNER,
    MIGRATIONS,
    SCHEMA_SNAPSHOTS,
    Migration,
    migrate,
    open_store,
    snapshot_schema,
)
from ballastd.store.schema import APPLICATION_ID, reference_schema
from ballastd.store.sqlite import ScopeBreach
from tests.helpers import BOOT_ID

S = WorkloadState
GIB = 2**30


Row = tuple[str, tuple[object, ...]]


def _v1_db(path: Path, statements: Iterable[str] = SCHEMA_SNAPSHOTS[1], *rows: Row) -> Path:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("BEGIN")
    for stmt in statements:
        conn.execute(stmt)
    for sql, params in rows:
        conn.execute(sql, params)
    conn.execute("PRAGMA user_version = 1")
    conn.execute("COMMIT")
    conn.close()
    return path


_W = "INSERT INTO workloads VALUES (?, ?, ?, ?, ?)"
_C = "INSERT INTO workload_charges VALUES (?, ?, ?)"
_L = "INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
_RUN: tuple[Row, Row] = (
    (_W, ("run", "llama", "running", 1, 5)),
    (_C, ("run", "host", 1)),
)

_V1_ROWS: tuple[Row, ...] = (
    (_W, ("run", "llama", "running", 1, 5)),
    (_W, ("new", "llama", "pending", 2, 2)),
    (_W, ("old", "llama", "stopped", 1, 9)),
    (_C, ("run", "gpu0", 8 * GIB)),
    (_C, ("new", "host", GIB)),
    (_C, ("old", "host", GIB)),
    (
        _L,
        (
            "l-run",
            "run",
            "agent-a",
            3,
            None,
            60.0,
            BOOT_ID,
            42,
            7,
            "/ballast.slice/run.scope",
            None,
            2,
        ),
    ),
)


def _digest(path: Path) -> str:
    """Logical content digest (independent of WAL checkpointing)."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        parts = [str(conn.execute("PRAGMA user_version").fetchone())]
        parts.extend(map(str, conn.execute("SELECT * FROM sqlite_schema ORDER BY name")))
        for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'"):
            query = f"SELECT * FROM {name} ORDER BY 1"  # noqa: S608 - names from sqlite_schema
            parts.extend(map(str, conn.execute(query)))
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()
    finally:
        conn.close()


def test_v1_to_v2_preserves_data(tmp_path: Path) -> None:
    path = _v1_db(tmp_path / DB_FILENAME, SCHEMA_SNAPSHOTS[1], *_V1_ROWS)
    report = migrate(path)
    assert (report.from_version, report.to_version, report.migrated) == (1, SCHEMA_VERSION, True)
    assert report.applied == tuple(m.description for m in MIGRATIONS)
    with StateStore.open(path) as store:
        assert store.schema_version == SCHEMA_VERSION
        run = store.get_workload("run")
        assert run is not None
        assert run.owner == "agent-a"
        assert run.state is S.RUNNING
        assert run.charges == {"gpu0": 8 * GIB}
        new = store.get_workload("new")
        assert new is not None
        assert new.owner == LEGACY_OWNER
        lease = store.get_lease_by_workload("run")
        assert lease is not None
        assert lease.armed_at_ns == 3  # unarmed v1 lease armed at creation
        assert lease.last_renewed_at_ns == 3  # v1 renewal (2) clamped to arming
        assert lease.revision == 0
        assert lease.process is not None
        assert lease.process.pid == 42
    # Idempotent: already current, nothing applied, nothing written.
    before = _digest(path)
    again = migrate(path)
    assert not again.migrated
    assert again.applied == ()
    assert _digest(path) == before
    store, rep = open_store(path)
    store.close()
    assert not rep.migrated


def test_last_renewed_is_clamped_to_armed(tmp_path: Path) -> None:
    rows = (*_RUN, (_L, ("l", "run", "o", 10, None, None, BOOT_ID, 42, 7, "/a.scope", None, 4)))
    path = _v1_db(tmp_path / DB_FILENAME, SCHEMA_SNAPSHOTS[1], *rows)
    migrate(path)
    with StateStore.open(path) as store:
        lease = store.get_lease("l")
        assert lease is not None
        assert lease.armed_at_ns == 10
        assert lease.last_renewed_at_ns == 10


@pytest.mark.parametrize(
    ("row", "error"),
    [
        # pid beyond PID_MAX_LIMIT violates a tightened v2 CHECK.
        (
            (_L, ("l", "run", "o", 1, None, None, BOOT_ID, 99999999, 7, "/a.scope", 1, None)),
            StateStoreConflict,
        ),
        # A process without a cgroup path cannot be represented in v2.
        (
            (_L, ("l", "run", "o", 1, None, None, BOOT_ID, 5, 7, None, 1, None)),
            StateStoreConflict,
        ),
        # A charged workload without a lease fails v2 lifecycle validation.
        (("SELECT 1", ()), StateStoreCorrupt),
    ],
)
def test_invalid_rows_roll_back_whole_migration(
    tmp_path: Path, row: Row, error: type[StateStoreError]
) -> None:
    rows = (*_RUN, row)
    path = _v1_db(tmp_path / DB_FILENAME, SCHEMA_SNAPSHOTS[1], *rows)
    before = _digest(path)
    with pytest.raises(error):
        migrate(path)
    assert _digest(path) == before  # still exactly v1
    with pytest.raises(StateStoreSchemaMismatch):
        StateStore.open(path)


def test_weakened_v1_schema_is_refused(tmp_path: Path) -> None:
    weakened = [s.replace("CHECK (charge_bytes >= 0)", "") for s in SCHEMA_SNAPSHOTS[1]]
    path = _v1_db(tmp_path / DB_FILENAME, weakened)
    before = _digest(path)
    with pytest.raises(StateStoreCorrupt, match="schema differs from schema v1"):
        migrate(path)
    assert _digest(path) == before


def test_extra_objects_are_refused(tmp_path: Path) -> None:
    extra = [*SCHEMA_SNAPSHOTS[1], "CREATE TABLE backdoor (x)"]
    path = _v1_db(tmp_path / DB_FILENAME, extra)
    with pytest.raises(StateStoreCorrupt):
        migrate(path)


def test_future_and_uninitialised_versions_fail_closed(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    StateStore.create(path).close()
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    with pytest.raises(StateStoreSchemaMismatch, match="supports up to"):
        migrate(path)
    with pytest.raises(StateStoreSchemaMismatch):
        open_store(path)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()
    with pytest.raises(StateStoreSchemaMismatch, match="no initialised schema"):
        migrate(path)


def test_foreign_missing_and_garbage_files(tmp_path: Path) -> None:
    with pytest.raises(StateStoreMissing):
        migrate(tmp_path / "absent.db")
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database at all, just bytes")
    with pytest.raises(StateStoreCorrupt):
        migrate(junk)
    (tmp_path / "dir.db").mkdir()
    with pytest.raises(StateStoreCorrupt):
        migrate(tmp_path / "dir.db")
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    with pytest.raises(StateStoreSchemaMismatch, match="not a ballastd state store"):
        migrate(other)


def test_corrupt_pages_fail_closed(tmp_path: Path) -> None:
    path = _v1_db(tmp_path / DB_FILENAME, SCHEMA_SNAPSHOTS[1], *_V1_ROWS)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    data = bytearray(path.read_bytes())
    page = 4096
    for i in range(page, len(data)):
        data[i] = 0xA5
    path.write_bytes(bytes(data))
    with pytest.raises(StateStoreError):
        migrate(path)


def test_migration_framework_rules(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="forward-only"):
        Migration(1, 3, "skip", lambda _: None)
    with pytest.raises(ValueError, match="forward-only"):
        Migration(2, 1, "down", lambda _: None)
    path = _v1_db(tmp_path / DB_FILENAME, SCHEMA_SNAPSHOTS[1])
    with pytest.raises(StateStoreSchemaMismatch, match="no migration path"):
        migrate(path, migrations=())
    with pytest.raises(StateStoreSchemaMismatch, match="duplicate"):
        migrate(path, migrations=(*MIGRATIONS, *MIGRATIONS))
    with pytest.raises(StateStoreSchemaMismatch):
        snapshot_schema(99)
    assert snapshot_schema(SCHEMA_VERSION) == reference_schema()

    def broken(conn: sqlite3.Connection) -> None:
        MIGRATIONS[0].apply(conn)
        conn.execute("CREATE TABLE stray (x)")

    before = _digest(path)
    with pytest.raises(StateStoreCorrupt, match="produced a wrong schema"):
        migrate(path, migrations=(Migration(1, 2, "broken", broken), *MIGRATIONS[1:]))
    assert _digest(path) == before
    assert migrate(path).migrated


@pytest.mark.parametrize("version", [6, 7])
def test_to_v8_keeps_workloads_and_forgets_the_cache_figures(tmp_path: Path, version: int) -> None:
    path = tmp_path / DB_FILENAME
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("BEGIN")
    for stmt in SCHEMA_SNAPSHOTS[version]:
        conn.execute(stmt)
    conn.execute("INSERT INTO workloads VALUES ('run', 'llama', 'agent', 'running', 1, 5)")
    conn.execute(_C, ("run", "gpu0", 8 * GIB))
    conn.execute(_C, ("run", "host", GIB))
    lease = ("l", "run", "agent", 3, None, None, BOOT_ID, 42, 7, "/a.scope", 3, 3, 0)
    conn.execute("INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", lease)
    conn.execute("INSERT INTO start_times VALUES ('llama', 0, 11)")
    conn.execute("INSERT INTO start_times VALUES ('llama', 1, 22)")
    conn.execute("INSERT INTO cache_use VALUES ('llama', 1024, 512, 100, 7, 3)")
    conn.execute(f"PRAGMA user_version = {version}")
    conn.execute("COMMIT")
    conn.close()
    report = migrate(path)
    assert (report.from_version, report.to_version) == (version, SCHEMA_VERSION)
    assert report.applied[-2] == "launch configuration of the KV cache figures"
    with StateStore.open(path) as store:
        run = store.get_workload("run")
        assert run is not None
        assert run.state is S.RUNNING
        assert run.charges == {"gpu0": 8 * GIB, "host": GIB}
        assert run.launch is None
        assert store.get_lease_by_workload("run") is not None
        assert store.start_times("llama") == (11, 22)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cache_use").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM workload_launches").fetchone() == (0,)


def test_to_v9_adds_an_empty_table_and_keeps_the_rest(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    digest = "a" * 64
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("BEGIN")
    for stmt in SCHEMA_SNAPSHOTS[8]:
        conn.execute(stmt)
    conn.execute("INSERT INTO workloads VALUES ('run', 'llama', 'agent', 'running', 1, 5)")
    conn.execute(_C, ("run", "host", GIB))
    lease = ("l", "run", "agent", 3, None, None, BOOT_ID, 42, 7, "/a.scope", 3, 3, 0)
    conn.execute("INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", lease)
    conn.execute("INSERT INTO cache_use VALUES ('llama', ?, 1024, 512, 100, 7, 3)", (digest,))
    conn.execute("INSERT INTO workload_launches VALUES ('run', ?)", (digest,))
    conn.execute("PRAGMA user_version = 8")
    conn.execute("COMMIT")
    conn.close()
    report = migrate(path)
    assert (report.from_version, report.to_version) == (8, 9)
    assert report.applied == ("scopes that a process escaped from",)
    with StateStore.open(path) as store:
        run = store.get_workload("run")
        assert run is not None
        assert run.launch is not None
        assert run.launch.digest == digest
        assert store.cache_use("llama", run.launch) is not None
        assert store.list_breaches() == ()
        breach = ScopeBreach(workload_id="run", boot_id=BOOT_ID, scope="/a.scope")
        store.record_breach(breach)
        store.record_breach(breach)
    assert not migrate(path).migrated
    with StateStore.open(path) as store:
        assert store.get_breach("run") == breach
        store.transition_workload("run", S.STOPPING, now_ns=6)
        store.finish_workload("run", S.STOPPED, now_ns=7)
        assert store.list_breaches() == ()
        with pytest.raises(StateStoreConflict):
            store.record_breach(breach)
