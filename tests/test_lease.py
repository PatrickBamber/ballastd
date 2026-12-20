from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from ballastd.errors import (
    LeaseAlreadyArmed,
    LeaseAlreadyBound,
    LeaseError,
    LeaseExpired,
    LeaseOwnerMismatch,
    LeaseTimeError,
)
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
from ballastd.strict import MAX_BYTES
from tests.helpers import BOOT_ID

NS = 1_000_000_000
OTHER_BOOT = "6f1c2c1e-0000-4000-8000-000000000002"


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


def _armed(at: int = 200 * NS, **kw: object) -> Lease:
    return arm(_lease(**kw), eviction_verified_at_ns=at)


def _proc(
    pid: int = 4242, ticks: int = 99, cgroup: str = "/ballast.slice/w1.scope"
) -> ProcessIdentity:
    return ProcessIdentity(boot_id=BOOT_ID, pid=pid, start_time_ticks=ticks, cgroup_path=cgroup)


class TestTimers:
    def test_unarmed_lease_never_expires(self) -> None:
        lease = _lease()
        assert expires_at_ns(lease) is None
        assert not is_expired(lease, now_ns=10**18)

    @given(st.integers(min_value=0, max_value=10**6))
    def test_timer_starts_at_eviction_verification_not_creation(self, wait_s: int) -> None:
        lease = _lease()
        verified = lease.created_at_ns + wait_s * NS
        armed = arm(lease, eviction_verified_at_ns=verified)
        assert expires_at_ns(armed) == verified + 10 * NS
        assert not is_expired(armed, now_ns=verified + 10 * NS - 1)
        assert is_expired(armed, now_ns=verified + 10 * NS)

    def test_renew_extends_idle_but_not_hard_ttl(self) -> None:
        lease = _armed()
        for t in range(205, 256, 5):  # renew inside every idle window
            lease = renew(lease, owner="agent-a", now_ns=t * NS, boot_id=BOOT_ID)
        assert expires_at_ns(lease) == 260 * NS  # hard ttl: 200 + 60 caps the idle extension
        first = renew(_armed(), owner="agent-a", now_ns=205 * NS, boot_id=BOOT_ID)
        assert expires_at_ns(first) == 215 * NS

    def test_double_arm_rejected(self) -> None:
        with pytest.raises(LeaseAlreadyArmed):
            arm(_armed(), eviction_verified_at_ns=300 * NS)

    def test_arm_before_creation_is_a_lease_error_not_validation_error(self) -> None:
        with pytest.raises(LeaseTimeError):
            arm(_lease(), eviction_verified_at_ns=1)

    def test_no_timers_means_no_expiry(self) -> None:
        assert expires_at_ns(_armed(ttl_s=None, idle_ttl_s=None)) is None

    def test_sub_millisecond_durations_rejected(self) -> None:
        # P2-01 / Gemini #11: a positive TTL must never round to a zero-length timer.
        with pytest.raises(ValidationError):
            _lease(idle_ttl_s=1e-10)
        assert expires_at_ns(_armed(ttl_s=None, idle_ttl_s=0.001)) == 200 * NS + 1_000_000

    def test_unrepresentable_deadline_rejected(self) -> None:
        with pytest.raises(LeaseTimeError):
            arm(_lease(created_at_ns=0), eviction_verified_at_ns=MAX_BYTES - 1)


class TestNoResurrection:
    """P1-05 (Astra) / Gemini #11: expired leases cannot be renewed; clocks never go back."""

    def test_renew_at_exact_expiry_rejected(self) -> None:
        armed = _armed(ttl_s=None)
        with pytest.raises(LeaseExpired):
            renew(armed, owner="agent-a", now_ns=210 * NS, boot_id=BOOT_ID)

    def test_renew_after_expiry_rejected(self) -> None:
        with pytest.raises(LeaseExpired):
            renew(_armed(), owner="agent-a", now_ns=10**15, boot_id=BOOT_ID)

    def test_renew_just_before_expiry_ok(self) -> None:
        renewed = renew(_armed(ttl_s=None), owner="agent-a", now_ns=210 * NS - 1, boot_id=BOOT_ID)
        assert not is_expired(renewed, now_ns=210 * NS)

    def test_renewal_clock_cannot_move_backwards(self) -> None:
        renewed = renew(_armed(), owner="agent-a", now_ns=205 * NS, boot_id=BOOT_ID)
        with pytest.raises(LeaseTimeError):
            renew(renewed, owner="agent-a", now_ns=204 * NS, boot_id=BOOT_ID)
        with pytest.raises(LeaseTimeError):
            renew(_armed(), owner="agent-a", now_ns=199 * NS, boot_id=BOOT_ID)

    def test_renew_unarmed_rejected(self) -> None:
        with pytest.raises(LeaseError):
            renew(_lease(), owner="agent-a", now_ns=150 * NS, boot_id=BOOT_ID)

    def test_renew_after_reboot_rejected(self) -> None:
        bound = bind(_armed(), _proc())
        with pytest.raises(LeaseExpired, match="previous boot"):
            renew(bound, owner="agent-a", now_ns=201 * NS, boot_id=OTHER_BOOT)
        renew(bound, owner="agent-a", now_ns=201 * NS, boot_id=BOOT_ID)

    def test_every_change_bumps_revision(self) -> None:
        lease = _lease()
        armed = arm(lease, eviction_verified_at_ns=200 * NS)
        bound = bind(armed, _proc())
        renewed = renew(bound, owner="agent-a", now_ns=201 * NS, boot_id=BOOT_ID)
        assert [x.revision for x in (lease, armed, bound, renewed)] == [0, 1, 2, 3]

    def test_renewed_unarmed_lease_is_invalid(self) -> None:
        with pytest.raises(ValidationError):
            _lease(last_renewed_at_ns=150 * NS)


class TestOwnership:
    def test_release_by_owner_ok(self) -> None:
        check_release(_lease(), owner="agent-a")

    def test_release_by_other_rejected(self) -> None:
        with pytest.raises(LeaseOwnerMismatch):
            check_release(_lease(), owner="agent-b")

    def test_renew_by_other_rejected(self) -> None:
        with pytest.raises(LeaseOwnerMismatch):
            renew(_armed(), owner="agent-b", now_ns=200 * NS, boot_id=BOOT_ID)


class TestProcessIdentity:
    """P1-06 (Astra) / Gemini #7: canonical identity and safe cgroup paths."""

    def test_bind_once(self) -> None:
        bound = bind(_lease(), _proc())
        assert bound.process == _proc()
        with pytest.raises(LeaseAlreadyBound):
            bind(bound, _proc(pid=1))

    def test_pid_reuse_is_a_different_process(self) -> None:
        assert _proc().same_process(_proc())
        assert not _proc().same_process(_proc(ticks=100))
        other_boot = ProcessIdentity(
            boot_id=OTHER_BOOT, pid=4242, start_time_ticks=99, cgroup_path="/b.slice/w1.scope"
        )
        assert not _proc().same_process(other_boot)

    def test_containment_includes_cgroup(self) -> None:
        moved = _proc(cgroup="/other.slice/x.scope")
        assert _proc().same_process(moved)
        assert not _proc().same_containment(moved)
        assert _proc().same_containment(_proc())

    @pytest.mark.parametrize(
        "kw",
        [
            {"pid": 0},
            {"pid": -1},
            {"pid": "42"},
            {"pid": 2**22 + 1},
            {"start_time_ticks": -1},
            {"start_time_ticks": 2**63},
            {"boot_id": ""},
            {"boot_id": "   "},
            {"boot_id": "not-a-uuid"},
            {"boot_id": BOOT_ID.upper()},
            {"boot_id": BOOT_ID + "\x00"},
            {"cgroup_path": "relative"},
            {"cgroup_path": "/"},
            {"cgroup_path": "/../other"},
            {"cgroup_path": "/a/../../etc"},
            {"cgroup_path": "/a//b"},
            {"cgroup_path": "/a/./b"},
            {"cgroup_path": "/a/"},
            {"cgroup_path": "/a\x00b"},
            {"cgroup_path": "/a\nb"},
            {"cgroup_path": None},
        ],
    )
    def test_invalid_identity_rejected(self, kw: dict[str, object]) -> None:
        base: dict[str, object] = {
            "boot_id": BOOT_ID,
            "pid": 1,
            "start_time_ticks": 0,
            "cgroup_path": "/ballast.slice/w1.scope",
        }
        with pytest.raises(ValidationError):
            ProcessIdentity.model_validate({**base, **kw})

    def test_missing_cgroup_rejected(self) -> None:
        with pytest.raises(ValidationError):
            ProcessIdentity.model_validate({"boot_id": BOOT_ID, "pid": 1, "start_time_ticks": 0})
