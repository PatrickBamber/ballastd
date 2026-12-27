"""``ballast init`` config generation and ``ballast calibrate`` recommendations.

Both are read-only with respect to the host. Generated configs are rendered
as TOML and re-validated with the strict config model before being returned,
so ``init`` can never emit a file that ``config check`` would reject.
"""

from __future__ import annotations

import math
import sys
import time
import tomllib
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import Any

from ballastd.config import DEFAULT_PORT, DaemonConfig
from ballastd.doctor import describe_gpu
from ballastd.errors import BallastError, ConfigError, ProbeError
from ballastd.probes import (
    AllGpus,
    CgroupV2Probe,
    HardwareReport,
    LinuxUMAProbe,
    NvmlProbe,
    SharedGpuUsage,
)
from ballastd.probes.protocol import GpuMemoryProbe, MemInfoProbe, PressureProbe
from ballastd.topology import MemoryPool, PoolKind, Topology

__all__ = [
    "Calibration",
    "PoolRecommendation",
    "calibrate",
    "floor_for_swing",
    "recommend_floor",
    "recommend_floor_of",
    "render_config",
]

_MIB = 2**20
_GIB = 2**30


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def recommend_floor(pool: MemoryPool, system: str | None = None) -> int:
    return recommend_floor_of(pool.kind, pool.capacity_bytes, system)


def recommend_floor_of(kind: PoolKind, capacity_bytes: int, system: str | None = None) -> int:
    """Conservative static safety floor: 5% of capacity within sane bounds.

    Host-visible pools (unified/RAM) keep 1-8 GiB for the OS, page cache and
    the daemon itself; VRAM pools keep 256 MiB-2 GiB for driver contexts.
    On macOS (``system="darwin"``) a unified pool keeps at least 2 GiB: with less, a
    small Mac runs its memory compressor full. Never more than a quarter of the pool.
    Rounded down to whole MiB.
    """
    if kind is PoolKind.VRAM:
        low, high = 256 * _MIB, 2 * _GIB
    else:
        low, high = 1 * _GIB, 8 * _GIB
    if system == "darwin" and kind is PoolKind.UNIFIED:
        low = 2 * _GIB
    floor = _clamp(capacity_bytes // 20, low, high)
    floor = min(floor, capacity_bytes // 4)
    return (floor // _MIB) * _MIB


def floor_for_swing(
    swing: int,
    capacity_bytes: int,
    *,
    least: int,
    factor: int = 2,
    spare: int = 256 * _MIB,
    most_percent: float = 50.0,
) -> int:
    """At least ``least``, and enough for ``factor`` times the swing that was seen of the free
    memory plus ``spare``, but never more than a share of the capacity."""
    wanted = max(least, _round_up_mib(factor * swing + spare))
    return min(wanted, capacity_bytes * round(most_percent * 1000) // 100_000)


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _gib(n: int) -> str:
    return f"{n / _GIB:.2f} GiB"


def render_config(
    topology: Topology,
    *,
    state_dir: str = "state",
    driver: str = "process",
    cgroup_parent: str | None = None,
    header: Iterable[str] = (),
    system: str | None = None,
) -> str:
    """Render a starter ``ballastd.toml`` for ``topology`` with recommended floors."""
    lines = [f"# {h}" for h in header]
    lines += [
        "# Validate with: ballast config check <this file>",
        f"state_dir = {_toml_str(state_dir)}",
        "",
        "[api]",
        "# Loopback only. Binding any other address requires bearer tokens.",
        'host = "127.0.0.1"',
        f"port = {DEFAULT_PORT}",
        "",
        "[daemon]",
        f"driver = {_toml_str(driver)}",
    ]
    if cgroup_parent == "auto":
        lines += [
            "# Workload scopes go in <service cgroup>/workloads, delegated by systemd when the",
            "# daemon runs via `ballast service install` (Delegate=yes). Check: ballast doctor",
            'cgroup_parent = "auto"',
        ]
    elif cgroup_parent is not None:
        lines += [
            "# Delegated cgroup v2 subtree (writable by the daemon's user) for workload scopes.",
            f"cgroup_parent = {_toml_str(cgroup_parent)}",
        ]
    else:
        lines += [
            '# cgroup_parent = "auto"  # under `ballast service install` (systemd Delegate=yes)',
        ]
    lines.append("")
    for pool in topology.pools:
        floor = recommend_floor(pool, system)
        lines += [
            "[[topology.pools]]",
            f"id = {_toml_str(pool.id)}",
            f"kind = {_toml_str(pool.kind.value)}",
            f"capacity_bytes = {pool.capacity_bytes}  # {_gib(pool.capacity_bytes)}",
            f"floor_bytes = {floor}  # {_gib(floor)} safety floor",
        ]
        if pool.device is not None:
            lines.append(f"device = {_toml_str(pool.device)}")
        lines.append("")
    for domain in topology.domains:
        lines += [
            "[[topology.domains]]",
            f"id = {_toml_str(domain.id)}",
            f"kind = {_toml_str(domain.kind.value)}",
            f"pool = {_toml_str(domain.pool)}",
        ]
        if domain.device is not None:
            lines.append(f"device = {_toml_str(domain.device)}")
        lines.append("")
    first = topology.domains[-1].id
    lines += [
        "# Declare each heavy workload (argv only, never a shell string):",
        "# [[workloads]]",
        '# name = "my-model"',
        '# charges = { %s = "8GiB" }' % first,  # noqa: UP031 - literal TOML braces
        "# idle_ttl_s = 900.0",
        "# [workloads.launch]",
        '# argv = ["/usr/bin/my-server", "--port", "8080"]',
        "#",
        "# A container (process driver, Linux): argv[0] is the image; memory is",
        "# read from the container's own cgroup. The docker CLI is only needed then.",
        "# [[workloads]]",
        '# name = "my-container"',
        '# driver = "docker"',
        '# charges = { %s = "32GiB" }' % first,  # noqa: UP031 - literal TOML braces
        "# [workloads.launch]",
        '# argv = ["vllm/vllm-openai:latest", "--model", "/models/m"]',
        '# docker_args = ["--gpus", "all", "--ipc=host", "-p", "127.0.0.1:8000:8000"]',
        "",
    ]
    text = "\n".join(lines)
    try:
        DaemonConfig.model_validate(tomllib.loads(text))
    except (ValueError, tomllib.TOMLDecodeError) as exc:  # pragma: no cover - defensive
        raise ConfigError(f"generated config failed validation: {exc}") from exc
    return text


def detected_config(report: HardwareReport, **kwargs: Any) -> str:
    kind = "unified memory" if report.topology.is_unified else "discrete GPU"
    devices = {p.device for p in report.topology.pools}
    header = [
        "ballastd configuration generated by `ballast init --detect`.",
        f"Detected: {kind}, {len(report.gpus)} GPU(s), "
        f"PSI={'yes' if report.psi else 'no'}, cgroup v2={'yes' if report.cgroup_v2 else 'no'}.",
        *(f"  GPU: {describe_gpu(g, pooled=g.selector in devices)}" for g in report.gpus),
        "Review capacities and floors before use.",
    ]
    if report.system == "darwin" and kwargs.get("driver") == "fake":
        header[2:2] = [
            'Host: darwin. driver = "fake" admits and tracks leases but never launches',
            'workloads. For real launches use driver = "process".',
        ]
    elif report.system == "darwin" and kwargs.get("driver") == "process":
        header[2:2] = [
            "Host: darwin. Each workload runs in its own process group: usage is the resident",
            "memory of its largest process (ps), availability comes from vm_stat and sysctl.",
            "macOS has no PSI: the macOS memory pressure guard holds new work back instead.",
            "Its limits are in [advanced] (`ballast advanced show`).",
        ]
    elif report.system == "win32":
        header.insert(
            2,
            "Host: win32. Workloads run in job objects and end when the daemon exits; "
            "cgroup_parent is only a name here, and docker workloads need a Linux host.",
        )
    elif not report.system.startswith("linux"):
        header.insert(
            2,
            f"Host: {report.system}. The ballastd daemon runs on Linux; use this file as a "
            "template for a Linux host (this host can act as a client via --url).",
        )
    return render_config(report.topology, header=header, system=report.system, **kwargs)


# -- calibration -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PoolRecommendation:
    pool: str
    kind: str
    capacity_bytes: int
    configured_floor_bytes: int | None
    min_available_bytes: int
    max_available_bytes: int
    recommended_floor_bytes: int


@dataclass(frozen=True, slots=True)
class Calibration:
    samples: int
    interval_s: float
    pools: tuple[PoolRecommendation, ...]
    psi_some_avg10_max: float | None
    cgroup: str | None = None
    cgroup_peak_bytes: int | None = None
    """Highest *combined* use seen: working set plus unified-memory GPU allocations."""
    cgroup_working_set_bytes: int | None = None
    """The two parts of that peak sample."""
    cgroup_gpu_bytes: int | None = None
    gpu_problem: str | None = None
    """Why GPU memory may be missing from the figures (``None``: it is not)."""
    recommended_charge_bytes: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "samples": self.samples,
            "interval_s": self.interval_s,
            "psi_some_avg10_max": self.psi_some_avg10_max,
            "pools": [
                {
                    "pool": p.pool,
                    "kind": p.kind,
                    "capacity_bytes": p.capacity_bytes,
                    "configured_floor_bytes": p.configured_floor_bytes,
                    "min_available_bytes": p.min_available_bytes,
                    "max_available_bytes": p.max_available_bytes,
                    "recommended_floor_bytes": p.recommended_floor_bytes,
                }
                for p in self.pools
            ],
            "cgroup": self.cgroup,
            "cgroup_peak_bytes": self.cgroup_peak_bytes,
            "cgroup_working_set_bytes": self.cgroup_working_set_bytes,
            "cgroup_gpu_bytes": self.cgroup_gpu_bytes,
            "gpu_problem": self.gpu_problem,
            "recommended_charge_bytes": self.recommended_charge_bytes,
        }


def _round_up_mib(n: int) -> int:
    return math.ceil(n / _MIB) * _MIB


def calibrate(
    topology: Topology,
    *,
    samples: int = 5,
    interval_s: float = 1.0,
    meminfo: MemInfoProbe | None = None,
    pressure: PressureProbe | None = None,
    gpus: GpuMemoryProbe | None = None,
    cgroup: str | None = None,
    cgroups: CgroupV2Probe | None = None,
    shared_gpus: SharedGpuUsage | None = None,
    configured: Topology | None = None,
    sleep: Callable[[float], None] = time.sleep,
    system: str | None = None,
) -> Calibration:
    """Sample availability (and optionally a workload cgroup) and recommend values.

    * Floor per pool: the static recommendation, raised to cover twice the
      observed availability swing (background churn) plus 256 MiB.
    * Charge for ``cgroup``: the highest sample of what a sweep would attribute
      to it (working set plus unified-memory GPU allocations of its processes)
      plus 10%, rounded up to whole MiB. ``memory.peak`` is not used: it includes
      page cache, misses GPU memory, and peaked at an unknown moment, so it can
      neither replace nor be added to a sample.
    """
    if samples < 1 or not math.isfinite(interval_s) or interval_s < 0:
        raise ValueError("samples must be >= 1 and interval_s finite and >= 0")
    system = sys.platform if system is None else system
    proc = LinuxUMAProbe()
    meminfo = meminfo or proc
    pressure = pressure or proc
    if gpus is None and any(p.kind is PoolKind.VRAM for p in topology.pools):
        gpus = AllGpus()
    avail: dict[str, list[int]] = {p.id: [] for p in topology.pools}
    psi: list[float] = []
    seen_use: list[tuple[int, int]] = []  # (working set, GPU) of each sample
    gpu_problem: str | None = None
    groups = cgroups or CgroupV2Probe()
    if cgroup is not None and shared_gpus is None:
        nvidia = NvmlProbe()
        shared_gpus = SharedGpuUsage(nvidia, nvidia, groups.group_of_pid)
    for i in range(samples):
        free = meminfo.read_meminfo().mem_available
        cards = gpus.read_gpu_memory() if gpus is not None else ()
        for pool in topology.pools:
            if pool.kind is PoolKind.VRAM:
                assert pool.device is not None  # noqa: S101 - enforced by MemoryPool
                match = [g for g in cards if g.matches(pool.device) and not g.shared_memory]
                if len(match) == 1:
                    avail[pool.id].append(min(match[0].vram_available, pool.capacity_bytes))
            else:
                avail[pool.id].append(min(free, pool.capacity_bytes))
        with suppress(BallastError):
            psi.append(pressure.read_memory_pressure().some.avg10)
        if cgroup is not None and shared_gpus is not None:
            # Memory that moves between the two reads must not count in both.
            on_gpu, memory = shared_gpus.around(partial(groups.read_scope_memory, cgroup))
            gpu_problem = gpu_problem or on_gpu.problem
            seen_use.append((memory.working_set, on_gpu.scope_bytes(cgroup)))
        if i + 1 < samples:
            sleep(interval_s)
    pools = []
    floors = {p.id: p.floor_bytes for p in configured.pools} if configured else {}
    for pool in topology.pools:
        seen = avail[pool.id]
        if not seen:
            # Never silently drop a pool from the recommendations.
            raise ProbeError(f"pool {pool.id}: no GPU matches {pool.device!r}")
        swing = max(seen) - min(seen)
        recommended = floor_for_swing(
            swing, pool.capacity_bytes, least=recommend_floor(pool, system)
        )
        pools.append(
            PoolRecommendation(
                pool=pool.id,
                kind=pool.kind.value,
                capacity_bytes=pool.capacity_bytes,
                configured_floor_bytes=floors.get(pool.id),
                min_available_bytes=min(seen),
                max_available_bytes=max(seen),
                recommended_floor_bytes=recommended,
            )
        )
    top = max(seen_use, key=sum) if seen_use else None
    peak = None if top is None else sum(top)
    return Calibration(
        samples=samples,
        interval_s=interval_s,
        pools=tuple(pools),
        psi_some_avg10_max=max(psi) if psi else None,
        cgroup=cgroup,
        cgroup_peak_bytes=peak,
        cgroup_working_set_bytes=None if top is None else top[0],
        cgroup_gpu_bytes=None if top is None else top[1],
        gpu_problem=gpu_problem,
        recommended_charge_bytes=None if peak is None else _round_up_mib(peak * 11 // 10),
    )
