"""``ballast doctor``: read-only host and installation health checks.

Nothing here writes to the host: it reads ``/proc``, ``/sys`` (and GPU
telemetry), optionally validates a config file and opens the state store
read-only.
"""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ballastd import hostos
from ballastd.advancedsettings import AdvancedBook, AdvancedSettings
from ballastd.config import DaemonConfig, DaemonOptions, load_config, windows_problem
from ballastd.delegation import (
    SERVICE_UNIT,
    SUPERVISOR_LEAF,
    WORKLOADS_LEAF,
    delegation_base,
    read_self_cgroup,
    resolve_auto,
    service_cgroup,
    workloads_problem,
)
from ballastd.errors import BallastError
from ballastd.lease import validate_cgroup_path
from ballastd.probes import HardwareDetector, HardwareReport, MacosPressureProbe
from ballastd.probes.protocol import GpuMemory, HostPressureProbe
from ballastd.store import StateStore
from ballastd.store.schema import DB_FILENAME
from ballastd.topology import PoolKind

__all__ = ["CheckStatus", "DoctorCheck", "DoctorReport", "hardware_summary", "run_doctor"]

_GIB = 2**30


class CheckStatus(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    name: str
    status: CheckStatus
    detail: str


@dataclass(frozen=True, slots=True)
class DoctorReport:
    checks: tuple[DoctorCheck, ...]
    hardware: dict[str, Any] | None = field(default=None)

    @property
    def ok(self) -> bool:
        return all(c.status is not CheckStatus.FAIL for c in self.checks)

    def to_json(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": [{**asdict(c), "status": c.status.value} for c in self.checks],
            "hardware": self.hardware,
        }


def hardware_summary(report: HardwareReport) -> dict[str, Any]:
    return {
        "platform": report.system,
        "boot_id": report.boot_id,
        "cgroup_v2": report.cgroup_v2,
        "dmem": report.dmem,
        "psi": report.psi,
        "unified_memory": report.topology.is_unified,
        "pools": [
            {
                "id": p.id,
                "kind": p.kind.value,
                "capacity_bytes": p.capacity_bytes,
                "device": p.device,
            }
            for p in report.topology.pools
        ],
        "gpus": [
            {
                "vendor": g.vendor.value,
                "index": g.index,
                "name": g.name,
                "shared_memory": g.shared_memory,
                "integrated": g.integrated,
                "pci_bus_id": g.pci_bus_id,
                "vram_total_bytes": g.vram_total,
                "vram_used_bytes": g.vram_used,
                "gtt_total_bytes": g.gtt_total,
            }
            for g in report.gpus
        ],
        "warnings": list(report.warnings),
    }


def describe_gpu(gpu: GpuMemory, *, pooled: bool = False) -> str:
    """``pooled``: the topology has a pool for it, which an integrated GPU only has on request."""
    label = f"{gpu.selector} {gpu.name}" if gpu.name else gpu.selector
    if gpu.shared_memory:
        return f"{label} (shared system memory)"
    if gpu.integrated and not pooled:
        return f"{label} (integrated, uses system RAM, no pool)"
    return f"{label} ({gpu.vram_total / _GIB:.1f}GiB VRAM)"


_DELEGATION_HINT = (
    'set [daemon] cgroup_parent = "auto" and run the daemon with `ballast service install` '
    "(systemd Delegate=yes), or point it at a cgroup subtree delegated to the daemon's user"
)


def _words(path: Path) -> list[str] | None:
    try:
        return path.read_text(encoding="utf-8").split()
    except OSError:
        return None


def _check_delegation(cgroup_root: Path, parent: str) -> DoctorCheck:  # noqa: PLR0911
    """Can the process driver create memory-accounted scopes under ``parent``?"""

    def check(status: CheckStatus, detail: str) -> DoctorCheck:
        return DoctorCheck("cgroup_delegation", status, detail)

    try:
        validate_cgroup_path(parent)
    except ValueError as exc:
        return check(CheckStatus.FAIL, f"invalid cgroup_parent {parent!r}: {exc}")
    directory = cgroup_root / parent.lstrip("/")
    if directory.is_dir():
        if not os.access(directory, os.W_OK | os.X_OK):
            return check(
                CheckStatus.WARN, f"{parent} is not writable by this user; " + _DELEGATION_HINT
            )
        if "memory" in (_words(directory / "cgroup.subtree_control") or []):
            return check(CheckStatus.OK, f"{parent} is writable and delegates memory accounting")
        if "memory" not in (_words(directory / "cgroup.controllers") or []):
            return check(
                CheckStatus.WARN,
                f"the memory controller is not available in {parent}; " + _DELEGATION_HINT,
            )
        if _words(directory / "cgroup.procs"):
            return check(
                CheckStatus.WARN,
                f"{parent} has member processes, so memory accounting cannot be enabled for "
                "workload scopes (cgroup v2 no-internal-processes rule); use an empty subtree",
            )
        return check(CheckStatus.OK, f"{parent} is writable; memory accounting will be enabled")
    ancestor = directory.parent
    while ancestor != cgroup_root and not ancestor.is_dir():
        ancestor = ancestor.parent
    shown = "/" + str(ancestor.relative_to(cgroup_root)).removeprefix(".")
    if not ancestor.is_dir() or not os.access(ancestor, os.W_OK | os.X_OK):
        return check(
            CheckStatus.WARN,
            f"{parent} does not exist and {shown} is not writable by this user; "
            + _DELEGATION_HINT,
        )
    if "memory" not in (_words(ancestor / "cgroup.subtree_control") or []):
        return check(
            CheckStatus.WARN,
            f"{parent} does not exist and {shown} does not delegate the memory controller; "
            + _DELEGATION_HINT,
        )
    return check(CheckStatus.OK, f"{parent} will be created under writable {shown}")


_AUTO_HINT = (
    "install the daemon as a service with `ballast service install` (Delegate=yes), "
    "or set an explicit cgroup_parent"
)


def _check_auto_delegation(  # noqa: PLR0911 - one return per diagnosis
    cgroup_root: Path, proc_root: Path, uid: int
) -> DoctorCheck:
    """``cgroup_parent = "auto"``: check the delegated subtree the service gets.

    Inside the service (e.g. ``GET /doctor``) this is the daemon's own cgroup;
    from a shell it is the cgroup systemd creates for ``ballastd.service``.
    """

    def check(status: CheckStatus, detail: str) -> DoctorCheck:
        return DoctorCheck("cgroup_delegation", status, detail)

    try:
        own = read_self_cgroup(proc_root)
    except BallastError as exc:
        return check(CheckStatus.WARN, f"auto: {exc}")
    leaf = own.rpartition("/")[2]
    if leaf in (SUPERVISOR_LEAF, SERVICE_UNIT):
        try:
            resolved = resolve_auto(cgroup_root, proc_root)
        except BallastError as exc:
            return check(CheckStatus.WARN, f"auto: {exc}")
        problem = workloads_problem(cgroup_root, resolved.base)
        if problem is not None:
            return check(CheckStatus.WARN, f"auto: {problem}; {_AUTO_HINT}")
        return check(
            CheckStatus.OK,
            f"auto -> {resolved.parent} (delegated to the running daemon; "
            "memory accounting available)",
        )
    expected = service_cgroup(uid)
    parent = f"{expected}/{WORKLOADS_LEAF}"
    directory = cgroup_root / expected.lstrip("/")
    if directory.is_dir():
        if not os.access(directory, os.W_OK | os.X_OK):
            return check(
                CheckStatus.WARN,
                f"auto: {expected} exists but is not writable by this user (missing "
                f"Delegate=yes?); {_AUTO_HINT}",
            )
        if "memory" not in (_words(directory / "cgroup.controllers") or []):
            return check(
                CheckStatus.WARN,
                f"auto: the memory controller is not delegated to {expected}; {_AUTO_HINT}",
            )
        problem = workloads_problem(cgroup_root, delegation_base(expected))
        if problem is not None:
            return check(CheckStatus.WARN, f"auto: {problem}; {_AUTO_HINT}")
        return check(
            CheckStatus.OK,
            f"auto -> {parent} ({expected} is delegated to this user with memory accounting)",
        )
    slice_dir = directory.parent
    if uid != 0 and not slice_dir.is_dir():
        slice_dir = slice_dir.parent  # app.slice appears with the first user app
    shown = "/" + str(slice_dir.relative_to(cgroup_root)).removeprefix(".")
    usable = slice_dir.is_dir() and "memory" in (_words(slice_dir / "cgroup.controllers") or [])
    if usable and uid != 0 and not os.access(slice_dir, os.W_OK | os.X_OK):
        usable = False
    if not usable:
        return check(
            CheckStatus.WARN,
            f"auto: no writable, memory-capable systemd manager cgroup at {shown} for uid "
            f"{uid}; " + _AUTO_HINT,
        )
    return check(
        CheckStatus.OK,
        f"auto -> {parent} once {SERVICE_UNIT} runs (systemd delegates {expected}; "
        f"{shown} offers memory accounting)",
    )


def _config_error(exc: BallastError | ValidationError) -> str:
    if isinstance(exc, ValidationError):
        first = exc.errors(include_url=False)[0]
        where = ".".join(str(part) for part in first["loc"]) or "<root>"
        return f"{exc.error_count()} validation error(s); first: {where}: {first['msg']}"
    return str(exc)


def _check_state(db: Path, system: str) -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []
    if db.is_symlink():
        return [DoctorCheck("state_store", CheckStatus.FAIL, f"{db} is a symlink; refusing it")]
    if not db.exists():
        return [DoctorCheck("state_store", CheckStatus.OK, f"{db} not created yet")]
    try:
        with StateStore.open(db, read_only=True) as store:
            checks.append(
                DoctorCheck(
                    "state_store",
                    CheckStatus.OK,
                    f"schema v{store.schema_version}, {len(store.list_workloads())} workload(s)",
                )
            )
    except BallastError as exc:
        checks.append(DoctorCheck("state_store", CheckStatus.FAIL, f"{exc.code}: {exc}"))
    if system == "win32":
        return checks
    try:
        mode = db.parent.stat().st_mode
    except OSError as exc:
        checks.append(DoctorCheck("state_permissions", CheckStatus.FAIL, str(exc)))
    else:
        if mode & (stat.S_IWGRP | stat.S_IWOTH):
            checks.append(
                DoctorCheck(
                    "state_permissions",
                    CheckStatus.WARN,
                    f"{db.parent} is group/world-writable; use mode 0700",
                )
            )
        else:
            checks.append(
                DoctorCheck("state_permissions", CheckStatus.OK, "not group/world-writable")
            )
    return checks


def _check_pressure_guard(probe: HostPressureProbe, limits: AdvancedSettings) -> DoctorCheck:
    """What holds admissions back on macOS, and whether its figures can be read."""

    def check(status: CheckStatus, detail: str) -> DoctorCheck:
        return DoctorCheck("pressure_guard", status, detail)

    if not limits.macos_guard:
        return check(
            CheckStatus.WARN,
            "macOS has no PSI, and the macOS memory pressure guard is off "
            "(macos_guard): nothing refuses new work while this Mac is short of memory",
        )
    levels = " and ".join(
        f"'{level}'"
        for level, refused in (
            ("warning", limits.macos_refuse_at_warning),
            ("critical", limits.macos_refuse_at_critical),
        )
        if refused
    )
    said = (
        "macOS has no PSI; the macOS memory pressure guard is active instead. Limits: "
        f"refuse at the kernel's pressure level {levels}, "
        f"compressor segments {limits.macos_segments_percent:g}%, swap "
        f"{limits.macos_swap_used_percent:g}% of memory, {limits.macos_swapfiles} swap files, "
        f"swap-out {limits.macos_swapout_bytes_per_s / 2**20:g} MiB/s, "
        f"{limits.macos_vm_free_bytes / _GIB:g} GiB free disk for swap. "
        "`ballast status` shows the limits in force in a running daemon."
    )
    try:
        found = probe.read_host_pressure()
    except (BallastError, OSError, ValueError) as exc:
        return check(CheckStatus.WARN, f"{said} It cannot read this host ({type(exc).__name__}).")
    if found.unsupported:
        said += f" Not offered by this macOS: {', '.join(found.unsupported)}."
    if found.errors:
        broken = "; ".join(f"{name}: {why}" for name, why in sorted(found.errors.items()))
        return check(CheckStatus.WARN, f"{said} Cannot be read: {broken}.")
    return check(CheckStatus.OK, said)


def run_doctor(  # noqa: PLR0912, PLR0915 - a flat list of independent checks
    detector: HardwareDetector | None = None,
    *,
    config_path: Path | None = None,
    config: DaemonConfig | None = None,
    state_path: Path | None = None,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    uid: int | None = None,
    system: str | None = None,
    pressure: HostPressureProbe | None = None,
) -> DoctorReport:
    """Run every check. ``config`` (an already-loaded config, e.g. the daemon's own)
    takes precedence over ``config_path``. ``system`` defaults to :data:`sys.platform`;
    off Linux the Linux-only checks are reported as unavailable, never crash."""
    system = sys.platform if system is None else system
    linux = system.startswith("linux")
    checks: list[DoctorCheck] = []
    if system == "darwin":
        checks.append(
            DoctorCheck(
                "platform",
                CheckStatus.OK,
                "darwin: the 'process' driver runs workloads in process groups (ps, vm_stat); "
                "the 'fake' driver never launches any; the 'demo' driver and docker workloads "
                "need Linux",
            )
        )
    elif system == "win32":
        checks.append(
            DoctorCheck(
                "platform",
                CheckStatus.OK,
                "win32: the daemon runs natively with the 'process' driver (job objects; "
                "workloads end when the daemon exits) and the 'fake' driver; docker workloads, "
                "the 'demo' driver and Unix sockets are not available",
            )
        )
    elif not linux:
        checks.append(
            DoctorCheck(
                "platform",
                CheckStatus.WARN,
                f"{system}: the ballastd daemon's process and demo drivers need Linux "
                f"(cgroup v2, PSI, /proc); {hostos.CLIENT_HINT}",
            )
        )
    detector = detector or HardwareDetector(proc_root, system=system)
    report: HardwareReport | None = None
    try:
        report = detector.detect()
    except (BallastError, OSError, ValueError) as exc:
        checks.append(DoctorCheck("hardware", CheckStatus.FAIL, f"detection failed: {exc}"))

    if report is not None:
        pools = ", ".join(f"{p.id}={p.capacity_bytes / _GIB:.1f}GiB" for p in report.topology.pools)
        kind = "unified memory (UMA)" if report.topology.is_unified else "discrete GPU (split)"
        checks.append(DoctorCheck("memory", CheckStatus.OK, f"{kind}: {pools}"))
        gpus = ", ".join(describe_gpu(g) for g in report.gpus)
        checks.append(DoctorCheck("gpus", CheckStatus.OK, gpus or "none detected"))

    if report is not None and not linux:
        absent = [
            ("psi", "memory PSI"),
            ("cgroup_v2", "cgroup v2"),
            ("dmem", "the dmem controller"),
        ]
        if system == "darwin":
            del absent[0]
        for name, what in absent:
            detail = f"{what} is Linux-only; unavailable on {system}"
            if name == "psi" and system == "win32":
                detail += (
                    ". Admission respects the commit limit of Windows ([advanced] commit_guard)"
                )
            checks.append(DoctorCheck(name, CheckStatus.WARN, detail))
        checks.extend(DoctorCheck("detector", CheckStatus.WARN, w) for w in report.warnings)
    elif report is not None:
        checks.append(
            DoctorCheck("psi", CheckStatus.OK, "memory PSI readable")
            if report.psi
            else DoctorCheck(
                "psi", CheckStatus.WARN, "memory PSI unavailable; the thrash guard fails closed"
            )
        )
        checks.append(
            DoctorCheck("cgroup_v2", CheckStatus.OK, "unified hierarchy mounted")
            if report.cgroup_v2
            else DoctorCheck(
                "cgroup_v2",
                CheckStatus.FAIL,
                "cgroup v2 not mounted; the process driver cannot verify release",
            )
        )
        checks.append(
            DoctorCheck("dmem", CheckStatus.OK, "dmem controller available")
            if report.dmem
            else DoctorCheck(
                "dmem", CheckStatus.WARN, "dmem controller unavailable (no per-device accounting)"
            )
        )
        checks.extend(DoctorCheck("detector", CheckStatus.WARN, w) for w in report.warnings)

    cfg = config
    if cfg is None and config_path is not None:
        try:
            cfg = load_config(config_path)
        except (BallastError, ValidationError) as exc:
            checks.append(DoctorCheck("config", CheckStatus.FAIL, _config_error(exc)))

    if system == "darwin":
        limits = AdvancedSettings()
        if cfg is not None:
            limits = AdvancedBook(cfg.advanced, Path(cfg.state_dir)).current
        checks.append(_check_pressure_guard(pressure or MacosPressureProbe(), limits))

    options = cfg.daemon if cfg is not None else DaemonOptions()
    if system == "win32" and hostos.is_packaged_windows_python():
        status = CheckStatus.FAIL if options.driver == "process" else CheckStatus.WARN
        checks.append(DoctorCheck("python", status, hostos.PACKAGED_PYTHON_PROBLEM))
    if not linux:
        served = ("process", "fake") if system == "darwin" else ()
        docker = [w.name for w in cfg.workloads if w.launch.driver == "docker"] if cfg else []
        if cfg is not None and system == "win32":
            problem = windows_problem(cfg, options.driver)
            checks.append(
                DoctorCheck(
                    "platform_config",
                    CheckStatus.OK if problem is None else CheckStatus.FAIL,
                    problem or f"the {options.driver!r} driver can be served on win32",
                )
            )
        elif cfg is not None and options.driver not in served:
            checks.append(
                DoctorCheck(
                    "platform_config",
                    CheckStatus.FAIL,
                    f"this config (driver {options.driver!r}) cannot be served on {system}: "
                    "run the daemon on Linux"
                    + (f" (drivers that run here: {', '.join(served)})" if served else ""),
                )
            )
        elif cfg is not None:
            checks.append(
                DoctorCheck(
                    "platform_config",
                    CheckStatus.OK,
                    f"the {options.driver!r} driver can be served on {system}"
                    + (" (leases only; no launches)" if options.driver == "fake" else ""),
                )
            )
            if docker and options.driver == "process":
                checks.append(
                    DoctorCheck(
                        "docker_workloads",
                        CheckStatus.WARN,
                        f"docker workloads cannot be launched on {system}: {', '.join(docker)}",
                    )
                )
    elif options.driver == "process" and options.cgroup_parent == "auto":
        checks.append(
            _check_auto_delegation(
                cgroup_root, proc_root, hostos.getuid("doctor") if uid is None else uid
            )
        )
    elif options.driver == "process":
        checks.append(_check_delegation(cgroup_root, options.cgroup_parent))
    else:
        checks.append(
            DoctorCheck(
                "cgroup_delegation",
                CheckStatus.OK,
                f"not needed by the {options.driver!r} driver",
            )
        )

    if cfg is not None:
        checks.append(
            DoctorCheck("config", CheckStatus.OK, f"{len(cfg.workloads)} workload profile(s)")
        )
        if report is not None:
            detected = {p.kind: p.capacity_bytes for p in report.topology.pools}
            for pool in cfg.topology.pools:
                if pool.kind is PoolKind.VRAM:
                    continue
                host_bytes = detected.get(PoolKind.UNIFIED) or detected.get(PoolKind.RAM)
                if host_bytes is not None and pool.capacity_bytes > host_bytes:
                    checks.append(
                        DoctorCheck(
                            "config_capacity",
                            CheckStatus.WARN,
                            f"pool {pool.id} declares {pool.capacity_bytes} bytes; host has "
                            f"{host_bytes}",
                        )
                    )
        if state_path is None:
            state_path = Path(cfg.state_dir) / DB_FILENAME
    if state_path is not None:
        checks.extend(_check_state(state_path, system))

    return DoctorReport(tuple(checks), hardware_summary(report) if report is not None else None)
