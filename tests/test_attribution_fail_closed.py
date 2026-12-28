"""A reservation whose target cannot be told is never credited (it could be a workload's)."""

from __future__ import annotations

import pytest

from ballastd.errors import ProbeError, ReservationInvalid
from ballastd.lease import ProcessIdentity
from ballastd.ledger import ChargeLedger, ProbeSweep
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator.attribution import AttributedHold, HostAttributor, group_of
from ballastd.orchestrator.sweep import ProbeSweepSource
from ballastd.probes.fake import FakeProbe
from ballastd.probes.protocol import MemInfo, ScopeMemory
from ballastd.reservation import PidTarget
from tests.test_orchestrator_harness import BOOT, GIB, UMA

SCOPE = "/ballast/w1"
PID = 100
TARGET = PidTarget(pid=PID, start_time_ticks=1)


class Scoped(FakeProbe):
    """The fake host with the one reading that only :class:`HostAttributor` asks for."""

    def read_scope_memory(self, cgroup_path: str) -> ScopeMemory:
        raise ProbeError(f"no memory reading for {cgroup_path}")


class Flaky(Scoped):
    """Fails the first of the named calls, then reads as usual."""

    fail: str = ""

    def _maybe_fail(self, what: str) -> None:
        if self.fail == what:
            self.fail = ""
            raise ProbeError(f"{what} failed")

    def group_of_pid(self, pid: int) -> str | None:
        self._maybe_fail("group_of_pid")
        return super().group_of_pid(pid)

    def read_start_time(self, pid: int) -> int:
        self._maybe_fail("read_start_time")
        return super().read_start_time(pid)


def host(fail: str) -> Flaky:
    probe = Flaky(
        meminfo=MemInfo(mem_total=64 * GIB, mem_available=44 * GIB, swap_total=0, swap_free=0),
        pid_groups={PID: f"{SCOPE}/sub"},
        process_usage={PID: 6 * GIB},
        workload_usage={"w1": {"host": 6 * GIB}},
    )
    probe.fail = fail
    return probe


@pytest.mark.parametrize("fail", ["read_start_time", "group_of_pid"])
def test_a_target_that_cannot_be_told_stays_owed_in_full(fail: str) -> None:
    probe = host(fail)
    source = ProbeSweepSource(UMA, probe, probe, probe, targets=probe)
    ledger = ChargeLedger(UMA)
    ledger.restore("w1", WorkloadState.RUNNING, {"host": 8 * GIB})
    ledger.restore_reservation("r", "unified", 8 * GIB, attributed=True)
    reading = source.read(
        {"w1": ProcessIdentity(boot_id=BOOT, pid=50, start_time_ticks=1, cgroup_path=SCOPE)},
        {"r": AttributedHold("unified", TARGET)},
    )
    ledger.apply_sweep(ProbeSweep(1, 1, reading.available, reading.usage, held=reading.held))
    assert ledger.reservation("r").debt == 8 * GIB


def test_an_identity_that_cannot_be_read_is_not_an_ended_process() -> None:
    with pytest.raises(ProbeError):
        group_of(TARGET, host("read_start_time"))
    with pytest.raises(ReservationInvalid):
        HostAttributor(host("read_start_time")).group_of(TARGET)


def test_an_ended_process_has_no_group() -> None:
    probe = host("")
    assert group_of(PidTarget(pid=PID + 1, start_time_ticks=1), probe) is None

    class Ending(Scoped):
        def group_of_pid(self, pid: int) -> str | None:
            return SCOPE

    ended = Ending(meminfo=probe.meminfo)
    assert group_of(TARGET, ended) is None
    assert HostAttributor(ended).group_of(TARGET) is None
