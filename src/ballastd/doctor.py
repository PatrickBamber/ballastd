"""``ballast doctor``: read-only host and installation health checks.

Nothing here writes to the host: it reads ``/proc``, ``/sys`` (and GPU
telemetry), optionally validates a config file and opens the state store
read-only.
"""

from __future__ import annotations

import os
import stat
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ballastd.config import load_config
from ballastd.errors import BallastError
from ballastd.probes import HardwareDetector, HardwareReport
from ballastd.store import DB_FILENAME, StateStore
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
                "pci_bus_id": g.pci_bus_id,
                "vram_total_bytes": g.vram_total,
                "vram_used_bytes": g.vram_used,
                "gtt_total_bytes": g.gtt_total,
            }
            for g in report.gpus
        ],
        "warnings": list(report.warnings),
    }


def _own_cgroup(proc_root: Path) -> str | None:
    try:
        rows = (proc_root / "self/cgroup").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    unified = [r[3:] for r in rows if r.startswith("0::")]
    return unified[0] if unified else None


def _check_state(db: Path) -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []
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


def run_doctor(  # noqa: PLR0912 - a flat list of independent checks
    detector: HardwareDetector | None = None,
    *,
    config_path: Path | None = None,
    state_path: Path | None = None,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> DoctorReport:
    checks: list[DoctorCheck] = []
    detector = detector or HardwareDetector(proc_root)
    report: HardwareReport | None = None
    try:
        report = detector.detect()
    except (BallastError, OSError, ValueError) as exc:
        checks.append(DoctorCheck("hardware", CheckStatus.FAIL, f"detection failed: {exc}"))

    if report is not None:
        pools = ", ".join(f"{p.id}={p.capacity_bytes / _GIB:.1f}GiB" for p in report.topology.pools)
        kind = "unified memory (UMA)" if report.topology.is_unified else "discrete GPU (split)"
        checks.append(DoctorCheck("memory", CheckStatus.OK, f"{kind}: {pools}"))
        gpus = ", ".join(
            f"{g.vendor.value}:{g.index} ({g.vram_total / _GIB:.1f}GiB)" for g in report.gpus
        )
        checks.append(DoctorCheck("gpus", CheckStatus.OK, gpus or "none detected"))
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

    own = _own_cgroup(proc_root)
    if own is None:
        checks.append(DoctorCheck("cgroup_delegation", CheckStatus.WARN, "own cgroup unknown"))
    else:
        directory = cgroup_root / own.lstrip("/")
        if os.access(directory, os.W_OK):
            checks.append(DoctorCheck("cgroup_delegation", CheckStatus.OK, f"{own} is writable"))
        else:
            checks.append(
                DoctorCheck(
                    "cgroup_delegation",
                    CheckStatus.WARN,
                    f"{own} is not writable; the process driver needs a delegated subtree "
                    "(e.g. a systemd unit with Delegate=yes)",
                )
            )

    if config_path is not None:
        try:
            cfg = load_config(config_path)
        except (BallastError, ValidationError) as exc:
            checks.append(DoctorCheck("config", CheckStatus.FAIL, str(exc).splitlines()[0]))
        else:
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
        checks.extend(_check_state(state_path))

    return DoctorReport(tuple(checks), hardware_summary(report) if report is not None else None)
