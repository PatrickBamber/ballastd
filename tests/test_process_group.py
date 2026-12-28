"""``ps`` parsing and process-group scopes: unknown is never read as gone or zero."""

from __future__ import annotations

import inspect
import io
import os
import subprocess
import tokenize
from typing import Any

import pytest

from ballastd.api.runtime import macos_components
from ballastd.drivers import macos_process
from ballastd.errors import ProbeError, ReservationInvalid, ScopeGone
from ballastd.lease import ProcessIdentity
from ballastd.ledger import LedgerEntry
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import ProbeSweepSource
from ballastd.orchestrator.attribution import AttributedHold, HostAttributor
from ballastd.probes import macos_private, macos_uma, process_group
from ballastd.probes.process_group import (
    GroupMember,
    GroupUnproven,
    ProcessGroupProbe,
    group_scope,
    parse_group_scope,
    parse_lstart,
    parse_ps,
)
from ballastd.probes.protocol import CgroupProbe, ScopeState, TargetProbe, WorkloadUsageProbe
from ballastd.reservation import PidTarget
from ballastd.topology import Topology
from tests.fake_mac import GIB, MAC_BOOT, FakeMac, done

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


def every(rows: str) -> subprocess.CompletedProcess[str]:
    """``ps -A`` output: ``rows`` with a parent column, all children of PID 1."""
    fields = (line.split(maxsplit=1) for line in rows.splitlines())
    return done("".join(f"{pid} 1 {rest}\n" for pid, rest in fields))


@pytest.fixture
def mac() -> FakeMac:
    return FakeMac(ps=every(PS))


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


def test_usage_is_the_largest_member_of_the_group_only(mac: FakeMac, exists: list[bool]) -> None:
    probe = mac.groups()
    assert isinstance(probe, CgroupProbe)
    assert isinstance(probe, WorkloadUsageProbe)
    assert isinstance(probe, TargetProbe)
    usage = probe.read_workload_usage("job", SCOPE)
    assert usage.usage == {"host": 10240 * 1024}
    assert usage.populated
    assert "-A" in mac.calls[-1]
    assert probe.scope_state(SCOPE) is ScopeState.POPULATED


def test_ps_is_asked_for_one_column_per_option(mac: FakeMac, exists: list[bool]) -> None:
    mac.groups().survivors(SCOPE)
    columns = [b for a, b in zip(mac.calls[-1], mac.calls[-1][1:], strict=False) if a == "-o"]
    assert columns == ["pid=", "ppid=", "pgid=", "stat=", "rss=", "lstart="]


def test_absent_group_is_gone_without_asking_ps(mac: FakeMac, exists: list[bool]) -> None:
    exists[:] = [False]
    probe = mac.groups()
    assert probe.scope_state(SCOPE) is ScopeState.REMOVED
    with pytest.raises(ScopeGone):
        probe.read_workload_usage("job", SCOPE)
    assert mac.calls == []


def test_group_of_zombies_is_drained(mac: FakeMac, exists: list[bool]) -> None:
    mac.ps = every("4242 4242 Z 0 -\n")
    assert mac.groups().is_drained(SCOPE)


def test_reused_group_id_is_not_the_workload(mac: FakeMac, exists: list[bool]) -> None:
    mac.ps = every(f"4242 4242 S 500 {LATER}\n")
    assert mac.groups().is_drained(SCOPE)


def test_processes_sharing_pages_do_not_pay_off_the_charge_twice(
    mac: FakeMac, exists: list[bool]
) -> None:
    """Two processes sharing 4 GiB: ps says 8 GiB, but 4 GiB of an 8 GiB charge is owed."""
    kib = 4 * GIB // 1024
    mac.ps = every(f"4242 4242 S {kib} {T0}\n4243 4242 S {kib} {T0}\n")
    topology = Topology.unified(capacity_bytes=32 * GIB, floor_bytes=0)
    source = ProbeSweepSource(topology, mac.memory(), mac.groups())
    process = ProcessIdentity(
        boot_id=MAC_BOOT.lower(), pid=PGID, start_time_ticks=T0_EPOCH, cgroup_path=SCOPE
    )
    reading = source.read({"job": process})
    entry = LedgerEntry("job", WorkloadState.RUNNING, {"host": 8 * GIB}, reading.usage["job"])
    assert entry.debt("host") == 4 * GIB


def orphan(pid: int = 4243, started: str = LATER) -> subprocess.CompletedProcess[str]:
    return every(f"{pid} 4242 S 500 {started}\n")


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> dict[int, int]:
    found: dict[int, int] = {}

    def getsid(pid: int) -> int:
        if pid not in found:
            raise PermissionError
        return found[pid]

    monkeypatch.setattr(os, "getsid", getsid)
    return found


@pytest.mark.parametrize("session", [PGID, None])
def test_leaderless_group_without_proof_is_unknown(
    mac: FakeMac,
    exists: list[bool],
    sessions: dict[int, int],
    caplog: pytest.LogCaptureFixture,
    session: int | None,
) -> None:
    """The id may have been reused by a group whose own leader has exited, too."""
    if session is not None:
        sessions[4243] = session
    mac.ps = orphan()
    probe = mac.groups()
    for ask in (probe.is_populated, probe.is_drained, probe.scope_state):
        with pytest.raises(GroupUnproven):
            ask(SCOPE)
    for _ in range(2):
        usage = probe.read_workload_usage("job", SCOPE)
        assert (dict(usage.usage), usage.populated) == ({}, True)
    assert caplog.text.count("the charge stays held") == 1


def test_leaderless_group_of_another_session_is_a_reused_id(
    mac: FakeMac, exists: list[bool], sessions: dict[int, int]
) -> None:
    sessions[4243] = 77
    mac.ps = orphan()
    assert mac.groups().is_drained(SCOPE)


def test_known_member_proves_a_group_after_its_leader_exited(
    mac: FakeMac, exists: list[bool], sessions: dict[int, int]
) -> None:
    probe = mac.groups()
    assert [m.pid for m in probe.survivors(SCOPE)] == [4242, 4243]
    mac.ps = every(f"4243 4242 S 500 {LATER}\n4250 4242 S 500 {LATER}\n")
    assert probe.is_populated(SCOPE)
    mac.ps = orphan(4250)
    assert probe.is_populated(SCOPE), "seen while 4243 proved the group"
    mac.ps = orphan(4250, T0)
    with pytest.raises(GroupUnproven):
        probe.is_populated(SCOPE)


def test_evidence_ends_with_the_group(
    mac: FakeMac, exists: list[bool], sessions: dict[int, int]
) -> None:
    probe = mac.groups()
    probe.survivors(SCOPE)
    exists[:] = [False]
    mac.ps = every(f"1 1 S 500 {LATER}\n")
    assert probe.is_drained(SCOPE)
    exists[:] = [True]
    mac.ps = orphan()
    with pytest.raises(GroupUnproven):
        probe.is_populated(SCOPE)


def test_unreaped_leader_anchors_the_group(
    mac: FakeMac, exists: list[bool], sessions: dict[int, int]
) -> None:
    mac.ps = every(f"4242 4242 Z 0 -\n4243 4242 S 500 {LATER}\n")
    probe = mac.groups()
    with pytest.raises(GroupUnproven):
        probe.is_populated(SCOPE)
    probe.anchor(SCOPE)
    assert [m.pid for m in probe.survivors(SCOPE)] == [4243]
    probe.release_anchor(SCOPE)
    assert probe.is_populated(SCOPE), "4243 was seen while the group was anchored"


def test_only_the_largest_process_target_is_credited(mac: FakeMac) -> None:
    """Targets may be forks of one another; ps counts the pages they share in each."""
    sizes = {100: 3, 200: 5, 300: 5}

    def ps(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        pid = int(argv[-1])
        return done(f"{pid} {pid} S {sizes[pid]} {T0}\n")

    mac.ps = None
    mac.run = ps
    topology = Topology.unified(capacity_bytes=32 * GIB, floor_bytes=0)
    holds = {
        f"r{pid}": AttributedHold("unified", PidTarget(pid=pid, start_time_ticks=T0_EPOCH))
        for pid in sizes
    }
    probe = mac.groups()
    source = ProbeSweepSource(
        topology, mac.memory(), probe, targets=probe, targets_share_pages=True
    )
    assert source.read({}, holds).held == {"r300": 5 * 1024}
    assert source.read({}, {"r100": holds["r100"]}).held == {"r100": 3 * 1024}


def test_existing_group_ps_does_not_list_is_unknown(mac: FakeMac, exists: list[bool]) -> None:
    mac.ps = every(f"5000 5000 S 1 {T0}\n")
    with pytest.raises(ProbeError, match="lists no member") as info:
        mac.groups().scope_state(SCOPE)
    assert not isinstance(info.value, ScopeGone)
    exists[:] = [True, False]
    assert mac.groups().is_drained(SCOPE)


@pytest.mark.parametrize("rc", [0, 1])
def test_an_empty_list_of_processes_is_never_an_empty_group(
    mac: FakeMac, exists: list[bool], rc: int
) -> None:
    mac.ps = done(rc=rc)
    exists[:] = [True, False]
    with pytest.raises(ProbeError, match="lists no process"):
        mac.groups().is_drained(SCOPE)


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


BRANCH_SOURCES = (
    macos_private,
    macos_uma,
    process_group,
    macos_process,
    macos_components,
)


@pytest.mark.parametrize("source", BRANCH_SOURCES)
def test_macos_sources_have_no_inline_comments(source: Any) -> None:
    lines = io.StringIO(inspect.getsource(source))
    tokens = tokenize.generate_tokens(lines.readline)
    assert [t.string for t in tokens if t.type == tokenize.COMMENT] == []
