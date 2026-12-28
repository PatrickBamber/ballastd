from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from ballastd import __version__
from ballastd.cli import _invoked_cli_name, main
from ballastd.config import load_config
from ballastd.drivers.fake import FakeDriver
from ballastd.drivers.protocol import Driver, ExitStatus
from ballastd.errors import DriverError, ProbeError
from ballastd.lease import Lease
from ballastd.lifecycle import WorkloadState
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import (
    CgroupProbe,
    GpuMemory,
    GpuMemoryProbe,
    MemInfo,
    MemInfoProbe,
    PressureProbe,
    RefaultProbe,
    WorkloadUsageProbe,
)
from ballastd.store import DB_FILENAME, StateStore, WorkloadRecord
from ballastd.workload import LaunchSpec

GIB = 2**30

CONFIG = """
state_dir = "state"

[api]
port = 7433

[topology]
pools = [{ id = "unified", kind = "unified", capacity_bytes = "128GiB", floor_bytes = "4GiB" }]
domains = [
  { id = "host", kind = "host", pool = "unified" },
  { id = "gpu0", kind = "device", pool = "unified" },
]

[[workloads]]
name = "llama-70b"
launch = { argv = ["/usr/bin/llama-server", "--port", "8081"] }
charges = { gpu0 = "48GiB", host = "4GiB" }
idle_ttl_s = 600
"""


class TestFakes:
    def test_fake_driver_satisfies_protocol(self) -> None:
        driver = FakeDriver()
        assert isinstance(driver, Driver)
        ident = driver.launch("w1", LaunchSpec(argv=("/bin/true",)))
        assert ident.cgroup_path == "/ballast.slice/w1.scope"
        assert driver.is_alive(ident)
        driver.request_stop(ident)
        assert driver.is_alive(ident)
        driver.finish(ident)
        assert not driver.is_alive(ident)
        assert driver.exit_status(ident) == ExitStatus(signal=15)

    def test_fake_driver_pids_are_distinct_processes(self) -> None:
        driver = FakeDriver()
        a = driver.launch("a", LaunchSpec(argv=("a",)))
        b = driver.launch("b", LaunchSpec(argv=("b",)))
        assert not a.same_process(b)

    def test_fake_probe_satisfies_every_probe_protocol(self) -> None:
        probe = FakeProbe()
        for proto in (
            MemInfoProbe,
            PressureProbe,
            RefaultProbe,
            GpuMemoryProbe,
            WorkloadUsageProbe,
            CgroupProbe,
        ):
            assert isinstance(probe, proto)
        assert probe.read_meminfo().mem_total == 64 * GIB

    def test_exit_status_exactly_one(self) -> None:
        with pytest.raises(ValidationError):
            ExitStatus()
        with pytest.raises(ValidationError):
            ExitStatus(returncode=0, signal=9)

    @pytest.mark.parametrize(
        "kw",
        [
            {"mem_total": 1, "mem_available": 2, "swap_total": 0, "swap_free": 0},
            {"mem_total": 1, "mem_available": 1, "swap_total": 0, "swap_free": 1},
        ],
    )
    def test_meminfo_bounds(self, kw: dict[str, int]) -> None:
        with pytest.raises(ValidationError):
            MemInfo.model_validate(kw)

    def test_release_verification_is_cgroup_scoped(self) -> None:
        # Gemini P0 #1: orphaned worker children keep the workload's memory alive.
        driver = FakeDriver()
        ident = driver.launch("w1", LaunchSpec(argv=("vllm",)))
        driver.set_children(ident, 2)
        driver.finish(ident)
        assert not driver.is_alive(ident)
        assert not driver.is_drained(ident)
        driver.set_children(ident, 0)
        assert driver.is_drained(ident)

    def test_fake_driver_rejects_unknown_process(self) -> None:
        driver = FakeDriver()
        ghost = driver.launch("w1", LaunchSpec(argv=("a",))).model_copy(update={"pid": 4})
        with pytest.raises(DriverError):
            driver.kill(ghost)
        with pytest.raises(DriverError):
            driver.is_drained(ghost)

    def test_workload_usage_probe(self) -> None:
        probe = FakeProbe(
            workload_usage={"w1": {"gpu0": GIB}},
            populated={"/ballast.slice/w1.scope": True},
        )
        usage = probe.read_workload_usage("w1", "/ballast.slice/w1.scope")
        assert usage.usage == {"gpu0": GIB}
        assert usage.populated
        with pytest.raises(ProbeError):
            probe.read_workload_usage("w2", "/ballast.slice/w2.scope")

    @pytest.mark.parametrize("kw", [{"returncode": -9}, {"returncode": 256}])
    def test_exit_code_bounds(self, kw: dict[str, int]) -> None:
        with pytest.raises(ValidationError):
            ExitStatus.model_validate(kw)

    def test_nvml_reserved_vram_and_gtt_overcommit(self) -> None:
        # Gemini #9: reserved VRAM is unavailable; transient GTT overcommit is tolerated.
        gpu = GpuMemory.model_validate(
            {
                "vendor": "amd",
                "index": 0,
                "vram_total": 100,
                "vram_used": 50,
                "vram_reserved": 10,
                "gtt_total": 10,
                "gtt_used": 12,
            }
        )
        assert gpu.vram_available == 40
        with pytest.raises(ValidationError):
            GpuMemory.model_validate(
                {
                    "vendor": "nvidia",
                    "index": 0,
                    "vram_total": 100,
                    "vram_used": 95,
                    "vram_reserved": 10,
                }
            )

    def test_gtt_is_amd_only(self) -> None:
        with pytest.raises(ValidationError):
            GpuMemory.model_validate(
                {
                    "vendor": "nvidia",
                    "index": 0,
                    "vram_total": 2,
                    "vram_used": 1,
                    "gtt_total": 2,
                    "gtt_used": 1,
                }
            )


class TestCli:
    def test_version(self) -> None:
        result = CliRunner().invoke(main, ["--version"])
        assert result.exit_code == 0
        assert __version__ in result.output

    def test_version_names_the_invoked_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sys.argv", ["ballastd"])
        assert _invoked_cli_name() == "ballastd"
        monkeypatch.setattr("sys.argv", ["ballast"])
        assert _invoked_cli_name() == "ballast"

    def test_config_check_ok(self, tmp_path: Path) -> None:
        cfg = tmp_path / "ballastd.toml"
        cfg.write_text(CONFIG)
        result = CliRunner().invoke(main, ["config", "check", str(cfg)])
        assert result.exit_code == 0, result.output
        assert "1 pool(s) (unified)" in result.output

    def test_config_check_rejects_unknown_field(self, tmp_path: Path) -> None:
        cfg = tmp_path / "ballastd.toml"
        cfg.write_text(CONFIG.replace("idle_ttl_s = 600", "idle_ttl_s = 600\ndryRun = true"))
        result = CliRunner().invoke(main, ["config", "check", str(cfg)])
        assert result.exit_code == 2
        assert "dryRun" in result.output

    def test_config_check_rejects_unknown_domain(self, tmp_path: Path) -> None:
        cfg = tmp_path / "ballastd.toml"
        cfg.write_text(CONFIG.replace('gpu0 = "48GiB"', 'gpu1 = "48GiB"'))
        result = CliRunner().invoke(main, ["config", "check", str(cfg)])
        assert result.exit_code == 2

    @pytest.mark.parametrize("content", [b"\xff\xfe\x00", b"state_dir = ["])
    def test_config_check_unreadable_files_exit_cleanly(
        self, tmp_path: Path, content: bytes
    ) -> None:
        # Gemini #6: non-UTF-8 and malformed TOML are reported, not tracebacks.
        cfg = tmp_path / "ballastd.toml"
        cfg.write_bytes(content)
        result = CliRunner().invoke(main, ["config", "check", str(cfg)])
        assert result.exit_code == 2
        assert "config_error" in result.output
        assert result.exception is None or isinstance(result.exception, SystemExit)

    def test_config_check_missing_file(self, tmp_path: Path) -> None:
        result = CliRunner().invoke(main, ["config", "check", str(tmp_path / "nope.toml")])
        assert result.exit_code == 2
        assert "config_error" in result.output

    def test_relative_state_dir_resolves_against_config_file(self, tmp_path: Path) -> None:
        cfg = tmp_path / "etc" / "ballastd.toml"
        cfg.parent.mkdir()
        cfg.write_text(CONFIG)
        assert load_config(cfg).state_dir == str((tmp_path / "etc" / "state").resolve())

    def test_state_check_missing(self, tmp_path: Path) -> None:
        result = CliRunner().invoke(main, ["state", "check", str(tmp_path / DB_FILENAME)])
        assert result.exit_code == 2
        assert "state_store_missing" in result.output

    def test_state_check_validates_leases_and_does_not_write(self, tmp_path: Path) -> None:
        # Gemini P0 #3: corrupt lease rows are found, and the check is read-only.
        db = tmp_path / DB_FILENAME
        with StateStore.create(db) as s:
            s.insert_workload(
                WorkloadRecord(
                    workload_id="w1",
                    spec_name="x",
                    owner="a",
                    state=WorkloadState.PENDING,
                    charges={"gpu0": 1},
                    created_at_ns=1,
                    updated_at_ns=1,
                )
            )
            s.reserve_workload(
                "w1",
                Lease(lease_id="l1", workload_id="w1", owner="a", created_at_ns=1, armed_at_ns=1),
                now_ns=1,
            )
        conn = sqlite3.connect(db)
        conn.execute("UPDATE leases SET owner = 'INVALID OWNER!!'")
        conn.commit()
        conn.close()
        before = db.read_bytes()
        result = CliRunner().invoke(main, ["state", "check", str(db)])
        assert result.exit_code == 2
        assert "state_store_corrupt" in result.output
        assert db.read_bytes() == before

    def test_state_check_fails_closed(self, tmp_path: Path) -> None:
        db = tmp_path / DB_FILENAME
        db.write_bytes(b"garbage")
        result = CliRunner().invoke(main, ["state", "check", str(db)])
        assert result.exit_code == 2
        assert "state_store_corrupt" in result.output

    def test_state_check_ok(self, tmp_path: Path) -> None:
        db = tmp_path / DB_FILENAME
        StateStore.create(db).close()
        result = CliRunner().invoke(main, ["state", "check", str(db)])
        assert result.exit_code == 0, result.output
        assert "schema version 9" in result.output
