"""Cgroup containment and procfs identity."""

import os
from pathlib import Path

from ballastd.errors import ProbeError, ScopeGone
from ballastd.lease import ProcessIdentity, validate_cgroup_path
from ballastd.probes.linux_uma import LinuxUMAProbe, count, reading
from ballastd.probes.protocol import DmemRegion, WorkloadUsage


class CgroupV2Probe:
    def __init__(self, cgroup_root: Path = Path("/sys/fs/cgroup"), proc_root: Path = Path("/proc")):
        self.root = Path(cgroup_root).resolve()
        self.proc = LinuxUMAProbe(proc_root)

    def path(self, group: str) -> Path:
        with reading("cgroup path"):
            path = self.root / validate_cgroup_path(group)[1:]
            if path.resolve() != path:
                raise ProbeError("symlink in cgroup path")
            return path

    def file(self, group: str, name: str) -> Path:
        path = self.path(group) / name
        if "/" in name or name in (".", "..") or path.is_symlink():
            raise ProbeError("invalid cgroup file")
        return path

    def read_pids(self, cgroup_path: str) -> tuple[int, ...]:
        with reading("cgroup.procs"):
            return tuple(
                count(v) for v in self.file(cgroup_path, "cgroup.procs").read_text().split()
            )

    def scope_pids(self, group: str) -> tuple[int, ...]:
        """Include delegated subgroups when requesting a graceful shutdown."""
        with reading("scope membership"):
            pids = set(self.read_pids(group))
            for entry in self.path(group).iterdir():
                if entry.is_dir():
                    pids.update(self.scope_pids(f"{group}/{entry.name}"))
            return tuple(sorted(pids))

    def scope_removed(self, group: str) -> bool:
        """Confirm removal via a successful listing in a mounted v2 hierarchy."""
        with reading("scope removal"):
            path = self.path(group)
            if not self.available:
                raise ProbeError("cgroup v2 unavailable")
            parent = self.root
            for component in path.relative_to(self.root).parts:
                if component not in {entry.name for entry in parent.iterdir()}:
                    return True
                parent /= component
            return False

    def is_populated(self, cgroup_path: str) -> bool:
        with reading("cgroup.events"):
            if self.read_pids(cgroup_path):
                return True
            events = dict(
                line.split()
                for line in self.file(cgroup_path, "cgroup.events").read_text().splitlines()
            )
            if events["populated"] not in ("0", "1"):
                raise ProbeError("invalid populated flag")
            return events["populated"] == "1"

    def is_drained(self, cgroup_path: str) -> bool:
        return not self.is_populated(cgroup_path)

    def read_memory_current(self, cgroup_path: str) -> int:
        with reading("memory.current"):
            return count(self.file(cgroup_path, "memory.current").read_text().strip())

    def read_workload_usage(self, workload_id: str, cgroup_path: str) -> WorkloadUsage:
        """``memory.current`` of the scope; :class:`ScopeGone` only on confirmed removal."""
        try:
            with reading("workload usage"):
                return WorkloadUsage.model_validate(
                    {
                        "workload_id": workload_id,
                        "cgroup_path": cgroup_path,
                        "usage": {"host": self.read_memory_current(cgroup_path)},
                        "populated": self.is_populated(cgroup_path),
                    }
                )
        except ProbeError as exc:
            try:
                gone = self.scope_removed(cgroup_path)
            except ProbeError:
                gone = False
            if gone:
                raise ScopeGone(f"cgroup {cgroup_path} no longer exists") from exc
            raise

    def delegate_memory(self, group: str) -> None:
        """Ensure ``group`` exists and enables the memory controller for its children.

        Without it a workload scope has no ``memory.current`` and its usage can
        never be observed (which fails every sweep closed).
        """
        with reading("cgroup delegation"):
            self.path(group).mkdir(parents=True, exist_ok=True)
            control = self.file(group, "cgroup.subtree_control")
            if "memory" in control.read_text().split():
                return
            if "memory" not in self.file(group, "cgroup.controllers").read_text().split():
                raise ProbeError(f"the memory controller is not delegated to {group}")
            control.write_text("+memory")

    def remove_scope(self, group: str) -> None:
        """Remove an empty, unpopulated scope directory (cgroup files are virtual)."""
        with reading("scope removal"):
            if self.is_populated(group):
                raise ProbeError(f"{group} is still populated")
            self.path(group).rmdir()

    @property
    def available(self) -> bool:
        return (self.root / "cgroup.controllers").is_file()

    @property
    def has_dmem(self) -> bool:
        with reading("cgroup.controllers"):
            return (self.root / "dmem.capacity").is_file() or (
                self.available and "dmem" in (self.root / "cgroup.controllers").read_text().split()
            )

    def discover_dmem_regions(self) -> tuple[DmemRegion, ...]:
        if not self.has_dmem:
            return ()
        with reading("dmem.capacity"):
            rows = (self.root / "dmem.capacity").read_text().splitlines()
            regions = []
            for row in rows:
                name, size = row.split()
                regions.append(DmemRegion(name=name, capacity_bytes=count(size)))
            return tuple(regions)

    def _stat(self, pid: int) -> tuple[str, int, int]:
        with reading("process stat"):
            raw = (self.proc.root / str(int(pid)) / "stat").read_bytes()
            prefix, sep, tail = raw.rpartition(b") ")
            if pid <= 0 or not sep or not prefix.startswith(f"{pid} (".encode()):
                raise ProbeError("invalid stat")
            fields = tail.decode("ascii").split()
            return fields[0], count(fields[19]), count(fields[21]) * os.sysconf("SC_PAGE_SIZE")

    def read_rss(self, pid: int) -> int:
        return self._stat(pid)[2]

    def read_start_time(self, pid: int) -> int:
        return self._stat(pid)[1]

    def process_group_path(self, pid: int) -> str:
        with reading("process cgroup"):
            rows = (self.proc.root / str(int(pid)) / "cgroup").read_text().splitlines()
            (group,) = [s[3:] for s in rows if s.startswith("0::")]
            self.path(group)
            return group

    def group_of_pid(self, pid: int) -> str | None:
        """The cgroup of ``pid``, or ``None`` if the process no longer exists."""
        try:
            return self.process_group_path(pid)
        except ProbeError as exc:
            if isinstance(exc.__cause__, FileNotFoundError | ProcessLookupError):
                return None
            raise

    def identity(self, pid: int) -> ProcessIdentity:
        with reading("process identity"):
            ticks = self.read_start_time(pid)
            process = ProcessIdentity(
                pid=pid,
                start_time_ticks=ticks,
                boot_id=self.proc.read_boot_id(),
                cgroup_path=self.process_group_path(pid),
            )
            if not self.is_alive(process):
                raise ProbeError("process changed during inspection")
            return process

    def is_alive(self, process: ProcessIdentity) -> bool:
        if self.proc.read_boot_id() != process.boot_id:
            return False
        try:
            state, ticks, _ = self._stat(process.pid)
        except ProbeError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                return False
            raise
        return ticks == process.start_time_ticks and state not in ("Z", "X", "x")
