from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from ballastd.errors import LeaseAlreadyArmed, LeaseAlreadyBound, LeaseOwnerMismatch
from ballastd.lease import (
    Lease,
    ProcessIdentity,
    arm,
    bind,
    check_release,
    expires_at_ns,
    is_expired,
    renew,
)

NS = 1_000_000_000
BOOT = "6f1c2c1e-0000-4000-8000-000000000001"


def _lease(**kw: object) -> Lease:
    base: dict[str, object] = {
        "lease_id": "l1",
        "workload_id": "w1",
        "owner": "agent-a",
        "created_at_ns": 100 * NS,
        "ttl_s": 60.0,
        "idle_ttl_s": 10.0,
    }
    base.update(kw)
    return Lease.model_validate(base)


def _proc(pid: int = 4242, ticks: int = 99) -> ProcessIdentity:
    return ProcessIdentity(boot_id=BOOT, pid=pid, start_time_ticks=ticks, cgroup_path="/b.slice")


class TestTimers:
    def test_unarmed_lease_never_expires(self) -> None:
        lease = _lease()
        assert expires_at_ns(lease) is None
        assert not is_expired(lease, now_ns=10**18)

    @given(st.integers(min_value=0, max_value=10**6))
    def test_timer_starts_at_eviction_verification_not_creation(self, wait_s: int) -> None:
        # However long eviction takes, the owner's full idle window remains after it.
        lease = _lease()
        verified = lease.created_at_ns + wait_s * NS
        armed = arm(lease, eviction_verified_at_ns=verified)
        assert expires_at_ns(armed) == verified + 10 * NS
        assert not is_expired(armed, now_ns=verified + 10 * NS - 1)
        assert is_expired(armed, now_ns=verified + 10 * NS)

    def test_renew_extends_idle_but_not_hard_ttl(self) -> None:
        armed = arm(_lease(), eviction_verified_at_ns=200 * NS)
        renewed = renew(armed, owner="agent-a", now_ns=255 * NS)
        assert expires_at_ns(renewed) == 260 * NS  # hard ttl: 200 + 60
        assert expires_at_ns(renew(armed, owner="agent-a", now_ns=205 * NS)) == 215 * NS

    def test_renew_does_not_arm(self) -> None:
        renewed = renew(_lease(), owner="agent-a", now_ns=150 * NS)
        assert not renewed.armed
        assert expires_at_ns(renewed) is None

    def test_double_arm_rejected(self) -> None:
        armed = arm(_lease(), eviction_verified_at_ns=200 * NS)
        with pytest.raises(LeaseAlreadyArmed):
            arm(armed, eviction_verified_at_ns=300 * NS)

    def test_arm_before_creation_rejected(self) -> None:
        with pytest.raises(ValidationError):
            arm(_lease(), eviction_verified_at_ns=1)

    def test_no_timers_means_no_expiry(self) -> None:
        lease = arm(_lease(ttl_s=None, idle_ttl_s=None), eviction_verified_at_ns=200 * NS)
        assert expires_at_ns(lease) is None


class TestOwnership:
    def test_release_by_owner_ok(self) -> None:
        check_release(_lease(), owner="agent-a")

    def test_release_by_other_rejected(self) -> None:
        with pytest.raises(LeaseOwnerMismatch):
            check_release(_lease(), owner="agent-b")

    def test_renew_by_other_rejected(self) -> None:
        with pytest.raises(LeaseOwnerMismatch):
            renew(_lease(), owner="agent-b", now_ns=200 * NS)


class TestProcessBinding:
    def test_bind_once(self) -> None:
        bound = bind(_lease(), _proc())
        assert bound.process == _proc()
        with pytest.raises(LeaseAlreadyBound):
            bind(bound, _proc(pid=1))

    def test_pid_reuse_is_a_different_process(self) -> None:
        assert _proc().same_process(_proc())
        assert not _proc().same_process(_proc(ticks=100))
        other_boot = ProcessIdentity(boot_id="other", pid=4242, start_time_ticks=99)
        assert not _proc().same_process(other_boot)

    @pytest.mark.parametrize(
        "kw",
        [
            {"pid": 0},
            {"pid": -1},
            {"pid": "42"},
            {"start_time_ticks": -1},
            {"cgroup_path": "relative"},
            {"boot_id": ""},
        ],
    )
    def test_invalid_identity_rejected(self, kw: dict[str, object]) -> None:
        base: dict[str, object] = {"boot_id": BOOT, "pid": 1, "start_time_ticks": 0}
        with pytest.raises(ValidationError):
            ProcessIdentity.model_validate({**base, **kw})
