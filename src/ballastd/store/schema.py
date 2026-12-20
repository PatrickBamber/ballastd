"""SQLite schema for ``ballastd.db`` (schema version 1).

Bump :data:`SCHEMA_VERSION` for any change and add an explicit migration; an
unknown version is never opened.
"""

from __future__ import annotations

from ballastd.lifecycle import WorkloadState

__all__ = [
    "APPLICATION_ID",
    "DB_FILENAME",
    "EXPECTED_TABLES",
    "SCHEMA_STATEMENTS",
    "SCHEMA_VERSION",
]

DB_FILENAME = "ballastd.db"

#: ``PRAGMA application_id``: ASCII "BLST". Distinguishes our files from other SQLite DBs.
APPLICATION_ID = 0x424C5354

SCHEMA_VERSION = 1

_STATES = ", ".join(f"'{s.value}'" for s in WorkloadState)

SCHEMA_STATEMENTS: tuple[str, ...] = (
    f"""
    CREATE TABLE workloads (
        workload_id   TEXT    PRIMARY KEY NOT NULL,
        spec_name     TEXT    NOT NULL,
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

EXPECTED_TABLES: frozenset[str] = frozenset({"workloads", "workload_charges", "leases"})
