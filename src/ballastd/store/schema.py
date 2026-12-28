"""SQLite schema for ``ballastd.db`` (schema version 9).

Bump :data:`SCHEMA_VERSION` for any change and add an explicit migration; an
unknown version is never opened. On open, the stored schema must match these
statements exactly (see :func:`reference_schema`), so a database whose
constraints were weakened is rejected.
"""

from __future__ import annotations

import sqlite3

from ballastd.lifecycle import WorkloadState

__all__ = [
    "APPLICATION_ID",
    "DB_FILENAME",
    "SCHEMA_STATEMENTS",
    "SCHEMA_VERSION",
    "SchemaRow",
    "reference_schema",
    "schema_rows",
]

DB_FILENAME = "ballastd.db"

#: ``PRAGMA application_id``: ASCII "BLST". Distinguishes our files from other SQLite DBs.
APPLICATION_ID = 0x424C5354

SCHEMA_VERSION = 9

_STATES = ", ".join(f"'{s.value}'" for s in WorkloadState)

SCHEMA_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE workloads (
        workload_id   TEXT    PRIMARY KEY NOT NULL,
        spec_name     TEXT    NOT NULL,
        owner         TEXT    NOT NULL,
        state         TEXT    NOT NULL CHECK (state IN ({_STATES})),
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
    # v3: pool-level memory reservations for work ballastd does not launch.
    # v4: ``target_*``, the cgroup or the process that uses the reservation (neither: unknown).
    """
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
    """,
    """
    CREATE TABLE start_times (
        spec_name   TEXT    NOT NULL,
        seq         INTEGER NOT NULL CHECK (seq >= 0),
        elapsed_ns  INTEGER NOT NULL CHECK (elapsed_ns >= 0),
        PRIMARY KEY (spec_name, seq)
    ) STRICT
    """,
    """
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
    """,
    """
    CREATE TABLE workload_launches (
        workload_id  TEXT    PRIMARY KEY NOT NULL
                             REFERENCES workloads (workload_id) ON DELETE CASCADE,
        launch       TEXT    NOT NULL CHECK (length(launch) = 64)
    ) STRICT
    """,
    """
    CREATE TABLE scope_breaches (
        workload_id  TEXT    PRIMARY KEY NOT NULL
                             REFERENCES workloads (workload_id) ON DELETE CASCADE,
        boot_id      TEXT    NOT NULL,
        scope        TEXT    NOT NULL
    ) STRICT
    """,
)

#: ``(type, name, tbl_name, normalised sql)`` of one ``sqlite_schema`` row.
SchemaRow = tuple[str, str, str, str | None]


def _normalise(sql: str | None) -> str | None:
    return None if sql is None else " ".join(sql.split())


def schema_rows(conn: sqlite3.Connection) -> frozenset[SchemaRow]:
    return frozenset(
        (t, n, tbl, _normalise(sql))
        for t, n, tbl, sql in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema")
    )


def reference_schema() -> frozenset[SchemaRow]:
    """The exact ``sqlite_schema`` contents a valid store must have."""
    conn = sqlite3.connect(":memory:")
    try:
        for stmt in SCHEMA_STATEMENTS:
            conn.execute(stmt)
        return schema_rows(conn)
    finally:
        conn.close()
