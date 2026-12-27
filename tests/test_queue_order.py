"""The queue policy decides who gets memory, and nothing else changes with it."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from ballastd.errors import LedgerError, UnsatisfiableCharge
from ballastd.ledger import CommitGuard, CommitReading
from ballastd.orchestrator import (
    Draining,
    InsufficientMemory,
    Orchestrator,
    QueuedBehind,
    WorkloadPolicy,
)
from ballastd.orchestrator.queue import AdmissionQueue, Ticket
from ballastd.ownership import OwnerIdentity
from ballastd.queuepolicy import POLICIES, Rules
from ballastd.store import StateStore
from tests.test_orchestrator_harness import UMA, SimHost, make_orchestrator, make_store, spec
from tests.test_reservations import assert_consistent, run

GIB = 2**30
SPECS = [spec(name, {"host": 40 * GIB}) for name in ("low", "mid", "high")]
PINNED = {
    "low": WorkloadPolicy(priority=1, evictable=False),
    "mid": WorkloadPolicy(priority=5, evictable=False),
    "high": WorkloadPolicy(priority=9, evictable=False),
}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[StateStore]:
    made = make_store(tmp_path)
    yield made
    made.close()


def orchestrator(
    store: StateStore, rules: Rules, policies: dict[str, WorkloadPolicy] | None = None
) -> Orchestrator:
    host = SimHost(UMA)
    orch = make_orchestrator(
        host, store, SPECS, policies=policies or PINNED, clock=time.monotonic_ns
    )
    orch.set_queue_rules(rules)
    return orch


async def asleep(orch: Orchestrator, count: int) -> None:
    """Until that many requests wait, and none is still on its way to that."""

    def busy() -> bool:
        status = orch.status()
        return bool(status.reserving or status.inflight)

    async with asyncio.timeout(10):
        while len(orch.queue_state().waiting) < count or busy():
            await asyncio.sleep(0.005)


Job = dict[str, object]


async def served(orch: Orchestrator, jobs: Sequence[Job], size: int = 40) -> list[str]:
    """Who gets the pool after who, if all of them wait before it is free."""
    await orch.sweep()
    blocker = await orch.reserve(50 * GIB, "blocker", ttl_s=60.0)
    got: list[str] = []

    async def one(name: str, job: Job) -> None:
        made = await orch.reserve(size * GIB, name, ttl_s=60.0, wait_s=30.0, **job)  # type: ignore[arg-type]
        got.append(name)
        await asyncio.sleep(0.01)
        orch.release_reservation(made.reservation.reservation_id, name)

    tasks = []
    for number, job in enumerate(jobs):
        given = dict(job)
        tasks.append(asyncio.ensure_future(one(str(given.pop("name")), given)))
        await asleep(orch, number + 1)
    orch.release_reservation(blocker.reservation.reservation_id, "blocker")
    await asyncio.wait_for(asyncio.gather(*tasks), 20)
    assert orch.queue_state().waiting == ()
    assert_consistent(orch)
    return got


def thread(name: str) -> OwnerIdentity:
    return OwnerIdentity(thread_id=name)


JOBS: list[Job] = [
    {"name": "a1", "identity": thread("ann"), "queue_priority": 1, "estimate_s": 90.0},
    {"name": "a2", "identity": thread("ann"), "queue_priority": 9, "estimate_s": 50.0},
    {"name": "b1", "identity": thread("bob"), "queue_priority": 5, "estimate_s": 5.0},
    {"name": "c1", "identity": thread("cat"), "queue_priority": 7},
]


@pytest.mark.parametrize(
    ("policy", "wanted"),
    [
        ("fifo", "a1 a2 b1 c1"),
        ("priority", "a2 c1 b1 a1"),
        ("shortest", "b1 a2 a1 c1"),
        ("fair_share", "a1 b1 c1 a2"),
        ("deadline", "a1 a2 b1 c1"),
    ],
)
def test_reservations_start_in_the_order_of_the_policy(
    store: StateStore, policy: str, wanted: str
) -> None:
    async def scenario() -> None:
        assert " ".join(await served(orchestrator(store, Rules(policy)), JOBS)) == wanted

    run(scenario())


def test_an_aged_request_is_not_starved_by_a_higher_priority(store: StateStore) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("priority", ageing_s=0.3))
        blocker = await orch.reserve(50 * GIB, "blocker", ttl_s=60.0)
        old = asyncio.ensure_future(orch.reserve(40 * GIB, "old", ttl_s=60.0, wait_s=20.0))
        await asleep(orch, 1)
        await asyncio.sleep(0.35)
        new = asyncio.ensure_future(
            orch.reserve(40 * GIB, "new", ttl_s=60.0, wait_s=20.0, queue_priority=1000)
        )
        await asleep(orch, 2)
        assert [t.owner for t, _, _ in orch.queue_state().waiting] == ["old", "new"]
        orch.release_reservation(blocker.reservation.reservation_id, "blocker")
        await asyncio.wait_for(old, 5)
        assert not new.done()
        new.cancel()
        await asyncio.gather(new, return_exceptions=True)
        assert orch.queue_state().waiting == ()

    run(scenario())


def test_workloads_wait_in_the_queue_with_the_priority_of_their_profile(
    store: StateStore,
) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("priority"))
        blocker = await orch.reserve(50 * GIB, "blocker", ttl_s=60.0)
        got: list[str] = []

        async def one(name: str) -> None:
            made = await orch.acquire(name, name, wait_s=30.0)
            got.append(name)
            await orch.release(made.lease.lease_id, name)

        tasks = []
        for number, name in enumerate(("low", "high", "mid")):
            tasks.append(asyncio.ensure_future(one(name)))
            await asleep(orch, number + 1)
        orch.release_reservation(blocker.reservation.reservation_id, "blocker")
        await asyncio.wait_for(asyncio.gather(*tasks), 20)
        assert got == ["high", "mid", "low"]
        assert_consistent(orch)

    run(scenario())


def test_without_an_order_small_work_still_passes_big_work(store: StateStore) -> None:
    """What the daemon always did, and still does unless somebody chooses a policy."""

    async def scenario() -> None:
        orch = orchestrator(store, Rules())
        await orch.reserve(40 * GIB, "blocker", ttl_s=60.0)
        big = asyncio.ensure_future(orch.reserve(40 * GIB, "big", ttl_s=60.0, wait_s=20.0))
        await asleep(orch, 1)
        made = await asyncio.wait_for(orch.reserve(10 * GIB, "small", ttl_s=60.0), 5)
        assert made.evicted == ()
        big.cancel()
        await asyncio.gather(big, return_exceptions=True)

    run(scenario())


def test_an_order_holds_small_work_back_unless_backfill_lets_it_pass(store: StateStore) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("fifo"))
        await orch.reserve(40 * GIB, "blocker", ttl_s=60.0)
        big = asyncio.ensure_future(orch.reserve(40 * GIB, "big", ttl_s=60.0, wait_s=20.0))
        await asleep(orch, 1)
        with pytest.raises(QueuedBehind) as refused:
            await asyncio.wait_for(orch.reserve(10 * GIB, "small", ttl_s=60.0), 5)
        assert refused.value.details() == [{"policy": "fifo", "ahead": 1, "retry_after_s": 1.0}]
        with pytest.raises(InsufficientMemory):
            await orch.reserve(45 * GIB, "huge", ttl_s=60.0)
        waiting = asyncio.ensure_future(orch.reserve(9 * GIB, "patient", ttl_s=60.0, wait_s=20.0))
        await asleep(orch, 2)
        orch.set_queue_rules(Rules("fifo", backfill=True))
        assert (await asyncio.wait_for(waiting, 5)).reservation.owner == "patient"
        assert not big.done()
        big.cancel()
        await asyncio.gather(big, return_exceptions=True)
        assert_consistent(orch)

    run(scenario())


def test_who_is_held_back_measures_nothing_meanwhile(store: StateStore) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("fifo"))
        await orch.reserve(40 * GIB, "blocker", ttl_s=60.0)
        before = orch.ledger.generation
        waiting = [
            asyncio.ensure_future(orch.reserve(size * GIB, "next", ttl_s=60.0, wait_s=0.6))
            for size in (40, 5, 5, 5, 5)
        ]
        found = await asyncio.gather(*waiting, return_exceptions=True)
        assert any(isinstance(each, InsufficientMemory) for each in found)
        assert orch.ledger.generation - before <= 4 * len(waiting)

    run(scenario())


@pytest.mark.parametrize("policy", POLICIES)
def test_no_policy_lets_work_evict_a_higher_priority(store: StateStore, policy: str) -> None:
    async def scenario() -> None:
        orch = orchestrator(
            store,
            Rules(policy),
            {"high": WorkloadPolicy(priority=9), "low": WorkloadPolicy(priority=1)},
        )
        made = await orch.acquire("high", "agent", workload_id="high")
        with pytest.raises(InsufficientMemory):
            await orch.reserve(40 * GIB, "x", ttl_s=60.0, queue_priority=1000, wait_s=0.1)
        with pytest.raises(InsufficientMemory):
            await orch.acquire("low", "y", wait_s=0.1)
        assert [w.workload_id for w in orch.status().workloads if w.state.value == "running"] == [
            "high"
        ]
        await orch.release(made.lease.lease_id, "agent")
        low = await orch.acquire("low", "y", workload_id="low")
        assert (await orch.acquire("high", "agent")).evicted == ("low",)
        assert low.evicted == ()
        assert_consistent(orch)

    run(scenario())


def test_a_better_one_that_comes_during_an_eviction_does_not_undo_it(store: StateStore) -> None:
    """Once something is stopped for a request, that request gets the memory."""

    async def scenario() -> None:
        host = SimHost(UMA)
        host.behaviour["victim"] = "stubborn"
        orch = make_orchestrator(host, store, SPECS, policies={}, clock=time.monotonic_ns)
        orch.set_queue_rules(Rules("priority"))
        await orch.acquire("low", "agent", workload_id="victim")
        first = asyncio.ensure_future(orch.reserve(40 * GIB, "first", ttl_s=60.0))
        async with asyncio.timeout(5):
            while not orch.ledger.locked_pools():
                await asyncio.sleep(0)
        late = asyncio.ensure_future(
            orch.reserve(40 * GIB, "late", ttl_s=60.0, wait_s=20.0, queue_priority=1000)
        )
        made = await asyncio.wait_for(first, 10)
        assert made.evicted == ("victim",)
        orch.release_reservation(made.reservation.reservation_id, "first")
        assert (await asyncio.wait_for(late, 10)).reservation.owner == "late"
        assert_consistent(orch)

    run(scenario())


def test_a_waiting_workload_leaves_nothing_behind(store: StateStore) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("fifo"))
        await orch.reserve(50 * GIB, "blocker", ttl_s=60.0)
        with pytest.raises(InsufficientMemory):
            await orch.acquire("low", "a", wait_s=0.05)
        cancelled = asyncio.ensure_future(orch.acquire("low", "b", wait_s=20.0))
        await asleep(orch, 1)
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        assert orch.queue_state().waiting == ()
        drained = asyncio.ensure_future(orch.acquire("low", "c", wait_s=20.0))
        await asleep(orch, 1)
        await asyncio.wait_for(orch.drain_all(), 5)
        with pytest.raises(Draining):
            await drained
        assert orch.store.list_leases() == ()
        assert_consistent(orch)

    run(scenario())


def test_a_request_above_the_commit_limit_holds_nobody_up(
    store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("fifo"))
        orch.set_commit_guard(CommitGuard(True, 0))
        read = orch._sweeper.read
        commit = CommitReading(16 * GIB, 16 * GIB)
        monkeypatch.setattr(orch._sweeper, "read", lambda *a: replace(read(*a), commit=commit))
        big = asyncio.ensure_future(
            orch.reserve(20 * GIB, "big", ttl_s=60.0, wait_s=30.0, evict=False)
        )
        await asleep(orch, 1)
        await orch.reserve(GIB, "small", ttl_s=60.0, evict=False)
        assert not big.done()
        big.cancel()
        await asyncio.gather(big, return_exceptions=True)

    run(scenario())


def test_the_state_says_who_holds_nobody_up() -> None:
    """The middle one waits behind the first, does not fit, and is passed in its other pool."""
    room: list[int | None] = [None]
    queue = AdmissionQueue(lambda: 100, dict, lambda: room[0])

    def ticket(name: str, pools: set[str], fits: bool, amount: int = 1) -> Ticket:
        since = queue.arrival_ns()
        needs = frozenset(pools)
        return Ticket(name, "reservation", name, needs, amount, since, lambda: fits)

    queue.join(ticket("a", {"gpu"}, True))
    queue.join(ticket("b", {"gpu", "ram"}, False, 9))
    queue.join(ticket("c", {"ram"}, True))
    queue.configure(Rules("fifo", 30.0, True))
    assert [turn for _, _, turn in queue.state().waiting] == [True, False, True]
    assert queue.state().passed == {"b"}
    queue.configure(Rules("fifo", 30.0, False))
    assert queue.state().passed == frozenset()
    room[0] = 5
    queue.changed()
    assert queue.state().passed == {"b"}
    assert [each.id for each, _, _ in queue.state().waiting] == ["a", "c", "b"]


def test_zero_exact_fit_and_oversized_reservations_never_join_the_queue(
    store: StateStore,
) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("fifo"))
        await orch.sweep()
        with pytest.raises(LedgerError, match="at least one byte"):
            await orch.reserve(0, "zero", ttl_s=60.0, wait_s=1.0)
        with pytest.raises(UnsatisfiableCharge):
            await orch.reserve(60 * GIB + 1, "over", ttl_s=60.0, wait_s=1.0)
        with pytest.raises(UnsatisfiableCharge):
            await orch.reserve(64 * GIB, "huge", ttl_s=60.0, wait_s=1.0)
        assert orch.queue_state().waiting == ()
        exact = await orch.reserve(60 * GIB, "exact", ttl_s=60.0)
        assert exact.reservation.bytes == 60 * GIB
        with pytest.raises(InsufficientMemory):
            await orch.reserve(1, "one", ttl_s=60.0)
        orch.release_reservation(exact.reservation.reservation_id, "exact")
        held = await orch.reserve(10 * GIB, "held", ttl_s=60.0)
        rest = await orch.reserve(50 * GIB, "rest", ttl_s=60.0)
        assert rest.reservation.bytes == 50 * GIB
        orch.release_reservation(held.reservation.reservation_id, "held")
        orch.release_reservation(rest.reservation.reservation_id, "rest")
        assert_consistent(orch)

    run(scenario())


def test_a_cancelled_waiter_that_returns_goes_to_the_end(store: StateStore) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("fifo"))
        blocker = await orch.reserve(50 * GIB, "blocker", ttl_s=60.0)
        first = asyncio.ensure_future(orch.reserve(40 * GIB, "first", ttl_s=60.0, wait_s=20.0))
        await asleep(orch, 1)
        second = asyncio.ensure_future(orch.reserve(40 * GIB, "second", ttl_s=60.0, wait_s=20.0))
        await asleep(orch, 2)
        first.cancel()
        cancelled = await asyncio.gather(first, return_exceptions=True)
        assert isinstance(cancelled[0], asyncio.CancelledError)
        assert [row.owner for row in store.list_reservations()] == ["blocker"]
        await asleep(orch, 1)
        assert [ticket.owner for ticket, _, _ in orch.queue_state().waiting] == ["second"]
        again = asyncio.ensure_future(orch.reserve(40 * GIB, "first", ttl_s=60.0, wait_s=20.0))
        await asleep(orch, 2)
        assert [ticket.owner for ticket, _, _ in orch.queue_state().waiting] == ["second", "first"]
        orch.release_reservation(blocker.reservation.reservation_id, "blocker")
        held = await asyncio.wait_for(second, 5)
        assert held.reservation.owner == "second"
        assert not again.done()
        orch.release_reservation(held.reservation.reservation_id, "second")
        again_held = await asyncio.wait_for(again, 5)
        assert again_held.reservation.owner == "first"
        orch.release_reservation(again_held.reservation.reservation_id, "first")
        assert orch.queue_state().waiting == ()
        assert_consistent(orch)

    run(scenario())


def test_a_cancelled_waiter_stays_cancelled_when_notified_in_the_same_turn(
    store: StateStore,
) -> None:
    """A wake-up in the same turn as the cancel must not keep the waiter, or give it the memory."""

    async def scenario() -> None:
        orch = orchestrator(store, Rules("fifo"))
        blocker = await orch.reserve(50 * GIB, "blocker", ttl_s=60.0)
        waiting = asyncio.ensure_future(orch.reserve(40 * GIB, "waiter", ttl_s=60.0, wait_s=2.0))
        await asleep(orch, 1)
        orch.set_queue_rules(Rules("fifo"))
        waiting.cancel()
        async with asyncio.timeout(1.0):
            cancelled = await asyncio.gather(waiting, return_exceptions=True)
        assert isinstance(cancelled[0], asyncio.CancelledError)
        assert [row.owner for row in store.list_reservations()] == ["blocker"]
        orch.release_reservation(blocker.reservation.reservation_id, "blocker")
        await orch.sweep()
        assert store.list_reservations() == ()
        assert orch.queue_state().waiting == ()
        assert_consistent(orch)

    run(scenario())


def test_identity_is_kept_from_the_wait_through_admit_and_release(store: StateStore) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("fair_share"))
        blocker = await orch.reserve(50 * GIB, "blocker", ttl_s=60.0)
        who = OwnerIdentity(thread_id="ann", run_id="run-1", job_id="job-9")
        waiting = asyncio.ensure_future(
            orch.reserve(
                40 * GIB,
                "proc",
                ttl_s=60.0,
                wait_s=20.0,
                identity=who,
                queue_priority=3,
                estimate_s=12.0,
            )
        )
        await asleep(orch, 1)
        ticket, _, _ = orch.queue_state().waiting[0]
        assert (ticket.owner, ticket.priority, ticket.estimate_s) == ("ann", 3, 12.0)
        assert [row.owner for row in store.list_reservations()] == ["blocker"]
        shares = orch.queue_state().shares
        assert shares["ann"].held == 0
        assert shares["blocker"].held == 50 * GIB
        orch.release_reservation(blocker.reservation.reservation_id, "blocker")
        made = await asyncio.wait_for(waiting, 5)
        assert made.reservation.owner == "proc"
        assert made.reservation.identity == who
        listed = store.list_reservations()
        assert listed[0].identity == who
        orch.release_reservation(made.reservation.reservation_id, "proc")
        assert store.list_reservations() == ()
        assert orch.queue_state().waiting == ()
        assert_consistent(orch)

    run(scenario())


def test_run_and_job_without_a_thread_keep_the_owner_as_the_share(store: StateStore) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("fair_share"))
        blocker = await orch.reserve(50 * GIB, "blocker", ttl_s=60.0)
        who = OwnerIdentity(run_id="run-1", job_id="job-9")
        waiting = asyncio.ensure_future(
            orch.reserve(40 * GIB, "proc", ttl_s=60.0, wait_s=20.0, identity=who)
        )
        await asleep(orch, 1)
        ticket, _, _ = orch.queue_state().waiting[0]
        assert ticket.owner == "proc"
        orch.release_reservation(blocker.reservation.reservation_id, "blocker")
        made = await asyncio.wait_for(waiting, 5)
        assert made.reservation.identity == who
        orch.release_reservation(made.reservation.reservation_id, "proc")
        assert_consistent(orch)

    run(scenario())


def test_fair_share_lets_the_owner_that_holds_less_pass_a_larger_holder(
    store: StateStore,
) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules("fair_share"))
        holder = await orch.reserve(
            40 * GIB, "ann-held", ttl_s=60.0, identity=OwnerIdentity(thread_id="ann")
        )
        blocker = await orch.reserve(20 * GIB, "blocker", ttl_s=60.0)
        got: list[str] = []

        async def one(name: str, thread: str) -> None:
            made = await orch.reserve(
                10 * GIB,
                name,
                ttl_s=60.0,
                wait_s=20.0,
                identity=OwnerIdentity(thread_id=thread),
            )
            got.append(name)
            await asyncio.sleep(0.01)
            orch.release_reservation(made.reservation.reservation_id, name)

        first = asyncio.ensure_future(one("ann-next", "ann"))
        await asleep(orch, 1)
        second = asyncio.ensure_future(one("bob", "bob"))
        await asleep(orch, 2)
        assert [ticket.owner for ticket, _, _ in orch.queue_state().waiting] == ["bob", "ann"]
        orch.release_reservation(blocker.reservation.reservation_id, "blocker")
        await asyncio.wait_for(asyncio.gather(first, second), 10)
        assert got == ["bob", "ann-next"]
        orch.release_reservation(holder.reservation.reservation_id, "ann-held")
        assert_consistent(orch)

    run(scenario())


@pytest.mark.parametrize(
    ("policy", "large", "small", "wanted"),
    [
        ("priority", {"queue_priority": 9}, {"queue_priority": 1}, ["large", "small"]),
        ("deadline", {}, {}, ["small", "large"]),
    ],
)
def test_priority_and_deadline_ignore_the_size_of_the_request(
    store: StateStore,
    policy: str,
    large: Job,
    small: Job,
    wanted: list[str],
) -> None:
    async def scenario() -> None:
        orch = orchestrator(store, Rules(policy))
        blocker = await orch.reserve(50 * GIB, "blocker", ttl_s=60.0)
        got: list[str] = []

        async def one(name: str, size: int, job: Job) -> None:
            given = dict(job)
            wait_s = 8.0 if name == "small" and policy == "deadline" else 20.0
            made = await orch.reserve(size * GIB, name, ttl_s=60.0, wait_s=wait_s, **given)  # type: ignore[arg-type]
            got.append(name)
            await asyncio.sleep(0.01)
            orch.release_reservation(made.reservation.reservation_id, name)

        first = asyncio.ensure_future(one("large", 40, large))
        await asleep(orch, 1)
        second = asyncio.ensure_future(one("small", 20, small))
        await asleep(orch, 2)
        assert [ticket.owner for ticket, _, _ in orch.queue_state().waiting] == wanted
        orch.release_reservation(blocker.reservation.reservation_id, "blocker")
        await asyncio.wait_for(asyncio.gather(first, second), 10)
        assert got == wanted
        assert_consistent(orch)

    run(scenario())
