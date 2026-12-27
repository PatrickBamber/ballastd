"""The macOS admission guard: every limit at its edge, and failing closed."""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any

import pytest

from ballastd.advancedsettings import AdvancedSettings
from ballastd.errors import ProbeError
from ballastd.orchestrator.errors import ThrashDetected
from ballastd.orchestrator.host_guard import HostGuard, HostVerdict, SignalState, evaluate
from ballastd.probes.protocol import HostPressure, ProgramUsage
from tests.fake_mac import PAGE, Disk, FakeMac

GIB = 2**30
S = 1_000_000_000

CALM: dict[str, Any] = {
    "level": "normal",
    "available_percent": 72,
    "mem_total": 16 * GIB,
    "mem_available": 6 * GIB,
    "segments_used": 100_000,
    "segments_limit": 1_000_000,
    "swap_total": 0,
    "swap_used": 0,
    "swapfiles": 0,
    "swapped_out_bytes": 0,
    "vm_free": 24 * GIB,
    "vm_total": 460 * GIB,
}


def reading(**changes: Any) -> HostPressure:
    return HostPressure.model_validate({**CALM, **changes})


def states(verdict: HostVerdict) -> dict[str, SignalState]:
    return {s.name: s.state for s in verdict.signals}


def judged(rate: float | None = 0.0, limits: dict[str, Any] | None = None, **changes: Any) -> Any:
    return evaluate(reading(**changes), rate, None, AdvancedSettings(**(limits or {})))


class Probe:
    def __init__(self, *readings: HostPressure | Exception) -> None:
        self.readings = list(readings)

    def read_host_pressure(self, *, details: bool = True) -> HostPressure:
        found = self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]
        if isinstance(found, Exception):
            raise found
        return found


class Programs:
    def __init__(self, *programs: ProgramUsage) -> None:
        self.programs = programs
        self.managed: Collection[int] = ()
        self.reads = 0

    def read_programs(self, managed: Collection[int] = ()) -> tuple[ProgramUsage, ...]:
        self.reads += 1
        self.managed = managed
        if not self.programs:
            raise ProbeError("no ps")
        return self.programs


def test_a_calm_mac_admits() -> None:
    verdict = judged()
    assert not verdict.refusing
    assert set(states(verdict).values()) == {"ok", "off"}


def test_the_state_before_the_panic_refuses_for_each_reason_alone() -> None:
    panic = judged(
        level="critical",
        segments_used=1_000_000,
        swapfiles=12,
        swap_total=12 * GIB,
        swap_used=11 * GIB,
        vm_free=2 * GIB,
        rate=300 * 2**20,
    )
    assert panic.refusing
    refusing = {n for n, s in states(panic).items() if s == "refusing"}
    assert refusing == {"level", "segments", "swap", "swapfiles", "swapouts", "disk"}


@pytest.mark.parametrize(
    ("changes", "rate", "refuses"),
    [
        ({"level": "warning"}, 0.0, "level"),
        ({"level": "critical"}, 0.0, "level"),
        ({"segments_used": 599_999}, 0.0, None),
        ({"segments_used": 600_000}, 0.0, "segments"),
        ({"segments_used": 1_200_000}, 0.0, "segments"),
        ({"swap_total": 9 * GIB, "swap_used": 8 * GIB - 1}, 0.0, None),
        ({"swap_total": 9 * GIB, "swap_used": 8 * GIB}, 0.0, "swap"),
        ({"swapfiles": 7}, 0.0, None),
        ({"swapfiles": 8}, 0.0, "swapfiles"),
        ({}, 100 * 2**20 - 1.0, None),
        ({}, 100 * 2**20, "swapouts"),
        ({"vm_free": 8 * GIB}, 0.0, None),
        ({"vm_free": 8 * GIB - 1}, 0.0, "disk"),
    ],
)
def test_each_default_limit_at_its_edge(
    changes: dict[str, Any], rate: float, refuses: str | None
) -> None:
    verdict = judged(rate, **changes)
    assert [s.name for s in verdict.signals if s.refuses] == ([refuses] if refuses else [])


@pytest.mark.parametrize(
    ("setting", "signal", "changes"),
    [
        ("macos_segments_percent", "segments", {"segments_used": 1_000_000}),
        ("macos_swap_used_percent", "swap", {"swap_total": 20 * GIB, "swap_used": 20 * GIB}),
        ("macos_swapfiles", "swapfiles", {"swapfiles": 90}),
        ("macos_vm_free_bytes", "disk", {"vm_free": 0}),
    ],
)
def test_zero_turns_one_check_off_even_if_it_cannot_be_read(
    setting: str, signal: str, changes: dict[str, Any]
) -> None:
    off = {setting: 0.0 if setting.endswith("percent") else 0}
    assert judged(**changes).refusing
    assert states(judged(limits=off, **changes))[signal] == "off"
    broken = judged(limits=off, errors={signal: "failed"}, **dict.fromkeys(changes))
    assert not broken.refusing


def test_only_critical_can_refuse() -> None:
    limits = {"macos_refuse_at_warning": False}
    assert not judged(limits=limits, level="warning").refusing
    assert judged(limits=limits, level="critical").refusing


@pytest.mark.parametrize(
    ("signal", "missing"),
    [
        ("level", ["level"]),
        ("segments", ["segments_used"]),
        ("segments", ["segments_limit"]),
        ("swap", ["swap_used"]),
        ("swapfiles", ["swapfiles"]),
        ("swapouts", ["swapped_out_bytes"]),
        ("disk", ["vm_free"]),
    ],
)
@pytest.mark.parametrize("told", [True, False])
def test_a_missing_figure_refuses_whether_the_probe_says_why_or_not(
    signal: str, missing: list[str], told: bool
) -> None:
    errors = {signal: "sysctl failed"} if told else {}
    verdict = judged(None, errors=errors, **dict.fromkeys(missing))
    assert verdict.refusing
    assert states(verdict)[signal] == "error"
    assert ("sysctl failed" in verdict.reason) is told


def test_what_this_macos_does_not_offer_refuses_nothing() -> None:
    verdict = judged(segments_used=None, segments_limit=None, unsupported=("segments",))
    assert states(verdict)["segments"] == "unsupported"
    assert not verdict.refusing


def test_a_switched_off_guard_still_says_what_it_sees() -> None:
    verdict = judged(limits={"macos_guard": False}, level="critical")
    assert states(verdict)["level"] == "refusing"
    assert not verdict.refusing


def test_the_guard_refuses_and_recovers_and_tells() -> None:
    told: list[HostVerdict] = []
    guard = HostGuard(Probe(reading(level="warning"), reading()))
    guard.on_admission = told.append
    with pytest.raises(ThrashDetected, match=r"memory pressure \(warning\)") as refused:
        guard.require_admission_safe()
    assert refused.value.code == "memory_thrashing"
    assert not guard.require_admission_safe().refusing
    assert [v.refusing for v in told] == [True, False]


def test_a_probe_that_fails_refuses_until_the_guard_is_turned_off() -> None:
    guard = HostGuard(Probe(ProbeError("cannot run /usr/sbin/sysctl")))
    with pytest.raises(ThrashDetected, match="cannot be read"):
        guard.require_admission_safe()
    guard.configure(AdvancedSettings(macos_guard=False))
    assert not guard.require_admission_safe().enforced


def test_swap_out_rate_needs_two_readings_and_survives_a_reset() -> None:
    now = [0]
    mib = 2**20
    guard = HostGuard(
        Probe(*(reading(swapped_out_bytes=n * mib) for n in (0, 50, 400, 10, 10))),
        clock=lambda: now[0],
    )

    def rate_at(second: float) -> float | None:
        now[0] = int(second * S)
        return next(s.value for s in guard.check().signals if s.name == "swapouts")

    assert rate_at(0) is None
    assert rate_at(0.5) is None
    assert rate_at(2) == 200 * mib
    assert rate_at(4) is None
    assert rate_at(1) is None


def test_a_slow_reading_that_ends_late_does_not_undo_a_later_one() -> None:
    """A look with details takes a run of ``vm_stat``; an admission can overtake it."""
    now, mib = [0], 2**20
    written = {0: 0, 1: 200, 2: 400, 3: 600}

    class Overtaken:
        during: Callable[[], object] | None = None

        def read_host_pressure(self, *, details: bool = True) -> HostPressure:
            found = reading(swapped_out_bytes=written[now[0] // S] * mib)
            if details and self.during is not None:
                during, self.during = self.during, None
                during()
            return found

    probe = Overtaken()
    guard = HostGuard(probe, clock=lambda: now[0])
    guard.check()
    now[0] = 1 * S

    def overtake() -> None:
        now[0] = 2 * S
        with pytest.raises(ThrashDetected, match="writing to swap"):
            guard.require_admission_safe()
        now[0] = int(3.01 * S)

    probe.during = overtake
    guard.check()
    now[0] = int(3.1 * S)
    with pytest.raises(ThrashDetected, match="writing to swap"):
        guard.require_admission_safe()


def test_the_very_next_admission_sees_that_much_is_written_to_swap() -> None:
    now = [0]
    host = quiet_mac()
    guard = HostGuard(host.pressure(), clock=lambda: now[0])
    guard.require_admission_safe()
    now[0] = S
    guard.require_admission_safe()
    now[0] = 2 * S
    host.sysctl[SWAPOUTS] = str(100 * 2**20 // PAGE)
    with pytest.raises(ThrashDetected, match="writing to swap"):
        guard.require_admission_safe()
    now[0] = 3 * S
    assert not guard.require_admission_safe().refusing


def test_other_programs_are_read_only_when_watched() -> None:
    programs = Programs(ProgramUsage(name="llama-server", rss_bytes=12 * GIB, processes=1))
    guard = HostGuard(Probe(reading()), programs)
    guard.managed = frozenset({7})
    assert not guard.require_admission_safe().refusing
    assert programs.reads == 0
    guard.configure(AdvancedSettings(heavy_watch=True))
    seen = guard.require_admission_safe()
    assert programs.managed == {7}
    assert [p.name for p in seen.programs] == ["llama-server"]
    guard.configure(AdvancedSettings(heavy_watch=True, heavy_enforce=True))
    with pytest.raises(ThrashDetected, match="hold 75% of the memory"):
        guard.require_admission_safe()


@pytest.mark.parametrize(("processes", "refuses"), [(31, False), (32, True)])
def test_the_workers_of_a_test_runner_count_together(processes: int, refuses: bool) -> None:
    found = [
        ProgramUsage(name="python3.12", rss_bytes=5 * GIB, processes=processes),
        ProgramUsage(name="many-small", rss_bytes=GIB - 1, processes=500),
    ]
    limits = AdvancedSettings(heavy_watch=True, heavy_enforce=True)
    verdict = evaluate(reading(), 0.0, found, limits)
    assert verdict.refusing is refuses
    assert ("python3.12 runs 32 processes" in verdict.reason) is refuses


def test_unreadable_programs_refuse_only_if_the_caps_are_enforced() -> None:
    guard = HostGuard(Probe(reading()), Programs(), AdvancedSettings(heavy_watch=True))
    assert not guard.check().refusing
    guard.configure(AdvancedSettings(heavy_watch=True, heavy_enforce=True))
    assert guard.check().refusing


SEGMENTS = "vm.compressor.segment.total"
SEGMENT_LIMIT = "vm.compressor.segment.limit"
LEVEL = "kern.memorystatus_vm_pressure_level"
SWAPFILES = "vm.compressor.swapper.swapfile_cnt"
SWAPOUTS = "vm.compressor.swapper.swapouts_total"
VM = "/System/Volumes/VM"


def quiet_mac() -> FakeMac:
    host = FakeMac()
    host.sysctl |= {
        "hw.memsize": str(16 * GIB),
        LEVEL: "1",
        SEGMENTS: "100000",
        SEGMENT_LIMIT: "838860",
        SWAPFILES: "0",
        SWAPOUTS: "0",
        "vm.swapusage": "0/0",
    }
    return host


@pytest.mark.parametrize(
    ("key", "bad", "said"),
    [
        (LEVEL, "2", "memory pressure"),
        (SEGMENTS, "503317", "segments"),
        ("vm.swapusage", f"{9 * GIB}/{8 * GIB + 1}", "swap"),
        (SWAPFILES, "8", "swap files"),
        (None, "", "free"),
    ],
)
def test_the_very_next_admission_sees_a_bad_figure(key: str | None, bad: str, said: str) -> None:
    host = quiet_mac()
    guard = HostGuard(host.pressure())
    assert not guard.require_admission_safe().refusing
    calm, disks = dict(host.sysctl), dict(host.disks)
    if key is None:
        host.disks[VM] = Disk(500 * GIB, 8 * GIB - 1)
    else:
        host.sysctl[key] = bad
    with pytest.raises(ThrashDetected, match=said):
        guard.require_admission_safe()
    host.sysctl, host.disks = calm, disks
    assert not guard.require_admission_safe().refusing
    assert host.calls == []


@pytest.mark.parametrize(
    "key",
    [
        LEVEL,
        SEGMENTS,
        SEGMENT_LIMIT,
        "vm.swapusage",
        SWAPFILES,
        SWAPOUTS,
    ],
)
def test_the_very_next_admission_sees_a_key_that_became_unreadable(key: str) -> None:
    host = quiet_mac()
    guard = HostGuard(host.pressure())
    assert not guard.require_admission_safe().refusing
    host.unreadable.add(key)
    with pytest.raises(ThrashDetected, match="cannot be read"):
        guard.require_admission_safe()
