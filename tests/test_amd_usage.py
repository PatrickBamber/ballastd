"""AMD per-process VRAM and GTT: DRM fdinfo, the ``amd-smi`` fallback, and the sweep.

:class:`AmdHost` is a fake host made of files (``/proc``, ``/sys/class/drm``, cgroup
v2) and ``amd-smi`` output, so the real probes and sweep source run on top of it. The
formats follow the upstream kernel and amd-smi sources; no real AMD GPU is involved.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ballastd.api.runtime import build_components
from ballastd.config import DaemonConfig
from ballastd.errors import ProbeError
from ballastd.lease import ProcessIdentity
from ballastd.ledger import ChargeLedger, ProbeSweep
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import ProbeSweepSource
from ballastd.orchestrator.attribution import AttributedHold
from ballastd.orchestrator.engine import attribute_usage
from ballastd.probes import (
    AmdGpuUsage,
    AmdSmi,
    CgroupV2Probe,
    DrmFdinfoProbe,
    LinuxUMAProbe,
    RocmSysfsProbe,
)
from ballastd.probes.drm_fdinfo import DrmClient, parse_fdinfo
from ballastd.probes.usage import credited
from ballastd.reservation import AttributionTarget, CgroupTarget, PidTarget
from ballastd.topology import Topology

KIB, MIB, GIB = 2**10, 2**20, 2**30
BOOT = "01234567-0123-0123-0123-0123456789ab"
CARD_A = "0000:03:00.0"
CARD_B = "0000:c3:00.0"
JOB = "/ballast/job"
OTHER = "/ballast/other"
SPLIT = Topology.split(
    ram_bytes=64 * GIB,
    ram_floor_bytes=GIB,
    vram={"gpu0": ("amd:1", 24 * GIB, 0), "gpu1": ("amd:2", 24 * GIB, 0)},
    gtt_domains={"gtt0": "amd:1"},
)


def fdinfo(
    client: int = 7,
    vram: str = "0 KiB",
    gtt: str = "0 KiB",
    *,
    pdev: str = CARD_A,
    driver: str = "amdgpu",
    extra: str = "",
) -> str:
    return (
        "pos:\t0\nflags:\t02100002\nmnt_id:\t26\nino:\t1052\n"
        f"drm-driver:\t{driver}\ndrm-client-id:\t{client}\ndrm-pdev:\t{pdev}\npasid:\t32771\n"
        f"drm-memory-vram:\t{vram}\ndrm-memory-gtt: \t{gtt}\ndrm-memory-cpu: \t0 KiB\n"
        f"drm-engine-gfx:\t123456 ns\n{extra}"
    )


def put(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


def smi_row(pid: int, vram: Any, gtt: Any = 0) -> dict[str, Any]:
    def figure(value: Any) -> Any:
        return {"value": value, "unit": "B"} if isinstance(value, int) else value

    return {
        "process_info": {
            "name": "python3",
            "pid": pid,
            "memory_usage": {
                "gtt_mem": figure(gtt),
                "cpu_mem": figure(0),
                "vram_mem": figure(vram),
            },
            "mem_usage": figure(vram),
            "usage": {"gfx": {"value": 0, "unit": "ns"}, "enc": {"value": 0, "unit": "ns"}},
        }
    }


@dataclass
class Smi:
    """``amd-smi``, whose GPU numbers are not the DRM card numbers."""

    rows: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    bdfs: tuple[str, ...] = (CARD_B, CARD_A)
    error: Exception | None = None
    stdout: str | None = None
    returncode: int = 0
    calls: list[list[str]] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)
    now: float = 0.0

    def __call__(self, argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        self.timeouts.append(options["timeout"])
        assert not options.get("shell")
        if self.error is not None:
            raise self.error
        idle = [{"process_info": "No running processes detected"}]
        output: list[dict[str, Any]] = (
            [{"gpu": i, "bdf": bdf, "uuid": "N/A"} for i, bdf in enumerate(self.bdfs)]
            if argv[1] == "list"
            else [
                {"gpu": i, "process_list": self.rows.get(i, idle)} for i, _ in enumerate(self.bdfs)
            ]
        )
        stdout = json.dumps(output) if self.stdout is None else self.stdout
        return subprocess.CompletedProcess(argv, self.returncode, stdout, "")

    def probe(self) -> AmdSmi:
        return AmdSmi(self, clock=lambda: self.now)


class AmdHost:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.proc = root / "proc"
        self.sys = root / "sys"
        self.cg = root / "cgroup"
        self.smi = Smi()
        put(self.cg / "cgroup.controllers", "memory")
        put(self.proc / "sys/kernel/random/boot_id", BOOT)
        put(
            self.proc / "meminfo",
            f"MemTotal: {64 * MIB} kB\nMemAvailable: {60 * MIB} kB\nSwapTotal: 0 kB\n"
            "SwapFree: 0 kB\n",
        )
        self.groups = CgroupV2Probe(self.cg, self.proc)
        for index, pdev in ((1, CARD_A), (2, CARD_B)):
            self.card(index, pdev)
        for group in (JOB, OTHER):
            self.scope(group)

    def card(self, index: int, pdev: str, *, used: int = 20 * GIB, gtt_used: int = GIB) -> None:
        device = self.sys / "devices" / pdev
        figures = {
            "vram_total": 24 * GIB,
            "vram_used": used,
            "gtt_total": 32 * GIB,
            "gtt_used": gtt_used,
        }
        for key, value in figures.items():
            put(device / f"mem_info_{key}", str(value))
        put(device / "vendor", "0x1002")
        link = self.sys / f"class/drm/card{index}/device"
        if not link.is_symlink():
            link.parent.mkdir(parents=True)
            link.symlink_to(device)

    def scope(self, group: str, memory: int = 0) -> None:
        path = self.cg / group[1:]
        put(path / "memory.current", str(memory))
        put(
            path / "memory.stat",
            f"anon {memory}\nshmem 0\nunevictable 0\nfile_dirty 0\nfile_writeback 0\n"
            "inactive_file 0\nactive_file 0\n",
        )
        put(path / "cgroup.events", "populated 1")
        if not (path / "cgroup.procs").exists():
            put(path / "cgroup.procs", "")

    def process(self, pid: int, group: str, *fds: str) -> Path:
        procs = self.cg / group[1:] / "cgroup.procs"
        put(procs, f"{procs.read_text()}{pid}\n" if procs.exists() else f"{pid}\n")
        directory = self.proc / str(pid)
        put(directory / "cgroup", f"0::{group}")
        put(directory / "stat", f"{pid} (job) S " + "0 " * 18 + "77 0 3")
        put(directory / "smaps_rollup", "Pss_Anon: 0 kB\n")
        put(directory / "fdinfo/0", "pos:\t0\nflags:\t02\nmnt_id:\t26\nino:\t3\n")
        for number, text in enumerate(fds, start=3):
            put(directory / f"fdinfo/{number}", text)
        return directory

    def fdinfo(self) -> DrmFdinfoProbe:
        return DrmFdinfoProbe(self.proc)

    def usage(self) -> AmdGpuUsage:
        return AmdGpuUsage(
            RocmSysfsProbe(self.sys),
            self.fdinfo(),
            self.smi.probe(),
            cgroup_of=self.groups.group_of_pid,
            scope_pids=self.groups.scope_pids,
        )

    def sweeper(self, topology: Topology = SPLIT) -> ProbeSweepSource:
        return ProbeSweepSource(
            topology,
            LinuxUMAProbe(self.proc),
            self.groups,
            RocmSysfsProbe(self.sys),
            cgroup_of=self.groups.group_of_pid,
            amd_gpus=self.usage(),
            targets=self.groups,
        )

    def used(self, *groups: str) -> dict[str, dict[str, int]]:
        ids = {f"w{i}": group for i, group in enumerate(groups)}
        usage = self.sweeper().read({w: identity(group) for w, group in ids.items()}).usage
        return {group: {d: n for d, n in usage[w].items() if n} for w, group in ids.items()}

    def held(self, pool: str, target: AttributionTarget) -> int | None:
        return self.sweeper().read({}, {"r": AttributedHold(pool, target)}).held.get("r")

    def target(self, group: str) -> CgroupTarget:
        return CgroupTarget(cgroup_path=group, cgroup_inode=self.groups.read_cgroup_inode(group))


def identity(group: str) -> ProcessIdentity:
    return ProcessIdentity(pid=1, start_time_ticks=77, boot_id=BOOT, cgroup_path=group)


@pytest.fixture
def host(tmp_path: Path) -> AmdHost:
    return AmdHost(tmp_path)


@pytest.fixture
def deny(monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], None]:
    """Make fdinfo unreadable as the kernel does without ptrace access (also for root)."""
    denied: set[Path] = set()
    iterdir = Path.iterdir

    def guarded(self: Path) -> Any:
        if self in denied:
            raise PermissionError(13, "Permission denied", str(self))
        return iterdir(self)

    monkeypatch.setattr(Path, "iterdir", guarded)
    return lambda process: denied.add(process / "fdinfo")


class TestParseFdinfo:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("4096 KiB", 4 * MIB),
            ("3 MiB", 3 * MIB),
            ("2 GiB", 2 * GIB),
            ("4096 B", 4096),
            ("4096", 4096),
            ("0", 0),
        ],
    )
    def test_units(self, raw: str, expected: int) -> None:
        assert parse_fdinfo(fdinfo(vram=raw, gtt="8 KiB")) == DrmClient(
            CARD_A, 7, expected, 8 * KIB
        )

    @pytest.mark.parametrize("driver", ["i915", "xe", "nvidia-drm", "amdgpu2", ""])
    def test_other_drivers_are_ignored(self, driver: str) -> None:
        assert parse_fdinfo(fdinfo(vram="9 GiB", driver=driver)) is None

    def test_a_plain_file_is_no_client(self) -> None:
        assert parse_fdinfo("pos:\t0\nflags:\t0100000\nmnt_id:\t29\n") is None
        assert parse_fdinfo("") is None

    def test_buffers_shared_with_another_client_are_left_out(self) -> None:
        shared = "drm-shared-vram:\t1 GiB\ndrm-shared-gtt:\t9 MiB\n"
        client = parse_fdinfo(fdinfo(vram="5 GiB", gtt="4 MiB", extra=shared))
        assert client == DrmClient(CARD_A, 7, 4 * GIB, 0)

    def test_the_standard_key_replaces_the_deprecated_alias(self) -> None:
        text = fdinfo(vram="5 GiB", gtt="4 MiB").replace("drm-memory-", "drm-resident-")
        assert parse_fdinfo(text) == DrmClient(CARD_A, 7, 5 * GIB, 4 * MIB)

    @pytest.mark.parametrize("raw", ["", "x KiB", "-4 KiB", "4 kB", "4 KiB KiB", "1.5 GiB"])
    def test_a_malformed_figure_is_an_error_not_zero(self, raw: str) -> None:
        with pytest.raises((KeyError, ValueError)):
            parse_fdinfo(fdinfo(vram=raw))

    @pytest.mark.parametrize("key", ["drm-pdev", "drm-client-id", "drm-memory-vram"])
    def test_a_missing_key_is_an_error_not_zero(self, key: str) -> None:
        with pytest.raises(KeyError):
            parse_fdinfo(fdinfo().replace(key, "x-gone"))


class TestReadClients:
    def test_duplicate_descriptors_are_one_client(self, host: AmdHost) -> None:
        host.process(
            10,
            JOB,
            fdinfo(1, "4 GiB"),
            fdinfo(1, "4 GiB"),
            fdinfo(1, "4096 MiB"),
            fdinfo(2, "1048576 KiB", "2 MiB"),
            fdinfo(1, "3 GiB", pdev=CARD_B),
            fdinfo(9, "8 GiB", driver="i915"),
        )
        clients = host.fdinfo().read_clients(10)
        assert clients is not None
        assert {c.key: (c.vram_bytes, c.gtt_bytes) for c in clients} == {
            (CARD_A, 1): (4 * GIB, 0),
            (CARD_A, 2): (GIB, 2 * MIB),
            (CARD_B, 1): (3 * GIB, 0),
        }

    def test_a_client_that_changes_meanwhile_counts_as_the_lower(self, host: AmdHost) -> None:
        host.process(10, JOB, fdinfo(1, "4 GiB", "1 MiB"), fdinfo(1, "3 GiB", "2 MiB"))
        assert host.fdinfo().read_clients(10) == (DrmClient(CARD_A, 1, 3 * GIB, MIB),)

    def test_a_vanished_process_holds_nothing(self, host: AmdHost) -> None:
        assert host.fdinfo().read_clients(999) == ()

    @pytest.mark.parametrize("error", [FileNotFoundError(2, "x"), ProcessLookupError(3, "x")])
    def test_a_descriptor_closed_meanwhile_is_skipped(
        self, host: AmdHost, monkeypatch: pytest.MonkeyPatch, error: OSError
    ) -> None:
        host.process(10, JOB, fdinfo(1, "4 GiB"), fdinfo(2, "1 GiB"))
        read = Path.read_text

        def closing(self: Path, *args: Any, **kwargs: Any) -> str:
            if self.name == "3":
                raise error
            return read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", closing)
        assert host.fdinfo().read_clients(10) == (DrmClient(CARD_A, 2, GIB, 0),)

    def test_no_permission_is_unknown(self, host: AmdHost, deny: Callable[[Path], None]) -> None:
        deny(host.process(10, JOB, fdinfo(1, "4 GiB")))
        assert host.fdinfo().read_clients(10) is None

    def test_an_unparsable_client_makes_the_process_unknown(self, host: AmdHost) -> None:
        host.process(10, JOB, fdinfo(1, "4 GiB"), fdinfo(2, "?"))
        assert host.fdinfo().read_clients(10) is None


class TestAmdSmi:
    def test_figures_per_process_and_card(self) -> None:
        smi = Smi({0: [smi_row(10, GIB)], 1: [smi_row(10, 2 * GIB, MIB), smi_row(11, GIB)]})
        rows = smi.probe().read_processes({10})
        assert rows is not None
        assert {(r.pid, r.pdev, r.vram_bytes, r.gtt_bytes) for r in rows} == {
            (10, CARD_B, GIB, 0),
            (10, CARD_A, 2 * GIB, MIB),
        }
        assert smi.calls == [["amd-smi", "process", "--json"], ["amd-smi", "list", "--json"]]
        assert max(smi.timeouts) <= 5

    @pytest.mark.parametrize("wrap", [lambda gpus: gpus, lambda gpus: {"GPU_DATA": gpus}])
    def test_key_case_units_and_wrapping_vary(self, wrap: Callable[[Any], Any]) -> None:
        memory = {"VRAM_MEM": {"value": 3, "unit": "MiB"}, "GTT_MEM": {"value": 2, "unit": "KB"}}
        gpu = {
            "GPU": 0,
            "BDF": CARD_A.upper(),
            "PROCESS_LIST": [{"PROCESS_INFO": {"PID": 10, "MEMORY_USAGE": memory}}],
        }
        smi = Smi(stdout=json.dumps(wrap([gpu])))
        rows = smi.probe().read_processes({10})
        assert rows is not None
        assert [(r.pdev, r.vram_bytes, r.gtt_bytes) for r in rows] == [(CARD_A, 3 * MIB, 2000)]

    @pytest.mark.parametrize(
        "broken",
        [
            Smi(error=FileNotFoundError("amd-smi")),
            Smi(error=PermissionError("amd-smi")),
            Smi(error=subprocess.TimeoutExpired("amd-smi", 3)),
            Smi(error=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")),
            Smi({0: [smi_row(10, GIB)]}, returncode=1),
            Smi(stdout=""),
            Smi(stdout="{"),
            Smi(stdout="null"),
            Smi(stdout="[1]"),
            Smi(stdout='{"error": "no driver"}'),
            Smi(stdout="[" * 100_000),
            Smi({0: [smi_row(10, "N/A")]}),
            Smi({0: [smi_row(10, -5)]}),
            Smi({0: [smi_row(10, True)]}),
            Smi({0: [smi_row(10, {"value": 1.5, "unit": "GB"})]}),
            Smi({0: [smi_row(10, {"value": 1, "unit": "parsecs"})]}),
            Smi({0: [smi_row(11, GIB)]}),
            Smi(),
        ],
        ids=lambda smi: str(smi.error or smi.stdout or smi.rows)[:40],
    )
    def test_no_answer_is_none_and_not_retried_at_once(self, broken: Smi) -> None:
        probe = broken.probe()
        assert probe.read_processes({10}) is None
        calls = len(broken.calls)
        assert probe.read_processes({10}) is None
        assert len(broken.calls) == calls
        broken.now += 60
        assert probe.read_processes({10}) is None
        assert len(broken.calls) > calls

    def test_nothing_to_ask(self) -> None:
        smi = Smi()
        assert smi.probe().read_processes(()) is None
        assert smi.calls == []

    @pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
    def test_the_timeout_is_finite(self, timeout: float) -> None:
        with pytest.raises(ProbeError):
            AmdSmi(timeout=timeout)


class TestAttribution:
    def test_vram_goes_to_the_owner_in_the_cards_pool(self, host: AmdHost) -> None:
        host.process(10, JOB, fdinfo(1, "4 GiB"), fdinfo(2, "3 GiB", pdev=CARD_B))
        host.process(11, JOB + "/worker", fdinfo(3, "1 GiB"))
        host.process(12, OTHER, fdinfo(4, "2 GiB"))
        host.process(13, "/elsewhere", fdinfo(5, "9 GiB"))
        assert host.used(JOB, OTHER) == {
            JOB: {"gpu0": 5 * GIB, "gpu1": 3 * GIB},
            OTHER: {"gpu0": 2 * GIB},
        }
        assert host.smi.calls == []

    def test_a_descriptor_inherited_by_a_child_counts_once(self, host: AmdHost) -> None:
        for pid in (10, 11, 12):
            host.process(pid, JOB, fdinfo(1, "4 GiB"))
        assert host.used(JOB) == {JOB: {"gpu0": 4 * GIB}}

    @pytest.mark.parametrize(
        ("memory", "gtt", "expected"),
        [
            (2 * GIB, "5 GiB", {"host": 2 * GIB, "gtt0": 3 * GIB}),
            (5 * GIB, "2 GiB", {"host": 5 * GIB}),
        ],
    )
    def test_gtt_never_adds_to_memory_that_may_be_the_same(
        self, host: AmdHost, memory: int, gtt: str, expected: dict[str, int]
    ) -> None:
        host.scope(JOB, memory)
        host.process(10, JOB, fdinfo(1, gtt=gtt))
        assert host.used(JOB) == {JOB: expected}

    def test_gtt_counts_on_a_host_with_one_unified_pool(self, host: AmdHost) -> None:
        topology = Topology.model_validate(
            {
                "pools": [
                    {
                        "id": "unified",
                        "kind": "unified",
                        "capacity_bytes": 64 * GIB,
                        "floor_bytes": GIB,
                    }
                ],
                "domains": [
                    {"id": "host", "kind": "host", "pool": "unified"},
                    {"id": "gtt0", "kind": "gtt", "pool": "unified", "device": "amd:1"},
                ],
            }
        )
        host.process(10, JOB, fdinfo(1, "1 GiB", "5 GiB"))
        usage = host.sweeper(topology).read({"w": identity(JOB)}).usage["w"]
        assert usage == {"host": 0, "gtt0": 5 * GIB}

    def test_without_amd_pools_nothing_is_inspected(self, host: AmdHost) -> None:
        host.process(10, JOB, fdinfo(1, "1 GiB", "5 GiB"))
        plain = Topology.unified(capacity_bytes=64 * GIB, floor_bytes=GIB)
        usage = host.sweeper(plain).read({"w": identity(JOB)}).usage["w"]
        assert usage == {"host": 0}

    def test_a_pid_that_moved_on_is_not_credited(self, host: AmdHost) -> None:
        directory = host.process(10, JOB, fdinfo(1, "4 GiB"))
        put(directory / "cgroup", "0::/elsewhere")
        assert host.used(JOB) == {JOB: {}}

    def test_a_vanished_pid_is_no_problem(self, host: AmdHost) -> None:
        host.process(10, JOB, fdinfo(1, "4 GiB"))
        put(host.cg / JOB[1:] / "cgroup.procs", "10\n999\n")
        assert host.used(JOB) == {JOB: {"gpu0": 4 * GIB}}
        assert host.smi.calls == []

    def test_a_removed_scope_uses_nothing(self, host: AmdHost) -> None:
        host.process(10, JOB, fdinfo(1, "4 GiB"))
        assert host.used(JOB, "/ballast/gone") == {JOB: {"gpu0": 4 * GIB}, "/ballast/gone": {}}

    def test_unreadable_sysfs_credits_nothing(self, host: AmdHost) -> None:
        host.process(10, JOB, fdinfo(1, "4 GiB"))
        put(host.sys / "devices" / CARD_A / "mem_info_vram_used", "bad")
        reading = host.usage().read([JOB])
        assert reading.processes == ()
        assert reading.unmeasured == {10: JOB}

    def test_a_client_on_an_unknown_card_is_unmeasured(self, host: AmdHost) -> None:
        host.process(10, JOB, fdinfo(1, "4 GiB", pdev="0000:ff:00.0"))
        assert host.usage().read([JOB]).unmeasured == {10: JOB}


class TestFallback:
    def test_unreadable_process_is_asked_of_amd_smi(
        self, host: AmdHost, deny: Callable[[Path], None]
    ) -> None:
        deny(host.process(10, JOB, fdinfo(1, "4 GiB")))
        host.smi.rows = {1: [smi_row(10, 4 * GIB)]}
        assert host.used(JOB) == {JOB: {"gpu0": 4 * GIB}}

    def test_without_an_answer_the_charge_stays_held(
        self,
        host: AmdHost,
        deny: Callable[[Path], None],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        deny(host.process(10, JOB, fdinfo(1, "4 GiB")))
        host.process(11, JOB, fdinfo(2, "1 GiB"))
        host.smi.error = FileNotFoundError("amd-smi")
        source = host.sweeper()
        for _ in range(3):
            assert source.read({"w": identity(JOB)}).usage["w"] == {"host": 0, "gpu0": GIB}
        warnings = [r for r in caplog.records if "AMD GPU usage is incomplete" in r.getMessage()]
        assert len(warnings) == 1
        assert len(host.smi.calls) == 1

    def test_duplicates_in_its_figures_never_exceed_the_card(
        self, host: AmdHost, deny: Callable[[Path], None]
    ) -> None:
        """``amd-smi`` adds up duplicated descriptors, here three of 4 GiB."""
        host.card(1, CARD_A, used=5 * GIB)
        deny(host.process(10, JOB, *[fdinfo(1, "4 GiB")] * 3))
        host.process(11, OTHER, fdinfo(2, "1 GiB"))
        host.smi.rows = {1: [smi_row(10, 12 * GIB)]}
        assert host.used(JOB, OTHER) == {JOB: {"gpu0": 4 * GIB}, OTHER: {"gpu0": GIB}}

    def test_its_figures_for_a_parent_and_child_are_not_added(
        self, host: AmdHost, deny: Callable[[Path], None]
    ) -> None:
        for pid in (10, 11):
            deny(host.process(pid, JOB, fdinfo(1, "4 GiB")))
        host.smi.rows = {1: [smi_row(10, 4 * GIB), smi_row(11, 4 * GIB)]}
        assert host.used(JOB) == {JOB: {"gpu0": 4 * GIB}}

    def test_impossible_totals_are_not_credited_and_do_not_fail_the_sweep(
        self, host: AmdHost, deny: Callable[[Path], None]
    ) -> None:
        """8 GiB are in use, but two workloads are reported with 8 GiB each."""
        host.card(1, CARD_A, used=8 * GIB)
        for pid, group in ((10, JOB), (11, OTHER)):
            deny(host.process(pid, group, *[fdinfo(pid, "4 GiB")] * 2))
        host.smi.rows = {1: [smi_row(10, 8 * GIB), smi_row(11, 8 * GIB)]}
        assert host.used(JOB, OTHER) == {JOB: {}, OTHER: {}}


class TestHeadroom:
    """The whole point: a charge is no longer counted twice, nor ever too little."""

    def headroom(self, host: AmdHost, charge: int, topology: Topology = SPLIT) -> int:
        ledger = ChargeLedger(topology)
        ledger.restore("w", WorkloadState.RUNNING, {"gpu0": charge})
        reading = host.sweeper(topology).read({"w": identity(JOB)})
        usage, _ = attribute_usage(topology, {"gpu0": charge}, reading.usage["w"])
        ledger.apply_sweep(ProbeSweep(1, 1, dict(reading.available), {"w": usage}))
        headroom = ledger.pool_headroom("gpu0-vram").headroom
        assert headroom is not None
        return headroom

    def test_allocated_vram_is_not_owed_again(
        self, host: AmdHost, deny: Callable[[Path], None]
    ) -> None:
        host.card(1, CARD_A, used=8 * GIB)
        directory = host.process(10, JOB, fdinfo(1, "8 GiB"), fdinfo(1, "8 GiB"))
        assert self.headroom(host, 10 * GIB) == 14 * GIB
        deny(directory)
        assert self.headroom(host, 10 * GIB) == 6 * GIB

    def test_a_pool_smaller_than_its_card_still_adds_up(self, host: AmdHost) -> None:
        host.card(1, CARD_A, used=8 * GIB)
        host.process(10, JOB, fdinfo(1, "8 GiB"))
        small = Topology.split(
            ram_bytes=64 * GIB, ram_floor_bytes=GIB, vram={"gpu0": ("amd:1", 20 * GIB, 0)}
        )
        assert self.headroom(host, 10 * GIB, small) == 10 * GIB

    def test_shared_buffers_an_old_kernel_does_not_flag_keep_the_charge(
        self, host: AmdHost
    ) -> None:
        host.card(1, CARD_A, used=8 * GIB)
        host.process(10, JOB, fdinfo(1, "8 GiB"), fdinfo(2, "8 GiB"))
        assert self.headroom(host, 10 * GIB) == 6 * GIB


class TestReservations:
    def test_cgroup_target_in_each_pool(self, host: AmdHost) -> None:
        host.scope(JOB, GIB)
        host.process(10, JOB, fdinfo(1, "4 GiB", "3 GiB"), fdinfo(2, "2 GiB", pdev=CARD_B))
        target = host.target(JOB)
        assert host.held("gpu0-vram", target) == 4 * GIB
        assert host.held("gpu1-vram", target) == 2 * GIB
        assert host.held("ram", target) == 3 * GIB

    def test_process_target_counts_only_itself(self, host: AmdHost) -> None:
        host.process(10, JOB, fdinfo(1, "4 GiB"))
        host.process(11, JOB, fdinfo(2, "1 GiB"))
        assert host.held("gpu0-vram", PidTarget(pid=10, start_time_ticks=77)) == 4 * GIB
        assert host.held("gpu0-vram", PidTarget(pid=10, start_time_ticks=78)) is None

    def test_an_unmeasurable_one_is_held_in_full(
        self, host: AmdHost, deny: Callable[[Path], None]
    ) -> None:
        host.scope(JOB, GIB)
        deny(host.process(10, JOB, fdinfo(1, "4 GiB")))
        target = host.target(JOB)
        assert host.held("gpu0-vram", target) is None
        assert host.held("ram", target) == GIB


@pytest.mark.linux
def test_the_daemon_wires_amd_usage(tmp_path: Path) -> None:
    config = DaemonConfig.model_validate(
        {"state_dir": str(tmp_path / "state"), "topology": SPLIT.model_dump(mode="json")}
    )
    sweeper = build_components(config, "process").sweeper
    assert isinstance(sweeper, ProbeSweepSource)
    assert isinstance(sweeper._amd_gpus, AmdGpuUsage)


UNITS = {"KiB": KIB, "MiB": MIB, "GiB": GIB, "B": 1, "": 1}


def spelled(size: int, unit: str) -> str:
    """``size`` in ``unit`` if that is exact, else in bytes."""
    scale = UNITS[unit]
    return f"{size // scale} {unit}".strip() if size % scale == 0 else str(size)


clients = st.dictionaries(
    st.tuples(st.sampled_from([CARD_A, CARD_B]), st.integers(1, 6)),
    st.integers(0, 64).map(lambda n: n * 512 * KIB),
    max_size=6,
)


@given(clients=clients, data=st.data())
def test_every_client_counts_exactly_once(
    clients: dict[tuple[str, int], int], data: st.DataObject
) -> None:
    """However descriptors are duplicated, inherited and spelled, the total is the truth."""
    with TemporaryDirectory() as root:
        host = AmdHost(Path(root))
        fds: dict[int, list[str]] = {10: [], 11: [], 12: []}
        for (pdev, client), size in clients.items():
            holders = data.draw(st.lists(st.sampled_from([10, 11, 12]), min_size=1, max_size=5))
            for pid in holders:
                unit = data.draw(st.sampled_from(sorted(UNITS)))
                fds[pid].append(fdinfo(client, spelled(size, unit), pdev=pdev))
        for pid, texts in fds.items():
            host.process(pid, JOB, *data.draw(st.permutations(texts)))
        rows = host.usage().read([JOB]).processes
    for index, pdev in ((1, CARD_A), (2, CARD_B)):
        truth = sum(size for (card, _), size in clients.items() if card == pdev)
        assert sum(p.vram_bytes for p in rows if p.index == index) == truth


@given(
    st.text() | st.text(alphabet="drm-pevicltaogu:\t\n0123 KMGiB").map(lambda t: fdinfo(extra=t))
)
def test_arbitrary_fdinfo_is_parsed_or_refused(text: str) -> None:
    try:
        client = parse_fdinfo(text)
    except (KeyError, ValueError):
        return
    assert client is None or min(client.vram_bytes, client.gtt_bytes, client.client_id) >= 0


json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=5),
    lambda inner: (
        st.lists(inner, max_size=3)
        | st.dictionaries(
            st.sampled_from(["gpu", "bdf", "gpu_data", "process_list", "process_info"])
            | st.sampled_from(["pid", "memory_usage", "vram_mem", "gtt_mem", "value", "unit"]),
            inner,
            max_size=4,
        )
    ),
    max_leaves=12,
)


@given(json_values.map(json.dumps) | st.text())
def test_arbitrary_amd_smi_output_never_raises(stdout: str) -> None:
    for row in Smi(stdout=stdout).probe().read_processes({0, 1}) or ():
        assert min(row.vram_bytes, row.gtt_bytes) >= 0


@given(st.lists(st.tuples(st.integers(0, 100), st.booleans()), max_size=6))
def test_inexact_figures_only_ever_raise_to_the_largest(
    figures: Sequence[tuple[int, bool]],
) -> None:
    exact = sum(n for n, is_exact in figures if is_exact)
    assert credited(figures) == max([exact, *(n for n, _ in figures)])
