from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from ballastd import __version__
from ballastd.cli import main
from ballastd.drivers.fake import FakeDriver
from ballastd.drivers.protocol import Driver, ExitStatus
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import (
    DmemProbe,
    GpuMemory,
    GpuMemoryProbe,
    MemInfo,
    MemInfoProbe,
    PressureProbe,
    RefaultProbe,
)
from ballastd.store import DB_FILENAME, StateStore
from ballastd.workload import LaunchSpec

GIB = 2**30

CONFIG = """
state_dir = "state"

[api]
port = 7433

[topology]
pools = [{ id = "unified", kind = "unified", capacity_bytes = "128GiB" }]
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
        ident = driver.launch(LaunchSpec(argv=("/bin/true",)))
        assert driver.is_alive(ident)
        driver.request_stop(ident)
        assert driver.is_alive(ident)
        driver.finish(ident)
        assert not driver.is_alive(ident)
        assert driver.exit_status(ident) == ExitStatus(signal=15)

    def test_fake_driver_pids_are_distinct_processes(self) -> None:
        driver = FakeDriver()
        a = driver.launch(LaunchSpec(argv=("a",)))
        b = driver.launch(LaunchSpec(argv=("b",)))
        assert not a.same_process(b)

    def test_fake_probe_satisfies_every_probe_protocol(self) -> None:
        probe = FakeProbe()
        for proto in (MemInfoProbe, PressureProbe, RefaultProbe, GpuMemoryProbe, DmemProbe):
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
        assert "schema version 1" in result.output
