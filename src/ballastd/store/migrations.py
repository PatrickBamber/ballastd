"""Forward-only, versioned, atomic schema migrations for ``ballastd.db``.

Rules:

* **Forward only.** Each :class:`Migration` moves exactly one version up
  (``n -> n + 1``). There are no down-migrations; a database from a *newer*
  build (``user_version > SCHEMA_VERSION``) is refused, never "repaired".
* **Exact source schema.** Before a step runs, the stored schema must equal the
  frozen snapshot of its source version (:data:`SCHEMA_SNAPSHOTS`). A database
  whose constraints were weakened, or that has extra tables/indexes, is refused
  as corrupt instead of being migrated into a valid-looking store.
* **Atomic.** Every step of a run executes inside one ``BEGIN IMMEDIATE``
  transaction together with the ``user_version`` bump. After the last step the
  result must equal the current reference schema, pass ``quick_check`` and
  ``foreign_key_check``, and pass the store's full row/lifecycle validation,
  all *before* ``COMMIT``. Any failure rolls the whole run back, leaving the
  file byte-for-byte at its original version.
* **Fail closed.** Missing, non-SQLite, foreign (``application_id``), corrupt,
  uninitialised (``user_version = 0``), future or unknown versions raise a
  :class:`~ballastd.errors.StateStoreError`.

To add schema v10: v9 is already frozen here (``_V9_STATEMENTS``; a test pins
it to the live schema while ``SCHEMA_VERSION == 9``). Put the new statements in
:mod:`ballastd.store.schema`, bump ``SCHEMA_VERSION`` and append
``Migration(9, 10, ...)`` to :data:`MIGRATIONS`, with its DDL written literally
in the step (never derived from the live schema). In :data:`SCHEMA_SNAPSHOTS`,
keep ``9: _V9_STATEMENTS``; the live schema then counts as v10.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ballastd.errors import (
    StateStoreCorrupt,
    StateStoreError,
    StateStoreSchemaMismatch,
    StateStoreUnavailable,
)
from ballastd.store.schema import (
    APPLICATION_ID,
    SCHEMA_STATEMENTS,
    SCHEMA_VERSION,
    SchemaRow,
    schema_rows,
)
from ballastd.store.sqlite import (
    StateStore,
    check_db_file,
    classify_sqlite_error,
    require_identity,
    validate_contents,
)

__all__ = [
    "LEGACY_OWNER",
    "MIGRATIONS",
    "SCHEMA_SNAPSHOTS",
    "Migration",
    "MigrationReport",
    "migrate",
    "open_store",
    "snapshot_schema",
]

#: Owner recorded for v1 workloads that hold no lease (v1 kept owners only on leases).
LEGACY_OWNER = "legacy"

# -- frozen historical schemas ----------------------------------------------------------

_V1_STATES = "'pending', 'evicting', 'starting', 'running', 'stopping', 'stopped', 'failed'"

#: Schema v1 exactly as released in the first M1 commit. Never edit.
_V1_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE workloads (
        workload_id   TEXT    PRIMARY KEY NOT NULL,
        spec_name     TEXT    NOT NULL,
        state         TEXT    NOT NULL CHECK (state IN ({_V1_STATES})),
        created_at_ns INTEGER NOT NULL CHECK (created_at_ns >= 0),
        updated_at_ns INTEGER NOT NULL CHECK (updated_at_ns >= created_at_ns)
    ) STRICT
    """,
    """
    CREATE TABLE workload_charges (
        workload_id  TEXT    NOT NULL REFERENCES workloads (workload_id) ON DELETE CASCADE,
        domain_id    TEXT    NOT NULL,
        charge_bytes INTEGER NOT NULL CHECK (charge_bytes >= 0),
        PRIMARY KEY (workload_id, domain_id)
    ) STRICT
    """,
    """
    CREATE TABLE leases (
        lease_id            TEXT    PRIMARY KEY NOT NULL,
        workload_id         TEXT    NOT NULL UNIQUE
                                    REFERENCES workloads (workload_id) ON DELETE CASCADE,
        owner               TEXT    NOT NULL,
        created_at_ns       INTEGER NOT NULL CHECK (created_at_ns >= 0),
        ttl_s               REAL    CHECK (ttl_s IS NULL OR ttl_s > 0),
        idle_ttl_s          REAL    CHECK (idle_ttl_s IS NULL OR idle_ttl_s > 0),
        boot_id             TEXT,
        pid                 INTEGER CHECK (pid IS NULL OR pid > 0),
        start_time_ticks    INTEGER CHECK (start_time_ticks IS NULL OR start_time_ticks >= 0),
        cgroup_path         TEXT,
        armed_at_ns         INTEGER,
        last_renewed_at_ns  INTEGER,
        CHECK ((boot_id IS NULL) = (pid IS NULL) AND (pid IS NULL) = (start_time_ticks IS NULL)),
        CHECK (cgroup_path IS NULL OR pid IS NOT NULL)
    ) STRICT
    """,
)

_V2_STATES = (
    "'pending', 'evicting', 'reserved', 'starting', 'running', 'stopping', 'stopped', 'failed'"
)

#: Schema v2 exactly as released (owners, armed leases, revisions). Never edit.
_V2_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE workloads (
        workload_id   TEXT    PRIMARY KEY NOT NULL,
        spec_name     TEXT    NOT NULL,
        owner         TEXT    NOT NULL,
        state         TEXT    NOT NULL CHECK (state IN ({_V2_STATES})),
        created_at_ns INTEGER NOT NULL CHECK (created_at_ns >= 0),
        updated_at_ns INTEGER NOT NULL CHECK (updated_at_ns >= created_at_ns)
    ) STRICT
    """,
    """
    CREATE TABLE workload_charges (
        workload_id  TEXT    NOT NULL REFERENCES workloads (workload_id) ON DELETE CASCADE,
        domain_id    TEXT    NOT NULL,
        charge_bytes INTEGER NOT NULL CHECK (charge_bytes >= 0),
        PRIMARY KEY (workload_id, domain_id)
    ) STRICT
    """,
    """
    CREATE TABLE leases (
        lease_id            TEXT    PRIMARY KEY NOT NULL,
        workload_id         TEXT    NOT NULL UNIQUE
                                    REFERENCES workloads (workload_id) ON DELETE CASCADE,
        owner               TEXT    NOT NULL,
        created_at_ns       INTEGER NOT NULL CHECK (created_at_ns >= 0),
        ttl_s               REAL    CHECK (ttl_s IS NULL OR ttl_s >= 0.001),
        idle_ttl_s          REAL    CHECK (idle_ttl_s IS NULL OR idle_ttl_s >= 0.001),
        boot_id             TEXT,
        pid                 INTEGER CHECK (pid IS NULL OR (pid > 0 AND pid <= 4194304)),
        start_time_ticks    INTEGER CHECK (start_time_ticks IS NULL OR start_time_ticks >= 0),
        cgroup_path         TEXT,
        armed_at_ns         INTEGER NOT NULL CHECK (armed_at_ns >= created_at_ns),
        last_renewed_at_ns  INTEGER CHECK (
                                last_renewed_at_ns IS NULL OR last_renewed_at_ns >= armed_at_ns),
        revision            INTEGER NOT NULL CHECK (revision >= 0),
        CHECK ((boot_id IS NULL) = (pid IS NULL)
               AND (pid IS NULL) = (start_time_ticks IS NULL)
               AND (pid IS NULL) = (cgroup_path IS NULL))
    ) STRICT
    """,
)

#: The ``reservations`` table exactly as schema v3 released it. Never edit:
#: v4 changes it in its own migration step, after ``_v2_to_v3`` ran.
_V3_RESERVATIONS = """
    CREATE TABLE reservations (
        reservation_id  TEXT    PRIMARY KEY NOT NULL,
        pool_id         TEXT    NOT NULL,
        bytes           INTEGER NOT NULL CHECK (bytes > 0),
        owner           TEXT    NOT NULL,
        label           TEXT,
        boot_id         TEXT    NOT NULL,
        ttl_s           REAL    NOT NULL CHECK (ttl_s >= 0.001),
        created_at_ns   INTEGER NOT NULL CHECK (created_at_ns >= 0),
        renewed_at_ns   INTEGER NOT NULL CHECK (renewed_at_ns >= created_at_ns),
        expires_at_ns   INTEGER NOT NULL CHECK (expires_at_ns > renewed_at_ns),
        revision        INTEGER NOT NULL CHECK (revision >= 0)
    ) STRICT
    """

#: Schema v3 exactly as released (v2 + reservations). Never edit.
_V3_STATEMENTS: tuple[str, ...] = (*_V2_STATEMENTS, _V3_RESERVATIONS)

#: The ``reservations`` table exactly as schema v4 released it (adds ``target_*``). Never edit.
_V4_RESERVATIONS = """
    CREATE TABLE reservations (
        reservation_id  TEXT    PRIMARY KEY NOT NULL,
        pool_id         TEXT    NOT NULL,
        bytes           INTEGER NOT NULL CHECK (bytes > 0),
        owner           TEXT    NOT NULL,
        label           TEXT,
        boot_id         TEXT    NOT NULL,
        ttl_s           REAL    NOT NULL CHECK (ttl_s >= 0.001),
        created_at_ns   INTEGER NOT NULL CHECK (created_at_ns >= 0),
        renewed_at_ns   INTEGER NOT NULL CHECK (renewed_at_ns >= created_at_ns),
        expires_at_ns   INTEGER NOT NULL CHECK (expires_at_ns > renewed_at_ns),
        revision        INTEGER NOT NULL CHECK (revision >= 0),
        target_cgroup   TEXT,
        target_inode    INTEGER CHECK (target_inode IS NULL OR target_inode > 0),
        target_pid      INTEGER CHECK (
                            target_pid IS NULL OR (target_pid > 0 AND target_pid <= 4194304)),
        target_start    INTEGER CHECK (target_start IS NULL OR target_start >= 0),
        CHECK ((target_cgroup IS NULL) = (target_inode IS NULL)
               AND (target_pid IS NULL) = (target_start IS NULL)
               AND (target_cgroup IS NULL OR target_pid IS NULL))
    ) STRICT
    """

#: Schema v4 exactly as released (v3 + reservation targets). Never edit.
_V4_STATEMENTS: tuple[str, ...] = (*_V2_STATEMENTS, _V4_RESERVATIONS)

_V5_START_TIMES = """
    CREATE TABLE start_times (
        spec_name   TEXT    NOT NULL,
        seq         INTEGER NOT NULL CHECK (seq >= 0),
        elapsed_ns  INTEGER NOT NULL CHECK (elapsed_ns >= 0),
        PRIMARY KEY (spec_name, seq)
    ) STRICT
    """
"""The ``start_times`` table exactly as schema v5 released it. Never edit."""

_V5_STATEMENTS: tuple[str, ...] = (*_V4_STATEMENTS, _V5_START_TIMES)
"""Schema v5 exactly as released (v4 + times of successful starts). Never edit."""

_V6_CACHE_USE = """
    CREATE TABLE cache_use (
        spec_name           TEXT    PRIMARY KEY NOT NULL,
        reserved_bytes      INTEGER NOT NULL CHECK (reserved_bytes > 0),
        conversation_bytes  INTEGER NOT NULL CHECK (conversation_bytes > 0),
        peak_bytes          INTEGER NOT NULL CHECK (
                                peak_bytes >= 0 AND peak_bytes <= reserved_bytes),
        watched_ns          INTEGER NOT NULL CHECK (watched_ns >= 0),
        busy_readings       INTEGER NOT NULL CHECK (busy_readings >= 0)
    ) STRICT
    """
"""The ``cache_use`` table exactly as schema v6 released it. Never edit."""

_V6_STATEMENTS: tuple[str, ...] = (*_V5_STATEMENTS, _V6_CACHE_USE)
"""Schema v6 exactly as released (v5 + use of the KV cache). Never edit."""

_V7_RESERVATIONS = """
    CREATE TABLE reservations (
        reservation_id  TEXT    PRIMARY KEY NOT NULL,
        pool_id         TEXT    NOT NULL,
        bytes           INTEGER NOT NULL CHECK (bytes > 0),
        owner           TEXT    NOT NULL,
        label           TEXT,
        boot_id         TEXT    NOT NULL,
        ttl_s           REAL    NOT NULL CHECK (ttl_s >= 0.001),
        created_at_ns   INTEGER NOT NULL CHECK (created_at_ns >= 0),
        renewed_at_ns   INTEGER NOT NULL CHECK (renewed_at_ns >= created_at_ns),
        expires_at_ns   INTEGER NOT NULL CHECK (expires_at_ns > renewed_at_ns),
        revision        INTEGER NOT NULL CHECK (revision >= 0),
        target_cgroup   TEXT,
        target_inode    INTEGER CHECK (target_inode IS NULL OR target_inode > 0),
        target_pid      INTEGER CHECK (
                            target_pid IS NULL OR (target_pid > 0 AND target_pid <= 4194304)),
        target_start    INTEGER CHECK (target_start IS NULL OR target_start >= 0),
        identity        TEXT,
        CHECK ((target_cgroup IS NULL) = (target_inode IS NULL)
               AND (target_pid IS NULL) = (target_start IS NULL)
               AND (target_cgroup IS NULL OR target_pid IS NULL))
    ) STRICT
    """
"""The ``reservations`` table exactly as schema v7 released it (adds ``identity``). Never edit."""

_V7_STATEMENTS: tuple[str, ...] = (
    *_V2_STATEMENTS,
    _V7_RESERVATIONS,
    _V5_START_TIMES,
    _V6_CACHE_USE,
)
"""Schema v7 exactly as released (v6 + identity of a reservation's owner). Never edit."""

_V8_CACHE_USE = """
    CREATE TABLE cache_use (
        spec_name           TEXT    NOT NULL,
        launch              TEXT    NOT NULL CHECK (length(launch) = 64),
        reserved_bytes      INTEGER NOT NULL CHECK (reserved_bytes > 0),
        conversation_bytes  INTEGER NOT NULL CHECK (conversation_bytes > 0),
        peak_bytes          INTEGER NOT NULL CHECK (
                                peak_bytes >= 0 AND peak_bytes <= reserved_bytes),
        watched_ns          INTEGER NOT NULL CHECK (watched_ns >= 0),
        busy_readings       INTEGER NOT NULL CHECK (busy_readings >= 0),
        PRIMARY KEY (spec_name, launch)
    ) STRICT
    """
"""The ``cache_use`` table exactly as schema v8 released it (one row per launch). Never edit."""

_V8_WORKLOAD_LAUNCHES = """
    CREATE TABLE workload_launches (
        workload_id  TEXT    PRIMARY KEY NOT NULL
                             REFERENCES workloads (workload_id) ON DELETE CASCADE,
        launch       TEXT    NOT NULL CHECK (length(launch) = 64)
    ) STRICT
    """
"""The ``workload_launches`` table exactly as schema v8 released it. Never edit."""

_V8_STATEMENTS: tuple[str, ...] = (
    *_V2_STATEMENTS,
    _V7_RESERVATIONS,
    _V5_START_TIMES,
    _V8_CACHE_USE,
    _V8_WORKLOAD_LAUNCHES,
)
"""Schema v8 exactly as released (v7 + the launch a figure belongs to). Never edit."""

_V9_SCOPE_BREACHES = """
    CREATE TABLE scope_breaches (
        workload_id  TEXT    PRIMARY KEY NOT NULL
                             REFERENCES workloads (workload_id) ON DELETE CASCADE,
        boot_id      TEXT    NOT NULL,
        scope        TEXT    NOT NULL
    ) STRICT
    """
"""The ``scope_breaches`` table exactly as schema v9 released it. Never edit."""

_V9_STATEMENTS: tuple[str, ...] = (*_V8_STATEMENTS, _V9_SCOPE_BREACHES)
"""Schema v9 exactly as released (v8 + scopes that a process escaped from). Never edit."""

#: The exact schema statements of every version this build can read or produce.
SCHEMA_SNAPSHOTS: Mapping[int, tuple[str, ...]] = {
    1: _V1_STATEMENTS,
    2: _V2_STATEMENTS,
    3: _V3_STATEMENTS,
    4: _V4_STATEMENTS,
    5: _V5_STATEMENTS,
    6: _V6_STATEMENTS,
    7: _V7_STATEMENTS,
    8: _V8_STATEMENTS,
    SCHEMA_VERSION: SCHEMA_STATEMENTS,
}


def snapshot_schema(version: int) -> frozenset[SchemaRow]:
    """``sqlite_schema`` rows a store of ``version`` must have exactly."""
    try:
        statements = SCHEMA_SNAPSHOTS[version]
    except KeyError:
        raise StateStoreSchemaMismatch(f"no schema snapshot for version {version}") from None
    conn = sqlite3.connect(":memory:")
    try:
        for stmt in statements:
            conn.execute(stmt)
        return schema_rows(conn)
    finally:
        conn.close()


# -- migration steps -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Migration:
    from_version: int
    to_version: int
    description: str
    apply: Callable[[sqlite3.Connection], None]
    """Runs inside the migration transaction with foreign keys disabled."""

    def __post_init__(self) -> None:
        if self.to_version != self.from_version + 1:
            raise ValueError("migrations are forward-only, one version at a time")


def _v1_to_v2(conn: sqlite3.Connection) -> None:
    """v1 -> v2: workload owners, mandatory armed leases, lease revisions, tighter checks.

    * ``workloads.owner`` comes from the workload's lease; lease-less (never
      admitted or finished) workloads get :data:`LEGACY_OWNER`.
    * A v1 lease without ``armed_at_ns`` is armed at its creation instant (v2
      leases exist only once admitted, i.e. after any eviction was verified).
    * ``revision`` starts at 0.
    * Rows that violate a tightened v2 check (PID range, TTL >= 1 ms, a
      cgroup path must accompany a process) abort the whole migration.
    """
    for table in ("leases", "workload_charges", "workloads"):
        conn.execute(f"ALTER TABLE {table} RENAME TO v1_{table}")
    for stmt in _V2_STATEMENTS:
        conn.execute(stmt)
    conn.execute(
        "INSERT INTO workloads (workload_id, spec_name, owner, state, created_at_ns,"
        " updated_at_ns)"
        " SELECT w.workload_id, w.spec_name, COALESCE(l.owner, ?), w.state, w.created_at_ns,"
        " w.updated_at_ns FROM v1_workloads AS w"
        " LEFT JOIN v1_leases AS l ON l.workload_id = w.workload_id",
        (LEGACY_OWNER,),
    )
    conn.execute(
        "INSERT INTO workload_charges (workload_id, domain_id, charge_bytes)"
        " SELECT workload_id, domain_id, charge_bytes FROM v1_workload_charges"
    )
    conn.execute(
        "INSERT INTO leases (lease_id, workload_id, owner, created_at_ns, ttl_s, idle_ttl_s,"
        " boot_id, pid, start_time_ticks, cgroup_path, armed_at_ns, last_renewed_at_ns,"
        " revision)"
        " SELECT lease_id, workload_id, owner, created_at_ns, ttl_s, idle_ttl_s, boot_id, pid,"
        " start_time_ticks, cgroup_path, COALESCE(armed_at_ns, created_at_ns),"
        " CASE WHEN last_renewed_at_ns IS NULL THEN NULL"
        " ELSE MAX(last_renewed_at_ns, COALESCE(armed_at_ns, created_at_ns)) END,"
        " 0 FROM v1_leases"
    )
    for table in ("v1_leases", "v1_workload_charges", "v1_workloads"):
        conn.execute(f"DROP TABLE {table}")


def _v2_to_v3(conn: sqlite3.Connection) -> None:
    """v2 -> v3: add the (empty) ``reservations`` table; existing rows are untouched.

    Uses the frozen v3 DDL, never the live schema, so later versions cannot
    change what this step produces.
    """
    conn.execute(_V3_RESERVATIONS)


def _v3_to_v4(conn: sqlite3.Connection) -> None:
    """v3 -> v4: reservations may name a target; existing ones stay unattributed."""
    columns = (
        "reservation_id, pool_id, bytes, owner, label, boot_id, ttl_s, created_at_ns,"
        " renewed_at_ns, expires_at_ns, revision"
    )
    conn.execute("ALTER TABLE reservations RENAME TO v3_reservations")
    conn.execute(_V4_RESERVATIONS)
    conn.execute(
        f"INSERT INTO reservations ({columns}) SELECT {columns} FROM v3_reservations"  # noqa: S608
    )
    conn.execute("DROP TABLE v3_reservations")


def _v4_to_v5(conn: sqlite3.Connection) -> None:
    """v4 -> v5: add the (empty) ``start_times`` table; existing rows are untouched."""
    conn.execute(_V5_START_TIMES)


def _v5_to_v6(conn: sqlite3.Connection) -> None:
    """v5 -> v6: add the (empty) ``cache_use`` table; existing rows are untouched."""
    conn.execute(_V6_CACHE_USE)


def _v6_to_v7(conn: sqlite3.Connection) -> None:
    """v6 -> v7: a reservation may say who it is for; existing ones do not."""
    conn.execute("ALTER TABLE reservations RENAME TO v6_reservations")
    conn.execute(_V7_RESERVATIONS)
    conn.execute("INSERT INTO reservations SELECT *, NULL FROM v6_reservations")
    conn.execute("DROP TABLE v6_reservations")


def _v7_to_v8(conn: sqlite3.Connection) -> None:
    """v7 -> v8: what was seen of a KV cache belongs to one launch configuration.

    The older rows name only the profile. Which options its command had when they were read
    is not known, so they are dropped and the cache is watched anew. A workload from before
    has no launch either: nothing is kept of it until it is started again.
    """
    conn.execute("DROP TABLE cache_use")
    conn.execute(_V8_CACHE_USE)
    conn.execute(_V8_WORKLOAD_LAUNCHES)


def _v8_to_v9(conn: sqlite3.Connection) -> None:
    """v8 -> v9: add the (empty) ``scope_breaches`` table; existing rows are untouched."""
    conn.execute(_V9_SCOPE_BREACHES)


#: Every known step, in order. Append only.
MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, 2, "owners on workloads, armed leases with revisions", _v1_to_v2),
    Migration(2, 3, "memory reservations", _v2_to_v3),
    Migration(3, 4, "reservation attribution targets", _v3_to_v4),
    Migration(4, 5, "times of successful starts", _v4_to_v5),
    Migration(5, 6, "use of the KV cache", _v5_to_v6),
    Migration(6, 7, "identity of reservation owners", _v6_to_v7),
    Migration(7, 8, "launch configuration of the KV cache figures", _v7_to_v8),
    Migration(8, 9, "scopes that a process escaped from", _v8_to_v9),
)


# -- runner -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MigrationReport:
    path: Path
    from_version: int
    to_version: int
    applied: tuple[str, ...]

    @property
    def migrated(self) -> bool:
        return bool(self.applied)


def _plan(current: int, target: int, migrations: Sequence[Migration]) -> tuple[Migration, ...]:
    by_source = {m.from_version: m for m in migrations}
    if len(by_source) != len(migrations):
        raise StateStoreSchemaMismatch("duplicate migration steps")
    steps: list[Migration] = []
    version = current
    while version < target:
        step = by_source.get(version)
        if step is None:
            raise StateStoreSchemaMismatch(
                f"no migration path from schema version {version} to {target}"
            )
        steps.append(step)
        version = step.to_version
    return tuple(steps)


def _scalar(conn: sqlite3.Connection, sql: str) -> object:
    row = conn.execute(sql).fetchone()
    return None if row is None else row[0]


def _integrity(conn: sqlite3.Connection, path: Path) -> None:
    check = [row[0] for row in conn.execute("PRAGMA quick_check").fetchall()]
    if check != ["ok"]:
        raise StateStoreCorrupt(f"{path} failed integrity check: {check[:5]}")
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk:
        raise StateStoreCorrupt(f"{path} has foreign key violations: {fk[:5]}")


def migrate(
    path: Path,
    *,
    target: int = SCHEMA_VERSION,
    migrations: Sequence[Migration] = MIGRATIONS,
) -> MigrationReport:
    """Bring the store at ``path`` up to ``target`` atomically, or refuse.

    A store already at ``target`` is left untouched (no write transaction).
    """
    identity = check_db_file(path)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            f"{path.absolute().as_uri()}?mode=rw", uri=True, isolation_level=None
        )
        require_identity(path, identity)
        conn.execute("PRAGMA busy_timeout = 5000")
        return _run(conn, path, target, migrations)
    except sqlite3.Error as exc:
        raise classify_sqlite_error(exc, f"migrating {path}") from exc
    except OverflowError as exc:  # pragma: no cover - defensive
        raise StateStoreCorrupt(f"migrating {path}: value out of range") from exc
    finally:
        if conn is not None:
            conn.close()


def _run(
    conn: sqlite3.Connection, path: Path, target: int, migrations: Sequence[Migration]
) -> MigrationReport:
    app_id = _scalar(conn, "PRAGMA application_id")
    if app_id != APPLICATION_ID:
        raise StateStoreSchemaMismatch(
            f"{path} is not a ballastd state store (application_id={app_id!r})"
        )
    version = _scalar(conn, "PRAGMA user_version")
    if not isinstance(version, int) or version < 1:
        raise StateStoreSchemaMismatch(f"{path} has no initialised schema (version {version!r})")
    if version > target or target > SCHEMA_VERSION:
        raise StateStoreSchemaMismatch(
            f"{path} has schema version {version}; this build supports up to {SCHEMA_VERSION}"
        )
    if version == target:
        return MigrationReport(path, version, version, ())
    steps = _plan(version, target, migrations)

    conn.execute("PRAGMA foreign_keys = OFF")  # only effective outside a transaction
    mode = _scalar(conn, "PRAGMA journal_mode = WAL")
    if mode != "wal":
        raise StateStoreUnavailable(f"could not enable WAL mode (got {mode!r})")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _scalar(conn, "PRAGMA user_version") != version:
            raise StateStoreError(f"{path} changed version concurrently")
        _integrity(conn, path)
        for step in steps:
            if schema_rows(conn) != snapshot_schema(step.from_version):
                raise StateStoreCorrupt(
                    f"{path} schema differs from schema v{step.from_version}; refusing to migrate"
                )
            step.apply(conn)
            conn.execute(f"PRAGMA user_version = {int(step.to_version)}")
            if step.to_version in SCHEMA_SNAPSHOTS and schema_rows(conn) != snapshot_schema(
                step.to_version
            ):
                raise StateStoreCorrupt(
                    f"migration {step.from_version}->{step.to_version} produced a wrong schema"
                )
        _integrity(conn, path)
        if target == SCHEMA_VERSION:
            # Full row-level and lifecycle validation of the result, before COMMIT.
            validate_contents(conn, path)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return MigrationReport(path, version, target, tuple(s.description for s in steps))


def open_store(path: Path) -> tuple[StateStore, MigrationReport]:
    """Migrate (if needed) and open the store with full fail-closed validation."""
    report = migrate(path)
    return StateStore.open(path), report
