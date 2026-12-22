"""``ps`` parsing and process-group scopes: unknown is never read as gone or zero."""

from __future__ import annotations

import os
import subprocess

import pytest

from ballastd.errors import ProbeError, ReservationInvalid, ScopeGone
from ballastd.orchestrator.attribution import HostAttributor
from ballastd.probes.process_group import (
    GroupMember,
    ProcessGroupProbe,
    group_scope,
    parse_group_scope,
    parse_lstart,
    parse_ps,
)
from ballastd.probes.protocol import CgroupProbe, ScopeState, TargetProbe, WorkloadUsageProbe
from tests.fake_mac import FakeMac, done

T0 = "Tue Dec 22 09:05:01 2026"
T0_EPOCH = 1797930301
LATER = "Tue Dec 22 10:05:01 2026"
PGID = 4242
SCOPE = group_scope(PGID, T0_EPOCH)

PS = f"""\
 4242  4242 Ss    10240 {T0}
 4243  4242 S+     2048 {LATER}
 4244  4242 Z         0 {LATER}
 5000  5000 S     99999 {T0}
"""


@pytest.fixture
def mac() -> FakeMac:
    return FakeMac(ps=done(PS))


@pytest.fixture
def exists(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Successive answers of ``killpg(pgid, 0)``; the last one repeats."""
    answers = [True]

    def group_exists(_pgid: int) -> bool:
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(ProcessGroupProbe, "group_exists", staticmethod(group_exists))
    return answers


def test_parse_ps_rows() -> None:
    assert parse_ps(PS)[:3] == (
        GroupMember(4242, 4242, False, 10240 * 1024, T0_EPOCH),
        GroupMember(4243, 4242, False, 2048 * 1024, T0_EPOCH + 3600),
        GroupMember(4244, 4242, True, 0, T0_EPOCH + 3600),
    )
    assert parse_ps("") == ()
    assert parse_ps("\n  \n") == ()


@pytest.mark.parametrize("row", ["7 7 Z", "7 7 Z -", "7 7 Z+ 0 -"])
def test_parse_ps_accepts_a_zombie_without_details(row: str) -> None:
    assert parse_ps(row) == (GroupMember(7, 7, True, 0, None),)


@pytest.mark.parametrize(
    "text",
    [
        "4242",
        "4242 4242",
        "4242 4242 S",
        "4242 4242 S 12",
        f"4242 4242 S - {T0}",
        f"4242 4242 S -1 {T0}",
        f"x 4242 S 1 {T0}",
        "4242 4242 S 1 yesterday",
        f"1 1 S 1 {T0}\n1 1 S 1 {T0}",
    ],
)
def test_parse_ps_rejects_anything_unclear(text: str) -> None:
    with pytest.raises(ProbeError):
        parse_ps(text)


@pytest.mark.parametrize(
    ("text", "epoch"),
    [("Thu Jan  1 00:00:00 1970", 0), (T0, T0_EPOCH), ("Thu Feb 29 23:59:59 2024", 1709251199)],
)
def test_parse_lstart(text: str, epoch: int) -> None:
    assert parse_lstart(text) == epoch


@pytest.mark.parametrize("text", ["", "-", "Tue Foo 22 09:05:01 2026", "22/12/2026 09:05"])
def test_parse_lstart_rejects_other_formats(text: str) -> None:
    with pytest.raises(ProbeError):
        parse_lstart(text)


@pytest.mark.parametrize(
    "path",
    ["/ballast-pgrp/1-5", "/ballast-pgrp/0-5", "/ballast-pgrp/-1-5", "/ballast-pgrp/job", "/x/9-9"],
)
def test_parse_group_scope_never_yields_a_reserved_group(path: str) -> None:
    with pytest.raises(ProbeError):
        parse_group_scope(path)
    assert parse_group_scope(SCOPE) == (PGID, T0_EPOCH)


def test_usage_sums_rss_of_the_group_only(mac: FakeMac, exists: list[bool]) -> None:
    probe = mac.groups()
    assert isinstance(probe, CgroupProbe)
    assert isinstance(probe, WorkloadUsageProbe)
    assert isinstance(probe, TargetProbe)
    usage = probe.read_workload_usage("job", SCOPE)
    assert usage.usage == {"host": (10240 + 2048) * 1024}
    assert usage.populated
    assert mac.calls[-1][-2:] == ["-g", str(PGID)]
    assert probe.scope_state(SCOPE) is ScopeState.POPULATED


def test_ps_is_asked_for_one_column_per_option(mac: FakeMac, exists: list[bool]) -> None:
    mac.groups().survivors(SCOPE)
    columns = [b for a, b in zip(mac.calls[-1], mac.calls[-1][1:], strict=False) if a == "-o"]
    assert columns == ["pid=", "pgid=", "stat=", "rss=", "lstart="]


def test_absent_group_is_gone_without_asking_ps(mac: FakeMac, exists: list[bool]) -> None:
    exists[:] = [False]
    probe = mac.groups()
    assert probe.scope_state(SCOPE) is ScopeState.REMOVED
    with pytest.raises(ScopeGone):
        probe.read_workload_usage("job", SCOPE)
    assert mac.calls == []


def test_group_of_zombies_is_drained(mac: FakeMac, exists: list[bool]) -> None:
    mac.ps = done("4242 4242 Z 0 -\n")
    assert mac.groups().is_drained(SCOPE)


def test_reused_group_id_is_not_the_workload(mac: FakeMac, exists: list[bool]) -> None:
    mac.ps = done(f"4242 4242 S 500 {LATER}\n")
    assert mac.groups().is_drained(SCOPE)


def test_group_without_its_leader_is_still_the_workload(mac: FakeMac, exists: list[bool]) -> None:
    mac.ps = done(f"4243 4242 S 500 {LATER}\n")
    assert mac.groups().is_populated(SCOPE)


@pytest.mark.parametrize("rc", [0, 1])
def test_existing_group_ps_does_not_list_is_unknown(
    mac: FakeMac, exists: list[bool], rc: int
) -> None:
    mac.ps = done(rc=rc)
    with pytest.raises(ProbeError, match="lists no member") as info:
        mac.groups().scope_state(SCOPE)
    assert not isinstance(info.value, ScopeGone)
    exists[:] = [True, False]
    assert mac.groups().is_drained(SCOPE)


@pytest.mark.parametrize("bad", [done(rc=2), done(rc=1, stderr="ps: denied"), done("junk")])
def test_failing_ps_is_never_an_empty_group(
    mac: FakeMac, exists: list[bool], bad: subprocess.CompletedProcess[str]
) -> None:
    mac.ps = bad
    with pytest.raises(ProbeError) as info:
        mac.groups().read_workload_usage("job", SCOPE)
    assert not isinstance(info.value, ScopeGone)


@pytest.mark.parametrize(
    ("error", "expected"), [(ProcessLookupError, False), (PermissionError, True), (None, True)]
)
def test_group_exists(
    monkeypatch: pytest.MonkeyPatch, error: type[OSError] | None, expected: bool
) -> None:
    def killpg(pgid: int, signum: int) -> None:
        assert (pgid, signum) == (PGID, 0)
        if error is not None:
            raise error

    monkeypatch.setattr(os, "killpg", killpg)
    assert ProcessGroupProbe.group_exists(PGID) is expected


def test_process_target_and_its_group(mac: FakeMac) -> None:
    mac.ps = done(f"4242 4242 S 100 {T0}\n")
    probe = mac.groups()
    target = HostAttributor(probe).resolve_pid(PGID)
    assert (target.pid, target.start_time_ticks) == (PGID, T0_EPOCH)
    assert probe.group_of_pid(PGID) == SCOPE
    assert probe.read_process_usage(PGID, T0_EPOCH) == 100 * 1024
    with pytest.raises(ScopeGone):
        probe.read_process_usage(PGID, T0_EPOCH + 1)


def test_cgroup_target_is_refused(mac: FakeMac) -> None:
    with pytest.raises(ReservationInvalid, match="no cgroups"):
        HostAttributor(mac.groups()).resolve_cgroup("/user/job")


def test_process_probe_disagreeing_with_kill_is_unknown(mac: FakeMac) -> None:
    mac.ps = done(rc=1)
    with pytest.raises(ProbeError, match="existing process"):
        mac.groups().process(os.getpid())
    with pytest.raises(ProbeError):
        mac.groups().process(0)
