"""SQLite WAL state store: atomicity and fail-closed opening."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from ballastd.errors import (
    InvalidTransition,
    StateStoreCorrupt,
    StateStoreError,
    StateStoreExists,
    StateStoreMissing,
    StateStoreSchemaMismatch,
)
from ballastd.lease import Lease, ProcessIdentity, arm, bind
from ballastd.lifecycle import WorkloadState
from ballastd.store import DB_FILENAME, SCHEMA_VERSION, StateStore, WorkloadRecord

GIB = 2**30


def _record(wid: str = "w1", state: WorkloadState = WorkloadState.PENDING) -> WorkloadRecord:
    return WorkloadRecord(
        workload_id=wid,
        spec_name="llama",
        state=state,
        charges={"gpu0": 40 * GIB, "host": 4 * GIB},
        created_at_ns=1,
        updated_at_ns=1,
    )


def _populated(tmp_path: Path) -> Path:
    path = tmp_path / DB_FILENAME
    with StateStore.create(path) as s:
        for i in range(50):
            s.insert_workload(_record(f"w{i}"))
    return path


class TestHappyPath:
    def test_create_uses_wal_and_records_version(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            assert s.journal_mode == "wal"
            assert s.schema_version == SCHEMA_VERSION

    def test_roundtrip_workload_and_lease(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        lease = arm(
            bind(
                Lease(
                    lease_id="l1",
                    workload_id="w1",
                    owner="agent-a",
                    created_at_ns=5,
                    ttl_s=60.0,
                    idle_ttl_s=None,
                ),
                ProcessIdentity(boot_id="b", pid=10, start_time_ticks=3, cgroup_path="/x"),
            ),
            eviction_verified_at_ns=7,
        )
        with StateStore.create(path) as s:
            s.insert_workload(_record())
            s.put_lease(lease)
        with StateStore.open(path) as s:
            assert s.get_workload("w1") == _record()
            assert s.get_lease("l1") == lease
            assert s.delete_lease("l1")
            assert s.get_lease("l1") is None

    def test_transition_is_validated_and_persisted(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        with StateStore.create(path) as s:
            s.insert_workload(_record())
            s.transition_workload("w1", WorkloadState.EVICTING, now_ns=10)
            with pytest.raises(InvalidTransition):
                s.transition_workload("w1", WorkloadState.RUNNING, now_ns=11)
        with StateStore.open(path) as s:
            rec = s.get_workload("w1")
            assert rec is not None
            assert rec.state is WorkloadState.EVICTING
            assert rec.updated_at_ns == 10

    def test_transaction_rolls_back_atomically(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME

        def insert_two_then_fail(s: StateStore) -> None:
            with s.transaction():
                s.insert_workload(_record("a"))
                s.insert_workload(_record("b"))
                raise RuntimeError("boom")

        with StateStore.create(path) as s:
            with pytest.raises(RuntimeError, match="boom"):
                insert_two_then_fail(s)
            assert s.list_workloads() == ()

    def test_lease_owner_cannot_be_overwritten(self, tmp_path: Path) -> None:
        with StateStore.create(tmp_path / DB_FILENAME) as s:
            s.insert_workload(_record())
            base = Lease(lease_id="l1", workload_id="w1", owner="agent-a", created_at_ns=1)
            s.put_lease(base)
            hijack = Lease(lease_id="l1", workload_id="w1", owner="agent-b", created_at_ns=1)
            with pytest.raises(StateStoreError):
                s.put_lease(hijack)
            assert s.get_lease("l1") == base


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
        assert path.read_bytes() == data[:cut]  # never repaired or recreated

    def test_corrupted_pages(self, tmp_path: Path) -> None:
        path = _populated(tmp_path)
        data = bytearray(path.read_bytes())
        page_size = int.from_bytes(data[16:18], "big")
        for i in range(page_size, len(data)):  # scribble over everything after page 1
            data[i] = 0xA5
        path.write_bytes(bytes(data))
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path)

    def test_unknown_schema_version(self, tmp_path: Path) -> None:
        path = _populated(tmp_path)
        conn = sqlite3.connect(path)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        conn.commit()
        conn.close()
        with pytest.raises(StateStoreSchemaMismatch, match="schema version"):
            StateStore.open(path)

    def test_foreign_sqlite_database(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE something (x INTEGER)")
        conn.commit()
        conn.close()
        with pytest.raises(StateStoreSchemaMismatch, match="not a ballastd"):
            StateStore.open(path)

    def test_missing_table(self, tmp_path: Path) -> None:
        path = _populated(tmp_path)
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE leases")
        conn.commit()
        conn.close()
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path)

    def test_invalid_row_is_corruption(self, tmp_path: Path) -> None:
        path = _populated(tmp_path)
        conn = sqlite3.connect(path)
        conn.execute("UPDATE workloads SET spec_name = 'NOT VALID' WHERE workload_id = 'w0'")
        conn.commit()
        conn.close()
        with StateStore.open(path) as s, pytest.raises(StateStoreCorrupt):
            s.get_workload("w0")

    def test_directory_instead_of_file(self, tmp_path: Path) -> None:
        path = tmp_path / DB_FILENAME
        path.mkdir()
        with pytest.raises(StateStoreCorrupt):
            StateStore.open(path)
