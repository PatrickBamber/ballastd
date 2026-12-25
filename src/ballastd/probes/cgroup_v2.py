"""Cgroup containment and procfs identity.

Release semantics on a real cgroup v2 host
------------------------------------------

Once every process of a scope has exited (``cgroup.events`` ``populated 0``),
``memory.current`` is often still non-zero: kernel objects allocated on the
workload's behalf (dentries, inodes and other slab, per-CPU charge caches)
stay charged until they are reclaimed or the scope is removed, which
reparents them. That residual belongs to no process and is not workload
memory, so it must not block release. Clean, disk-backed page cache
(binaries, libraries, model weights read from disk) also stays charged after
exit: the kernel only drops it under pressure, and ``MemAvailable`` already
counts it as available, so it does not block release either. Usage is the
scope's *working set*, ``max(0, memory.current - inactive_file - active_file)``,
so page cache is never reported as usage (see
:class:`~ballastd.probes.protocol.ScopeMemory`). User pages that cannot simply
be dropped keep the scope :attr:`~ScopeState.PINNED` (fail closed):
anonymous memory, tmpfs, ``/dev/shm`` and memfds (``shmem``), ramfs and
mlocked pages (``unevictable``), more than 1 MiB of dirty or under-writeback page
cache, swapped or zswap copies (which ``memory.current`` does not include), hugetlb pages
and device (``dmem``) memory.

A scope whose directory is gone is :attr:`~ScopeState.REMOVED` only when the
read failed with ``ENOENT`` *and* a listing of its ancestors from the mounted
hierarchy root confirms the absence; ``EACCES``/``EPERM``, a missing mount or
any other I/O error keeps raising :class:`~ballastd.errors.ProbeError`.
"""

import os
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from ballastd.errors import ProbeError, ScopeGone
from ballastd.lease import ProcessIdentity, validate_cgroup_path
from ballastd.probes.linux_uma import LinuxUMAProbe, count, reading
from ballastd.probes.protocol import ScopeMemory, ScopeState, WorkloadUsage

#: ``memory.stat`` counters of user pages that dropping clean caches cannot
#: free; each must be present (fail closed). ``file`` is deliberately absent:
#: beyond these subsets it is clean, reclaimable disk cache.
_USER_PAGES = ("anon", "shmem", "unevictable", "file_dirty", "file_writeback")
_UNWRITTEN = ("file_dirty", "file_writeback")
#: Up to this much page cache that is not written to disk yet does not block release. The
#: last line of a log would otherwise do so for up to half a minute, until the kernel writes
#: it. It is always a file on disk (tmpfs is ``shmem``, ramfs ``unevictable``), and
#: ``MemAvailable`` already counts it.
_UNWRITTEN_IGNORED = 1024**2
#: Optional ``memory.stat`` counters of user pages held in compressed or swap
#: cache form (present depending on kernel configuration).
_SWAPPED_PAGES = ("zswap", "zswapped", "swapcached")

_T = TypeVar("_T")


def _rmdir_tree(path: Path) -> None:
    """Remove an empty cgroup and its child cgroups, bottom-up.

    In cgroupfs every directory is a cgroup and interface files need no
    unlinking. A child that vanishes concurrently is skipped.
    """
    for entry in path.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            try:
                _rmdir_tree(entry)
            except FileNotFoundError:
                continue
    path.rmdir()


def _not_found(exc: BaseException) -> bool:
    """True iff ``exc`` was caused by ``ENOENT``/``ESRCH`` (never ``EACCES``/``EPERM``/``EIO``)."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, FileNotFoundError | ProcessLookupError):
            return True
        seen = seen.__cause__
    return False


def _read_at(directory: int, name: str) -> bytes:
    with os.fdopen(os.open(name, os.O_RDONLY, dir_fd=directory), "rb") as file:
        return file.read()


def _pss_anon(rollup: bytes) -> int:
    for line in rollup.decode("ascii").splitlines():
        key, _, raw = line.partition(":")
        if key == "Pss_Anon":
            value, unit = raw.split()
            if unit != "kB":
                raise ValueError(key)
            return count(value) * 1024
    raise KeyError("Pss_Anon")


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

    def read_cgroup_inode(self, cgroup_path: str) -> int:
        """Identifies the cgroup itself: another one created at the same path has another.

        On cgroupfs this is the cgroup id, which is not reused while the host is up.
        """
        with reading("cgroup identity"):
            return self.path(cgroup_path).stat().st_ino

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
        """No process remains: the scope is unpopulated or confirmed removed."""
        return self._unless_removed(
            cgroup_path, lambda: not self.is_populated(cgroup_path), removed=True
        )

    def read_memory_current(self, cgroup_path: str) -> int:
        with reading("memory.current"):
            return count(self.file(cgroup_path, "memory.current").read_text().strip())

    def read_memory_stat(self, cgroup_path: str) -> dict[str, int]:
        with reading("memory.stat"):
            rows = self.file(cgroup_path, "memory.stat").read_text().splitlines()
            stat: dict[str, int] = {}
            for row in rows:
                key, value = row.split()
                if key in stat:
                    raise ValueError(f"duplicate memory.stat key {key}")
                stat[key] = count(value)
            return stat

    def read_scope_memory(self, cgroup_path: str) -> ScopeMemory:
        """``memory.current`` and the page cache in it.

        An unreadable ``memory.stat``, or one without the counters, is not an
        error: how much of ``memory.current`` is in use is then not known.
        """
        current = self.read_memory_current(cgroup_path)
        try:
            stat = self.read_memory_stat(cgroup_path)
            cache: int | None = stat["inactive_file"] + stat["active_file"]
        except (ProbeError, KeyError):
            stat, cache = {}, None
        with reading("scope memory"):
            return ScopeMemory(
                current_bytes=current,
                page_cache_bytes=cache,
                mapped_file_bytes=stat.get("file_mapped", 0),
                swapped_bytes=self._swapped(cgroup_path, stat) if stat else None,
            )

    def _swapped(self, cgroup_path: str, stat: dict[str, int]) -> int | None:
        """``memory.swap.current`` without the pages that are in memory as well: read back
        and still in swap, or compressed by zswap."""
        try:
            with reading("memory.swap.current"):
                swap = count(self.file(cgroup_path, "memory.swap.current").read_text().strip())
        except ProbeError:
            return None
        return max(0, swap - stat.get("swapcached", 0) - stat.get("zswap", 0))

    def pinned_pages(self, cgroup_path: str) -> dict[str, int]:
        """Non-zero user-page counters still charged to the scope (empty: none).

        Kernel-only accounting (``kernel``, ``slab*``, ``percpu``, ``sock``,
        ``kernel_stack``, ``pagetables``, ``vmalloc``) and clean disk-backed
        page cache (``file`` outside ``shmem``/``unevictable``/dirty/writeback), also
        up to ``_UNWRITTEN_IGNORED`` that is dirty or being written,
        are deliberately ignored: both are reclaimable and owned by no process.
        Raises if a required counter is missing or any source is unreadable.
        """
        with reading("scope user pages"):
            stat = self.read_memory_stat(cgroup_path)
            pinned = {key: stat[key] for key in _USER_PAGES if stat[key]}
            if sum(stat[key] for key in _UNWRITTEN) <= _UNWRITTEN_IGNORED:
                pinned = {key: used for key, used in pinned.items() if key not in _UNWRITTEN}
            pinned.update({key: stat[key] for key in _SWAPPED_PAGES if stat.get(key)})
            # An explicit listing (``Path.glob`` would swallow EACCES/EIO).
            names = sorted(
                entry.name for entry in self.path(cgroup_path).iterdir() if not entry.is_dir()
            )
            for name in names:
                if name == "memory.swap.current" or (
                    name.startswith("hugetlb.") and name.endswith(".current")
                ):
                    if used := count(self.file(cgroup_path, name).read_text().strip()):
                        pinned[name] = used
                elif name == "dmem.current":
                    for row in self.file(cgroup_path, name).read_text().splitlines():
                        region, value = row.split()
                        if used := count(value):
                            pinned[f"dmem.current {region}"] = used
            return pinned

    def scope_state(self, cgroup_path: str) -> ScopeState:
        """Classify what the scope still holds (see :class:`ScopeState`); fail closed."""
        return self._unless_removed(
            cgroup_path, lambda: self._inspect(cgroup_path)[0], removed=ScopeState.REMOVED
        )

    def _inspect(self, cgroup_path: str) -> tuple[ScopeState, ScopeMemory]:
        """State and memory of an existing scope.

        Membership is read first: an unpopulated scope cannot be re-entered, so
        the counters read afterwards describe a settled scope. User pages are
        always inspected, even at ``memory.current == 0``, because swap,
        hugetlb and ``dmem`` charges are not part of ``memory.current``.
        """
        with reading("scope state"):
            populated = self.is_populated(cgroup_path)
            used = self.read_scope_memory(cgroup_path)
            if populated:
                return ScopeState.POPULATED, used
            if self.pinned_pages(cgroup_path):
                return ScopeState.PINNED, used
            return ScopeState.RELEASED, used

    def _unless_removed(self, cgroup_path: str, read: Callable[[], _T], *, removed: _T) -> _T:
        """``read()``, or ``removed`` iff it failed because the scope is confirmed gone."""
        try:
            return read()
        except ProbeError as exc:
            if _not_found(exc) and self._confirmed_removed(cgroup_path):
                return removed
            raise

    def _confirmed_removed(self, cgroup_path: str) -> bool:
        try:
            return self.scope_removed(cgroup_path)
        except ProbeError:
            return False

    def read_workload_usage(self, workload_id: str, cgroup_path: str) -> WorkloadUsage:
        """Working set of the scope; :class:`ScopeGone` only on confirmed removal.

        An empty scope holding no user pages reports zero: its kernel-only
        residual is not workload memory (see :class:`ScopeState`). One whose
        page cache is not known reports nothing, so its charge stays owed.
        """
        try:
            state, memory = self._inspect(cgroup_path)
        except ProbeError as exc:
            if _not_found(exc) and self._confirmed_removed(cgroup_path):
                raise ScopeGone(f"cgroup {cgroup_path} no longer exists") from exc
            raise
        usage = {} if memory.page_cache_bytes is None else {"host": memory.working_set}
        with reading("workload usage"):
            return WorkloadUsage.model_validate(
                {
                    "workload_id": workload_id,
                    "cgroup_path": cgroup_path,
                    "usage": {"host": 0} if state is ScopeState.RELEASED else usage,
                    "mapped_file_bytes": memory.mapped_file_bytes,
                    "swapped_bytes": memory.swapped_bytes,
                    "populated": state is ScopeState.POPULATED,
                }
            )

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
        """Remove a :attr:`~ScopeState.RELEASED` scope directory; idempotent.

        ``rmdir`` succeeds on any unpopulated cgroup and reparents whatever is
        still charged to it, so a scope that pins user pages is never removed
        here: that would hide its memory from release verification.
        """
        state = self.scope_state(group)
        if state is ScopeState.REMOVED:
            return
        if state is not ScopeState.RELEASED:
            raise ProbeError(f"{group} is {state.value}; refusing to remove it")
        # ``populated`` and ``memory.stat`` are hierarchical, so RELEASED covers
        # every sub-cgroup the workload made; those must go first (else EBUSY).
        try:
            with reading("scope removal"):
                _rmdir_tree(self.path(group))
        except ProbeError as exc:
            if _not_found(exc) and self._confirmed_removed(group):
                return  # removed concurrently
            raise

    @property
    def available(self) -> bool:
        return (self.root / "cgroup.controllers").is_file()

    @property
    def has_dmem(self) -> bool:
        with reading("cgroup.controllers"):
            return (self.root / "dmem.capacity").is_file() or (
                self.available and "dmem" in (self.root / "cgroup.controllers").read_text().split()
            )

    @staticmethod
    def _parse_stat(pid: int, raw: bytes) -> tuple[str, int]:
        prefix, sep, tail = raw.rpartition(b") ")
        if pid <= 0 or not sep or not prefix.startswith(f"{pid} (".encode()):
            raise ProbeError("invalid stat")
        fields = tail.decode("ascii").split()
        return fields[0], count(fields[19])

    def _stat(self, pid: int) -> tuple[str, int]:
        with reading("process stat"):
            return self._parse_stat(pid, (self.proc.root / str(int(pid)) / "stat").read_bytes())

    def read_process_usage(self, pid: int, start_time_ticks: int) -> int:
        """``Pss_Anon`` of one process instance: its share of the anonymous memory it maps.

        ``RssAnon`` would count pages a fork still shares (copy on write) once in
        every process; proportional shares never add up to more than exists. File
        and shared-memory pages are left out, as other processes may use them too.

        Everything is read through one descriptor of ``/proc/<pid>``, which never
        leads to a later process with the same PID, and the identity is checked
        again afterwards. :class:`ScopeGone` if this instance has ended; any other
        failure (``smaps_rollup`` needs ptrace access, i.e. usually the same user)
        raises :class:`ProbeError`: unknown memory must not be credited.
        """
        gone = ScopeGone(f"process {pid} no longer exists")
        try:
            with reading("process memory"):
                proc = os.open(self.proc.root / str(int(pid)), os.O_RDONLY | os.O_DIRECTORY)
                try:
                    self._require_instance(proc, pid, start_time_ticks, gone)
                    used = _pss_anon(_read_at(proc, "smaps_rollup"))
                    self._require_instance(proc, pid, start_time_ticks, gone)
                finally:
                    os.close(proc)
                return used
        except ProbeError as exc:
            if _not_found(exc):
                raise gone from exc
            raise

    def _require_instance(self, proc: int, pid: int, ticks: int, gone: ScopeGone) -> None:
        state, started = self._parse_stat(pid, _read_at(proc, "stat"))
        if started != ticks or state in ("Z", "X", "x"):
            raise gone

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
            state, ticks = self._stat(process.pid)
        except ProbeError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                return False
            raise
        return ticks == process.start_time_ticks and state not in ("Z", "X", "x")
