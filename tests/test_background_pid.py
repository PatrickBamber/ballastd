"""Reservation attribution when a shell has already exited."""

import pytest

from ballastd.orchestrator.attribution import Claim, HostAttributor, conflict
from ballastd.probes.process_group import ProcessGroupProbe, group_scope, parse_ps
from tests.fake_mac import FakeMac, done

T0 = "Tue Dec 22 09:05:01 2026"
LATER = "Tue Dec 22 10:05:01 2026"
T0_EPOCH = 1797930301
PGID = 4242
SCOPE = group_scope(PGID, T0_EPOCH)


def test_background_pid_without_leader(monkeypatch: pytest.MonkeyPatch) -> None:
    mac = FakeMac()
    probe = mac.groups()
    child = parse_ps(f"4243 4242 S 2048 {LATER}")[0]
    processes = {child.pid: child}
    monkeypatch.setattr(ProcessGroupProbe, "process", lambda self, pid: processes.get(pid))
    host = HostAttributor(probe)
    target = host.resolve_pid(child.pid)
    claim = Claim(target, host.group_of(target), "unified")
    assert claim.group is not None
    assert conflict(claim, [], []) is None
    assert conflict(claim, [SCOPE], [])
    assert conflict(claim, [group_scope(PGID, T0_EPOCH + 7200)], [])
    mac.ps = done(f"4243 1 4242 S 2048 {LATER}\n4245 4243 4242 S 4096 {LATER}")
    assert probe.read_trees({"job": target}, []) == {"job": 4096 * 1024}
    assert probe.read_trees({"job": target}, [SCOPE]) == {}
    mac.ps = done(f"4243 1 4242 S 2048 {T0}")
    assert probe.read_trees({"job": target}, []) == {}
