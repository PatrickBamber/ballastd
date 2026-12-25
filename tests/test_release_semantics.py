"""Release verification against real cgroup v2 semantics (fake cgroupfs in a temp dir).

Regression tests for two host findings:

* an empty, unpopulated scope keeps a kernel-only ``memory.current`` residual
  (``memory.stat``: ``kernel 4096``, no user pages) that used to block release
  forever and stall recovery for grace + kill timeout;
* a scope whose directory is already gone (``ENOENT``) with a dead process used
  to be "unverified" instead of released.

Every fail-closed path (live process, populated scope, user pages, permission,
mount and I/O errors) is checked alongside.
"""

from __future__ import annotations

import asyncio
import errno
import shutil
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from ballastd.drivers.process import ProcessDriver
from ballastd.errors import DriverError, ProbeError, ScopeGone
from ballastd.lease import ProcessIdentity
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import (
    Orchestrator,
    OrchestratorConfig,
    ProbeSweepSource,
    RecoveryOutcome,
    RecoveryReport,
    recover,
)
from ballastd.orchestrator.verify import ReleaseCheck, ReleaseVerifier
from ballastd.probes import CgroupV2Probe, ScopeState
from ballastd.probes.fake import FakeProbe
from ballastd.store import DB_FILENAME, StateStore
from ballastd.store.migrations import open_store
from tests.test_orchestrator_harness import GIB, UMA, ManualClock, spec
from tests.test_orchestrator_recovery import _starting

BOOT = "01234567-0123-0123-0123-0123456789ab"
PARENT = "/ballast"
MIB = 1024**2
RESIDUAL_STAT = (
    "anon 0\nfile 0\nkernel 4096\nkernel_stack 0\npagetables 0\npercpu 0\nsock 0\n"
    "vmalloc 0\nshmem 0\nzswap 0\nzswapped 0\nfile_mapped 0\n"
    "inactive_file 0\nactive_file 0\nfile_dirty 0\n"
    "file_writeback 0\nswapcached 0\nunevictable 0\nslab_reclaimable 4096\n"
    "slab_unreclaimable 0\nslab 4096\n"
)


def put(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value)


@pytest.fixture
def proc(tmp_path: Path) -> Path:
    root = tmp_path / "proc"
    put(root / "sys/kernel/random/boot_id", BOOT)
    return root


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A mounted-looking cgroup v2 root with a delegated ``/ballast`` parent."""
    cg = tmp_path / "cgroup"
    put(cg / "cgroup.controllers", "memory")
    (cg / "ballast").mkdir()
    return cg


@pytest.fixture(autouse=True)
def cgroupfs_rmdir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``rmdir`` of a cgroup succeeds with its (virtual) interface files present."""
    real = Path.rmdir

    def rmdir(self: Path) -> None:
        if self.is_relative_to(tmp_path / "cgroup"):
            if any(entry.is_dir() for entry in self.iterdir()):
                raise OSError(errno.EBUSY, "child cgroups", str(self))
            for entry in self.iterdir():
                entry.unlink()
        real(self)

    monkeypatch.setattr(Path, "rmdir", rmdir)


def scope(
    root: Path,
    name: str,
    *,
    current: int = 4096,
    populated: bool = False,
    procs: str = "",
    stat: str = RESIDUAL_STAT,
) -> Path:
    path = root / "ballast" / name
    put(path / "cgroup.procs", procs)
    put(path / "cgroup.events", f"populated {int(populated)}\nfrozen 0\n")
    put(path / "memory.current", str(current))
    put(path / "memory.stat", stat)
    return path


def identity(name: str, pid: int = 4242) -> ProcessIdentity:
    return ProcessIdentity(
        pid=pid, start_time_ticks=7, boot_id=BOOT, cgroup_path=f"{PARENT}/{name}"
    )


def with_stat(**values: int) -> str:
    stat = dict(row.split() for row in RESIDUAL_STAT.splitlines())
    stat.update({k: str(v) for k, v in values.items()})
    return "".join(f"{k} {v}\n" for k, v in stat.items())


# -- probe classification ------------------------------------------------------------------


def test_kernel_only_residual_in_empty_scope_is_released(root: Path, proc: Path) -> None:
    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job")
    assert groups.read_memory_current("/ballast/job") == 4096
    assert groups.pinned_pages("/ballast/job") == {}
    assert groups.scope_state("/ballast/job") is ScopeState.RELEASED
    assert groups.is_drained("/ballast/job")
    usage = groups.read_workload_usage("job", "/ballast/job")
    assert usage.usage["host"] == 0
    assert not usage.populated
    groups.remove_scope("/ballast/job")
    assert not path.exists()
    groups.remove_scope("/ballast/job")  # idempotent once removed


def test_zero_memory_current_still_requires_memory_stat(root: Path, proc: Path) -> None:
    path = scope(root, "job", current=0)
    groups = CgroupV2Probe(root, proc)
    assert groups.scope_state("/ballast/job") is ScopeState.RELEASED
    (path / "memory.stat").unlink()
    with pytest.raises(ProbeError) as exc:
        groups.scope_state("/ballast/job")
    assert not isinstance(exc.value, ScopeGone)


@pytest.mark.parametrize(
    ("extra_file", "stat"),
    [
        (("memory.swap.current", "4096"), RESIDUAL_STAT),  # swapped-out tmpfs pages
        (None, with_stat(zswapped=4096)),
        (("hugetlb.2MB.current", "2097152"), RESIDUAL_STAT),
        (("hugetlb.1GB.rsvd.current", "1073741824"), RESIDUAL_STAT),
        (("dmem.current", "drm/0000:01:00.0/vram0 65536\n"), RESIDUAL_STAT),
    ],
)
def test_pins_outside_memory_current_are_seen_at_zero_current(
    root: Path, proc: Path, extra_file: tuple[str, str] | None, stat: str
) -> None:
    """``memory.current`` excludes swap, hugetlb and dmem: 0 there proves nothing."""
    path = scope(root, "job", current=0, stat=stat)
    if extra_file is not None:
        put(path / extra_file[0], extra_file[1])
    groups = CgroupV2Probe(root, proc)
    assert groups.scope_state("/ballast/job") is ScopeState.PINNED
    with pytest.raises(ProbeError, match="pinned"):
        groups.remove_scope("/ballast/job")
    assert path.is_dir()


def test_clean_page_cache_does_not_pin_an_empty_scope(root: Path, proc: Path) -> None:
    """Disk-backed cache (weights, libraries) outlives the process but is reclaimable."""
    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job", current=8 << 30, stat=with_stat(file=8 << 30, file_mapped=0))
    assert groups.pinned_pages("/ballast/job") == {}
    assert groups.scope_state("/ballast/job") is ScopeState.RELEASED
    # Never reported as usage: MemAvailable already counts it as available.
    assert groups.read_workload_usage("job", "/ballast/job").usage["host"] == 0
    groups.remove_scope("/ballast/job")
    assert not path.exists()


@pytest.mark.parametrize(
    ("extra_file", "stat", "key"),
    [
        (None, with_stat(anon=8192), "anon"),
        (None, with_stat(file=4096, shmem=4096), "shmem"),  # tmpfs, /dev/shm, memfd
        (None, with_stat(file=4096, unevictable=4096), "unevictable"),  # ramfs, mlock
        (None, with_stat(file=MIB + 4096, file_dirty=MIB + 4096), "file_dirty"),
        (None, with_stat(file=2 * MIB, file_dirty=MIB, file_writeback=4096), "file_writeback"),
        (None, with_stat(zswapped=4096), "zswapped"),
        (("memory.swap.current", "4096"), RESIDUAL_STAT, "memory.swap.current"),
        (("hugetlb.2MB.current", "2097152"), RESIDUAL_STAT, "hugetlb.2MB.current"),
        (("dmem.current", "drm/0000:01:00.0/vram0 65536\n"), RESIDUAL_STAT, "dmem.current"),
    ],
)
def test_user_pages_in_empty_scope_pin_it(
    root: Path, proc: Path, extra_file: tuple[str, str] | None, stat: str, key: str
) -> None:
    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job", current=1 << 21, stat=stat)
    if extra_file is not None:
        put(path / extra_file[0], extra_file[1])
    pinned = groups.pinned_pages("/ballast/job")
    assert any(name.startswith(key) for name in pinned), pinned
    assert groups.scope_state("/ballast/job") is ScopeState.PINNED
    assert groups.read_workload_usage("job", "/ballast/job").usage["host"] == 1 << 21
    with pytest.raises(ProbeError, match="pinned"):
        groups.remove_scope("/ballast/job")
    assert path.is_dir()


def test_the_unwritten_end_of_a_log_does_not_hold_a_release(root: Path, proc: Path) -> None:
    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job", stat=with_stat(file=MIB, file_dirty=4096, file_writeback=MIB - 4096))
    assert groups.scope_state("/ballast/job") is ScopeState.RELEASED
    groups.remove_scope("/ballast/job")
    assert not path.exists()


@pytest.mark.parametrize(("populated", "procs"), [(True, ""), (False, "77"), (True, "77\n78")])
def test_populated_scope_is_never_released(
    root: Path, proc: Path, *, populated: bool, procs: str
) -> None:
    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job", populated=populated, procs=procs)
    assert groups.scope_state("/ballast/job") is ScopeState.POPULATED
    assert not groups.is_drained("/ballast/job")
    usage = groups.read_workload_usage("job", "/ballast/job")
    assert usage.populated
    assert usage.usage["host"] == 4096
    with pytest.raises(ProbeError):
        groups.remove_scope("/ballast/job")
    assert path.is_dir()


@pytest.mark.parametrize(
    "stat",
    [
        with_stat().replace("anon 0\n", ""),
        with_stat().replace("unevictable 0\n", ""),
        with_stat().replace("file_dirty 0\n", ""),
        with_stat().replace("shmem 0", "shmem x"),
        with_stat() + "anon 0\n",
    ],
)
def test_unreadable_or_incomplete_memory_stat_fails_closed(
    root: Path, proc: Path, stat: str
) -> None:
    groups = CgroupV2Probe(root, proc)
    scope(root, "job", stat=stat)
    with pytest.raises(ProbeError) as exc:
        groups.scope_state("/ballast/job")
    assert not isinstance(exc.value, ScopeGone)


def test_removed_scope_is_confirmed_via_mounted_ancestors(root: Path, proc: Path) -> None:
    groups = CgroupV2Probe(root, proc)
    assert groups.scope_state("/ballast/gone") is ScopeState.REMOVED
    assert groups.is_drained("/ballast/gone")
    with pytest.raises(ScopeGone):
        groups.read_workload_usage("gone", "/ballast/gone")
    groups.remove_scope("/ballast/gone")  # nothing to do
    # Removed together with its parent: still confirmed by listing the root.
    assert groups.scope_state("/other/gone") is ScopeState.REMOVED


def test_missing_scope_without_mounted_hierarchy_fails_closed(root: Path, proc: Path) -> None:
    (root / "cgroup.controllers").unlink()  # cgroupfs not mounted here
    groups = CgroupV2Probe(root, proc)
    for read in (groups.scope_state, groups.is_drained):
        with pytest.raises(ProbeError) as exc:
            read("/ballast/gone")
        assert not isinstance(exc.value, ScopeGone)
    with pytest.raises(ProbeError) as gone:
        groups.read_workload_usage("gone", "/ballast/gone")
    assert not isinstance(gone.value, ScopeGone)


@pytest.mark.parametrize(
    "error", [PermissionError(errno.EACCES, "denied"), OSError(errno.EIO, "io")]
)
def test_permission_and_io_errors_fail_closed(
    root: Path, proc: Path, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    groups = CgroupV2Probe(root, proc)
    scope(root, "job")
    real = Path.read_text

    def read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.name in ("cgroup.procs", "memory.stat"):
            raise error
        return real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read_text)
    for read in (groups.scope_state, groups.is_drained):
        with pytest.raises(ProbeError):
            read("/ballast/job")
    with pytest.raises(ProbeError) as exc:
        groups.read_workload_usage("job", "/ballast/job")
    assert not isinstance(exc.value, ScopeGone)


def test_permission_error_on_ancestor_listing_is_not_removal(
    root: Path, proc: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    groups = CgroupV2Probe(root, proc)
    real = Path.iterdir

    def iterdir(self: Path) -> Iterator[Path]:
        if self == root / "ballast":
            raise PermissionError(errno.EACCES, "denied")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    with pytest.raises(ProbeError):
        groups.scope_state("/ballast/gone")
    with pytest.raises(ProbeError) as exc:
        groups.read_workload_usage("gone", "/ballast/gone")
    assert not isinstance(exc.value, ScopeGone)


# -- release verifier ----------------------------------------------------------------------


class _Driver:
    """Only the driver answers the verifier needs; everything else is unused."""

    def __init__(self, groups: CgroupV2Probe, *, alive: bool | None) -> None:
        self.groups = groups
        self.alive = alive

    def is_alive(self, process: ProcessIdentity) -> bool:
        if self.alive is None:
            raise DriverError("cannot inspect")
        return self.alive

    def is_drained(self, process: ProcessIdentity) -> bool:
        try:
            return self.groups.is_drained(process.cgroup_path)
        except ProbeError as exc:
            raise DriverError("release verification failed") from exc


def _check(groups: CgroupV2Probe, process: ProcessIdentity, alive: bool | None) -> ReleaseCheck:
    return ReleaseVerifier(_Driver(groups, alive=alive), groups).check(process)  # type: ignore[arg-type]


def test_verifier_releases_dead_process_with_residual_or_removed_scope(
    root: Path, proc: Path
) -> None:
    groups = CgroupV2Probe(root, proc)
    scope(root, "residual")
    residual = _check(groups, identity("residual"), alive=False)
    assert residual == ReleaseCheck(False, True, ScopeState.RELEASED)
    assert residual.verified
    removed = _check(groups, identity("gone"), alive=False)
    assert removed == ReleaseCheck(False, True, ScopeState.REMOVED)
    assert removed.verified


@pytest.mark.parametrize("alive", [True, None])
def test_verifier_live_or_unknown_process_fails_closed(
    root: Path, proc: Path, alive: bool | None
) -> None:
    groups = CgroupV2Probe(root, proc)
    scope(root, "residual")
    assert not _check(groups, identity("residual"), alive=alive).verified
    assert not _check(groups, identity("gone"), alive=alive).verified


def test_verifier_populated_pinned_and_unreadable_fail_closed(
    root: Path, proc: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    groups = CgroupV2Probe(root, proc)
    scope(root, "kids", populated=True, procs="99")
    scope(root, "shm", stat=with_stat(file=1 << 20, shmem=1 << 20))
    kids = _check(groups, identity("kids"), alive=False)
    assert kids.drained is False
    assert kids.scope is ScopeState.POPULATED
    assert not kids.verified
    shm = _check(groups, identity("shm"), alive=False)
    assert shm.scope is ScopeState.PINNED
    assert not shm.verified
    scope(root, "denied")
    real = Path.read_text

    def read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.parent.name == "denied":
            raise PermissionError(errno.EPERM, "not permitted")
        return real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", read_text)
    denied = _check(groups, identity("denied"), alive=False)
    assert denied == ReleaseCheck(False, None, None)
    assert not denied.verified


# -- process driver scope cleanup ----------------------------------------------------------


@pytest.mark.linux
def test_process_driver_stop_removes_released_scope(root: Path, proc: Path) -> None:
    driver = ProcessDriver(parent=PARENT, probe=CgroupV2Probe(root, proc))
    path = scope(root, "job")
    driver.stop(identity("job"), grace=0)
    assert not path.exists()
    driver.finalize(identity("job"))  # idempotent on a removed scope


@pytest.mark.linux
def test_process_driver_stop_keeps_pinned_scope(root: Path, proc: Path) -> None:
    driver = ProcessDriver(parent=PARENT, probe=CgroupV2Probe(root, proc))
    path = scope(root, "job", stat=with_stat(file=4096, shmem=4096))
    driver.stop(identity("job"), grace=0)
    assert path.is_dir()
    with pytest.raises(DriverError):
        driver.finalize(identity("job"))
    assert path.is_dir()


@pytest.mark.linux
def test_process_driver_finalize_removes_residual_scope(root: Path, proc: Path) -> None:
    driver = ProcessDriver(parent=PARENT, probe=CgroupV2Probe(root, proc))
    path = scope(root, "job")
    driver.finalize(identity("job"))
    assert not path.exists()


@pytest.mark.linux
def test_reclaim_scope_handles_residual_removed_and_pinned(root: Path, proc: Path) -> None:
    driver = ProcessDriver(parent=PARENT, probe=CgroupV2Probe(root, proc))
    residual = scope(root, "residual")
    assert driver.reclaim_scope("residual")
    assert not residual.exists()
    assert driver.reclaim_scope("gone")
    pinned = scope(root, "pinned", stat=with_stat(anon=4096))
    assert not driver.reclaim_scope("pinned")
    assert pinned.is_dir()
    populated = scope(root, "busy", populated=True, procs="5")
    assert not driver.reclaim_scope("busy")
    assert (populated / "cgroup.kill").read_text() == "1"


# -- recovery of previously stuck STOPPING rows --------------------------------------------


def _stuck_stopping(store: StateStore, wid: str) -> None:
    _starting(store, wid, identity(wid))
    store.transition_workload(wid, WorkloadState.RUNNING, now_ns=4)
    store.request_release(f"lease-{wid}", owner="agent", workload_id=wid, now_ns=5)


async def _recover_process_host(
    root: Path, proc: Path, path: Path, names: list[str], config: OrchestratorConfig
) -> tuple[float, Orchestrator, RecoveryReport]:
    groups = CgroupV2Probe(root, proc)
    store, migration = open_store(path)
    started = time.monotonic()
    orch, report = await recover(
        store=store,
        topology=UMA,
        driver=ProcessDriver(parent=PARENT, probe=groups),
        sweeper=ProbeSweepSource(UMA, FakeProbe(), groups),
        cgroups=groups,
        specs=[spec(n, {"host": 2 * GIB}, stop_grace_s=30) for n in names],
        boot_id=BOOT,
        config=config,
        clock=ManualClock(10**12),
        migration=migration,
    )
    return time.monotonic() - started, orch, report


@pytest.mark.linux
def test_recovery_clears_stuck_stopping_rows_fast(root: Path, proc: Path, tmp_path: Path) -> None:
    """Dead processes, one scope already removed and one with a kernel residual."""
    path = tmp_path / DB_FILENAME
    store = StateStore.create(path)
    for wid in ("dogfood-a", "dogfood-b"):
        _stuck_stopping(store, wid)
    store.close()
    residual = scope(root, "dogfood-b")
    # Production timings: an unverifiable stop would take 30 s grace + 10 s kill.
    config = OrchestratorConfig(poll_interval_s=0.25, kill_timeout_s=10.0)

    elapsed, orch, report = asyncio.run(
        _recover_process_host(root, proc, path, ["dogfood-a", "dogfood-b"], config)
    )
    try:
        assert elapsed < 5, elapsed
        for wid in ("dogfood-a", "dogfood-b"):
            assert report.outcome(wid) is RecoveryOutcome.STOPPED
            record = orch.store.get_workload(wid)
            assert record is not None
            assert record.state is WorkloadState.STOPPED
        assert not orch.ledger.entries()  # memory debt repaid
        assert not orch.store.list_leases()
        assert not residual.exists()  # the empty scope no longer leaks
    finally:
        orch.store.close()


@pytest.mark.linux
def test_recovery_keeps_pinned_stopping_row_charged_without_stalling(
    root: Path, proc: Path, tmp_path: Path
) -> None:
    """A process-less PINNED scope fails closed at once: nothing is left to signal."""
    path = tmp_path / DB_FILENAME
    store = StateStore.create(path)
    _stuck_stopping(store, "shm")
    store.close()
    pinned = scope(root, "shm", current=1 << 20, stat=with_stat(file=1 << 20, shmem=1 << 20))
    # Production timings: going through SIGTERM + grace + SIGKILL would take 40 s.
    config = OrchestratorConfig(poll_interval_s=0.25, kill_timeout_s=10.0)
    elapsed, orch, report = asyncio.run(_recover_process_host(root, proc, path, ["shm"], config))
    try:
        assert elapsed < 5, elapsed
        assert not (pinned / "cgroup.kill").exists()  # no pointless kill either
        assert report.outcome("shm") is RecoveryOutcome.STOP_UNVERIFIED
        assert orch.ledger.entry("shm").state is WorkloadState.STOPPING
        assert "pinned" in orch.status().unverified["shm"]
        assert pinned.is_dir()
    finally:
        orch.store.close()


@pytest.mark.linux
def test_reaper_retry_of_pinned_scope_is_fast_and_releases_once_freed(
    root: Path, proc: Path, tmp_path: Path
) -> None:
    path = tmp_path / DB_FILENAME
    store = StateStore.create(path)
    _stuck_stopping(store, "shm")
    store.close()
    pinned = scope(root, "shm", current=1 << 20, stat=with_stat(file=1 << 20, shmem=1 << 20))
    config = OrchestratorConfig(poll_interval_s=0.25, kill_timeout_s=10.0)

    async def scenario() -> None:
        _, orch, _ = await _recover_process_host(root, proc, path, ["shm"], config)
        try:
            started = time.monotonic()
            assert not await orch.stop_workload("shm", WorkloadState.STOPPED)
            assert time.monotonic() - started < 2
            assert orch.ledger.entry("shm").state is WorkloadState.STOPPING  # still charged
            put(pinned / "memory.stat", RESIDUAL_STAT)  # the tmpfs files were deleted
            assert await orch.stop_workload("shm", WorkloadState.STOPPED)
            assert not orch.ledger.entries()
            assert not pinned.exists()
        finally:
            orch.store.close()

    asyncio.run(scenario())


# -- hardening of the user-page and removal paths ------------------------------------------


def test_unlistable_scope_fails_closed(
    root: Path, proc: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Traversable but not listable: ``Path.glob`` would have silently found nothing."""
    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job")
    put(path / "hugetlb.2MB.current", "2097152")
    real = Path.iterdir

    def iterdir(self: Path) -> Iterator[Path]:
        if self == path:
            raise PermissionError(errno.EACCES, "denied")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    with pytest.raises(ProbeError) as exc:
        groups.scope_state("/ballast/job")
    assert not isinstance(exc.value, ScopeGone)
    with pytest.raises(ProbeError):
        groups.remove_scope("/ballast/job")
    assert path.is_dir()


def test_pin_files_are_read_through_symlink_checks(root: Path, proc: Path, tmp_path: Path) -> None:
    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job")
    put(tmp_path / "elsewhere", "0")
    (path / "memory.swap.current").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ProbeError):
        groups.scope_state("/ballast/job")


def test_child_cgroup_named_like_a_pin_file_is_not_read(root: Path, proc: Path) -> None:
    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job")
    (path / "hugetlb.weird.current").mkdir()  # a sub-cgroup, not an interface file
    assert groups.scope_state("/ballast/job") is ScopeState.RELEASED


def test_remove_scope_removes_empty_child_cgroups_bottom_up(root: Path, proc: Path) -> None:
    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job")
    for child in ("worker", "worker/inner", "other"):
        put(path / child / "cgroup.procs", "")
        put(path / child / "cgroup.events", "populated 0\n")
    groups.remove_scope("/ballast/job")
    assert not path.exists()


def test_remove_scope_tolerates_concurrent_removal(
    root: Path, proc: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ballastd.probes.cgroup_v2 as module  # noqa: PLC0415

    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job")

    def racing_rmdir(target: Path) -> None:
        shutil.rmtree(target)  # someone else got there first
        raise FileNotFoundError(errno.ENOENT, "gone", str(target))

    monkeypatch.setattr(module, "_rmdir_tree", racing_rmdir)
    groups.remove_scope("/ballast/job")
    assert not path.exists()


def test_remove_scope_enoent_without_confirmed_absence_fails_closed(
    root: Path, proc: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ballastd.probes.cgroup_v2 as module  # noqa: PLC0415

    groups = CgroupV2Probe(root, proc)
    path = scope(root, "job")

    def bogus_rmdir(target: Path) -> None:
        raise FileNotFoundError(errno.ENOENT, "gone?", str(target))

    monkeypatch.setattr(module, "_rmdir_tree", bogus_rmdir)
    with pytest.raises(ProbeError):
        groups.remove_scope("/ballast/job")  # the scope is still listed: not removed
    assert path.is_dir()
