"""Demo driver, ledger restore hook, doctor/init/calibrate and offline CLI commands."""

from __future__ import annotations

import json
import socket
import sys
import time
import tomllib
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner

from ballastd.cli import EXIT_FAILED, EXIT_INVALID, EXIT_UNREACHABLE, main
from ballastd.config import DaemonConfig
from ballastd.doctor import CheckStatus, run_doctor
from ballastd.drivers.demo import DemoDriver, SyntheticHost, demo_cgroup, parse_demo_cgroup
from ballastd.errors import LedgerError, ProbeError
from ballastd.hostsetup import calibrate, recommend_floor, render_config
from ballastd.lease import ProcessIdentity
from ballastd.ledger import ChargeLedger
from ballastd.lifecycle import WorkloadState
from ballastd.probes import HardwareDetector, NvmlProbe
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import MemInfo
from ballastd.store import DB_FILENAME, StateStore
from ballastd.topology import Topology
from ballastd.workload import LaunchSpec
from tests.helpers import GIB, UMA

BOOT = "01234567-0123-0123-0123-0123456789ab"


def put(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


@pytest.fixture
def proc(tmp_path: Path) -> Path:
    root = tmp_path / "proc"
    put(root / "sys/kernel/random/boot_id", BOOT)
    put(
        root / "meminfo",
        "MemTotal: 67108864 kB\nMemAvailable: 50331648 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
    )
    put(
        root / "pressure/memory",
        "some avg10=0.5 avg60=0 avg300=0 total=4\nfull avg10=0 avg60=0 avg300=0 total=2\n",
    )
    put(root / "vmstat", "pgmajfault 1\nworkingset_refault_anon 2\nworkingset_refault_file 3\n")
    put(root / "self/cgroup", "0::/user.slice/test.scope\n")
    return root


def _detector(proc: Path, sys_root: Path) -> HardwareDetector:
    return HardwareDetector(
        proc, sys_root, nvidia=NvmlProbe(Mock(side_effect=FileNotFoundError), use_nvml=False)
    )


# -- ledger restore hook ---------------------------------------------------------------


def test_ledger_restore_is_gate_free_but_validated() -> None:
    ledger = ChargeLedger(UMA)
    entry = ledger.restore("w", WorkloadState.RUNNING, {"gpu0": 8 * GIB})
    assert entry.state is WorkloadState.RUNNING
    assert ledger.pool_headroom("unified").debt == 8 * GIB
    with pytest.raises(LedgerError):
        ledger.restore("x", WorkloadState.PENDING, {"gpu0": 1})
    with pytest.raises(LedgerError):
        ledger.restore("w", WorkloadState.RUNNING, {"gpu0": 1})  # duplicate
    with pytest.raises(LedgerError):
        ledger.restore("y", WorkloadState.RUNNING, {"gpu0": 10**15})  # cannot ever fit


# -- demo driver -----------------------------------------------------------------------


def test_demo_cgroup_roundtrip() -> None:
    path = demo_cgroup("model-a", 42, 1234)
    assert parse_demo_cgroup(path) == (42, 1234)
    for bad in ("/ballast/x", "/ballast-demo/x/0-1", "/ballast-demo/X/1-1", "/ballast-demo/x/1"):
        with pytest.raises(ProbeError):
            parse_demo_cgroup(bad)


@pytest.mark.linux
def test_demo_driver_real_process_lifecycle() -> None:
    driver = DemoDriver()
    spec = LaunchSpec(argv=(sys.executable, "-c", "import time; time.sleep(60)"))
    process = driver.launch("demo-w", spec)
    host = SyntheticHost(UMA, driver.is_alive)
    host.bind_boot(driver.boot_id)
    try:
        assert driver.is_alive(process)
        assert host.is_populated(process.cgroup_path)
        assert not driver.is_drained(process)
        recycled = process.model_copy(update={"start_time_ticks": process.start_time_ticks + 1})
        assert not driver.is_alive(recycled)
        driver.request_stop(recycled)  # never signals a different instance
        assert driver.is_alive(process)
        driver.request_stop(process)
        deadline = time.monotonic() + 10
        while driver.is_alive(process) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not driver.is_alive(process)
        assert driver.is_drained(process)
        assert not host.is_populated(process.cgroup_path)
        status = driver.exit_status(process)
        assert status is not None
        assert status.signal == 15
        driver.kill(process)  # no-op once gone
    finally:
        driver.kill(process)


@pytest.mark.linux
def test_demo_driver_launch_failure_is_driver_error() -> None:
    from ballastd.errors import DriverError  # noqa: PLC0415

    with pytest.raises(DriverError):
        DemoDriver().launch("w", LaunchSpec(argv=("/nonexistent/ballast-test-binary",)))


def test_synthetic_host_sweep_is_constant() -> None:
    host = SyntheticHost(UMA)
    reading = host.read({"a": None})
    assert reading.available == {"unified": UMA.pools[0].capacity_bytes}
    assert reading.usage == {"a": {}}
    assert not host.is_populated("/anything")
    other = ProcessIdentity(boot_id=BOOT, pid=1, start_time_ticks=1, cgroup_path="/x")
    assert other.pid == 1


# -- doctor ----------------------------------------------------------------------------


@pytest.mark.usefixtures("simulated_linux")
def test_doctor_reports_without_writing(proc: Path, tmp_path: Path) -> None:
    sys_root = tmp_path / "sys"
    put(sys_root / "fs/cgroup/cgroup.controllers", "memory cpu")
    (sys_root / "fs/cgroup/user.slice/test.scope").mkdir(parents=True)
    db = tmp_path / "state" / DB_FILENAME
    db.parent.mkdir(mode=0o700)
    StateStore.create(db).close()
    before = db.read_bytes()
    report = run_doctor(
        _detector(proc, sys_root),
        state_path=db,
        proc_root=proc,
        cgroup_root=sys_root / "fs/cgroup",
    )
    by_name = {c.name: c for c in report.checks}
    assert report.ok, report.to_json()
    assert by_name["psi"].status is CheckStatus.OK
    assert by_name["cgroup_v2"].status is CheckStatus.OK
    assert by_name["dmem"].status is CheckStatus.WARN
    assert by_name["cgroup_delegation"].status is CheckStatus.WARN
    assert "/ballast" in by_name["cgroup_delegation"].detail
    assert by_name["state_store"].status is CheckStatus.OK
    assert report.to_json()["hardware"]["unified_memory"] is True
    assert db.read_bytes() == before


@pytest.mark.usefixtures("simulated_linux")
def test_doctor_fails_closed(proc: Path, tmp_path: Path) -> None:
    (proc / "pressure/memory").unlink()
    db = tmp_path / DB_FILENAME
    db.write_bytes(b"garbage")
    cfg = tmp_path / "bad.toml"
    cfg.write_text("state_dir = 3\n")
    report = run_doctor(
        _detector(proc, tmp_path / "nosys"),
        config_path=cfg,
        state_path=db,
        proc_root=proc,
        cgroup_root=tmp_path / "nosys/fs/cgroup",
    )
    by_name = {c.name: c for c in report.checks}
    assert not report.ok
    assert by_name["psi"].status is CheckStatus.WARN
    assert by_name["cgroup_v2"].status is CheckStatus.FAIL
    assert by_name["config"].status is CheckStatus.FAIL
    assert by_name["state_store"].status is CheckStatus.FAIL
    broken = run_doctor(_detector(tmp_path / "noproc", tmp_path), proc_root=tmp_path / "noproc")
    assert not broken.ok
    assert broken.hardware is None


# -- init / calibrate ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("capacity", "kind", "floor"),
    [(128 * GIB, "unified", int(6.4 * GIB) // 2**20 * 2**20), (8 * GIB, "ram", 1 * GIB)],
)
def test_recommend_floor(capacity: int, kind: str, floor: int) -> None:
    topo = Topology.model_validate(
        {
            "pools": [{"id": "p", "kind": kind, "capacity_bytes": capacity, "floor_bytes": 0}],
            "domains": [{"id": "host", "kind": "host", "pool": "p"}],
        }
    )
    assert recommend_floor(topo.pools[0]) == floor


def test_render_config_is_valid_for_split_and_unified(proc: Path, tmp_path: Path) -> None:
    split = Topology.split(
        ram_bytes=64 * GIB,
        ram_floor_bytes=0,
        vram={"gpu0": ("nvidia:0", 24 * GIB, 0)},
        gtt_domains={"gtt1": "amd:1"},
    )
    for topology in (UMA, split):
        text = render_config(topology)
        cfg = DaemonConfig.model_validate(tomllib.loads(text))
        assert cfg.api.host == "127.0.0.1"
        assert all(p.floor_bytes > 0 for p in cfg.topology.pools)
    report = _detector(proc, tmp_path).detect()
    from ballastd.hostsetup import detected_config  # noqa: PLC0415

    assert "Detected: unified memory" in detected_config(report)


def test_calibrate_recommends_floor_and_charge(tmp_path: Path) -> None:
    probe = FakeProbe()
    readings = iter([40 * GIB, 34 * GIB, 41 * GIB])

    class Mem:
        def read_meminfo(self) -> MemInfo:
            return MemInfo(
                mem_total=64 * GIB, mem_available=next(readings), swap_total=0, swap_free=0
            )

    put(tmp_path / "cg/job/memory.current", str(3 * GIB))
    put(
        tmp_path / "cg/job/memory.stat",
        f"inactive_file {GIB}\nactive_file 0\nfile {2 * GIB}\nshmem {GIB}\n",
    )
    put(tmp_path / "cg/job/memory.peak", str(50 * GIB))  # page cache of an earlier load: ignored
    from ballastd.probes import CgroupV2Probe, SharedGpuUsage  # noqa: PLC0415
    from ballastd.probes.protocol import GpuMemory, GpuProcessMemory, GpuVendor  # noqa: PLC0415

    nvidia = GpuVendor.NVIDIA
    gpu = FakeProbe(
        gpus=(GpuMemory(vendor=nvidia, index=0, shared_memory=True, vram_total=0, vram_used=0),),
        pid_groups={7: "/job/worker", 8: "/other"},
    )
    # Read before and after the cgroup; the combined peak is the second sample.
    on_gpu = iter([1, 1, 3, 3, 2, 2])

    class Processes:
        def read_gpu_process_memory(self) -> tuple[GpuProcessMemory, ...]:
            return tuple(
                GpuProcessMemory(vendor=nvidia, index=0, pid=pid, used_bytes=used * GIB)
                for pid, used in ((7, next(on_gpu)), (8, 20))
            )

    sleeps: list[float] = []
    result = calibrate(
        UMA,
        samples=3,
        interval_s=0.5,
        meminfo=Mem(),
        pressure=probe,
        cgroup="/job",
        cgroups=CgroupV2Probe(tmp_path / "cg"),
        shared_gpus=SharedGpuUsage(gpu, Processes(), gpu.group_of_pid),
        configured=UMA,
        sleep=sleeps.append,
    )
    assert sleeps == [0.5, 0.5]
    (pool,) = result.pools
    assert pool.min_available_bytes == 34 * GIB
    assert pool.recommended_floor_bytes == 2 * 7 * GIB + 256 * 2**20
    assert pool.configured_floor_bytes == UMA.pools[0].floor_bytes
    assert result.cgroup_peak_bytes == 5 * GIB
    assert (result.cgroup_working_set_bytes, result.cgroup_gpu_bytes) == (2 * GIB, 3 * GIB)
    assert result.gpu_problem is None
    assert result.recommended_charge_bytes == 5632 * 2**20
    assert result.to_json()["pools"][0]["pool"] == "unified"
    with pytest.raises(ValueError, match="samples"):
        calibrate(UMA, samples=0)


# -- offline CLI -----------------------------------------------------------------------


def test_cli_init_example_and_force(tmp_path: Path) -> None:
    out = tmp_path / "ballastd.toml"
    result = CliRunner().invoke(main, ["init", "-o", str(out)])
    assert result.exit_code == 0, result.output
    check = CliRunner().invoke(main, ["config", "check", str(out), "--json"])
    assert check.exit_code == 0, check.output
    assert json.loads(check.output)["ok"] is True
    again = CliRunner().invoke(main, ["init", "-o", str(out)])
    assert again.exit_code == EXIT_INVALID
    assert CliRunner().invoke(main, ["init", "-o", str(out), "--force"]).exit_code == 0
    nested = tmp_path / "new/dir/ballastd.toml"
    assert CliRunner().invoke(main, ["init", "-o", str(nested)]).exit_code == 0
    assert nested.parent.stat().st_mode & 0o777 == 0o700


def test_cli_status_unreachable_and_local_state(tmp_path: Path) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    result = CliRunner().invoke(main, ["status", "--url", f"http://127.0.0.1:{port}"])
    assert result.exit_code == EXIT_UNREACHABLE
    assert "daemon_unreachable" in result.output
    db = tmp_path / DB_FILENAME
    StateStore.create(db).close()
    local = CliRunner().invoke(main, ["status", "--state", str(db), "--json"])
    assert local.exit_code == 0, local.output
    assert json.loads(local.output)["workloads"] == []
    bad = CliRunner().invoke(main, ["status", "--url", "ftp://x"])
    assert bad.exit_code == EXIT_INVALID


def test_cli_state_check_json(tmp_path: Path) -> None:
    db = tmp_path / DB_FILENAME
    StateStore.create(db).close()
    ok = CliRunner().invoke(main, ["state", "check", str(db), "--json"])
    assert json.loads(ok.output)["schema_version"] == 5
    db.write_bytes(b"garbage")
    bad = CliRunner().invoke(main, ["state", "check", str(db), "--json"])
    assert bad.exit_code == EXIT_INVALID
    assert '"code": "state_store_corrupt"' in bad.stdout


def test_cli_serve_refuses_unsafe_bind(tmp_path: Path) -> None:
    cfg = tmp_path / "b.toml"
    cfg.write_text(
        'state_dir = "s"\n[topology]\n'
        '[[topology.pools]]\nid = "unified"\nkind = "unified"\ncapacity_bytes = "8GiB"\n'
        'floor_bytes = "1GiB"\n[[topology.domains]]\nid = "host"\nkind = "host"\n'
        'pool = "unified"\n'
    )
    result = CliRunner().invoke(
        main, ["serve", "--config", str(cfg), "--fake", "--host", "0.0.0.0"], env={}
    )
    assert result.exit_code == EXIT_INVALID
    assert "refusing to bind" in result.output
    assert not (tmp_path / "s").exists()  # failed before touching state
    both = CliRunner().invoke(main, ["serve", "--config", str(cfg), "--fake", "--demo"])
    assert both.exit_code == EXIT_INVALID
    assert EXIT_FAILED == 1


@pytest.mark.usefixtures("simulated_linux")
@pytest.mark.parametrize("counter", ["[N/A]", "[Not Supported]"])
def test_shared_gpu_inventory_and_configured_parent(
    proc: Path, tmp_path: Path, counter: str
) -> None:
    from ballastd.hostsetup import detected_config  # noqa: PLC0415

    root = tmp_path / "sys"
    cg = root / "fs/cgroup"
    put(cg / "cgroup.controllers", "memory")
    put(cg / "delegated/cgroup.subtree_control", "memory")
    row = ", ".join(["0", "GPU-a", *[counter] * 4, "NVIDIA GB10"])
    detector = HardwareDetector(
        proc,
        root,
        nvidia=NvmlProbe(Mock(return_value=Mock(returncode=0, stdout=row)), use_nvml=False),
    )
    report = detector.detect()
    assert report.topology.is_unified
    assert len(report.topology.pools) == 1
    text = detected_config(report)
    assert "1 GPU(s)" in text
    assert "NVIDIA GB10 (shared system memory)" in text
    data = tomllib.loads(text)
    data["daemon"]["cgroup_parent"] = "/delegated"
    cfg = DaemonConfig.model_validate(data)
    checks = run_doctor(detector, config=cfg, cgroup_root=cg).checks
    assert next(c for c in checks if c.name == "cgroup_delegation").status is CheckStatus.OK
    assert "NVIDIA GB10" in next(c.detail for c in checks if c.name == "gpus")


@pytest.mark.parametrize(
    "args",
    [
        ["status", "--timeout", "nan"],
        ["status", "--timeout", "0"],
        ["status", "--uds", ""],
        ["status", "--url", "http://127.0.0.1:bad"],
        ["run", "w", "--ttl", "nan"],
        ["run", "w", "--renew-every", "inf"],
        ["run", "w", "--", "unused"],
    ],
)
def test_json_cli_invalid_inputs(args: list[str]) -> None:
    result = CliRunner().invoke(main, [args[0], "--json", *args[1:]])
    assert result.exit_code == EXIT_INVALID
    assert json.loads(result.stdout)["error"]["code"] == "invalid_argument"


def test_renewer_ignores_failure_after_finish() -> None:
    import threading  # noqa: PLC0415

    from ballastd.cli import _Renewer  # noqa: PLC0415
    from ballastd.client import ApiError, ApiResponse  # noqa: PLC0415

    entered = threading.Event()
    released = threading.Event()

    def renew(*args: object) -> None:
        entered.set()
        assert released.wait(3)
        raise ApiError(ApiResponse(404, {"error": {"code": "unknown_lease"}}))

    client = Mock()
    client.call.side_effect = renew
    renewer = _Renewer(client, "/leases/lease/renew", "agent", 0.01, "run")
    renewer.start()
    assert entered.wait(2)
    assert renewer.finish() is None
    released.set()
    renewer.join(2)
    assert not renewer.is_alive()
    assert renewer.lost is None
