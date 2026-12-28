"""Tiers, dependencies, the critical path and ageing, without any other process."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from itertools import permutations, product
from pathlib import Path
from typing import Any

import pytest

from ballastd_coord import mcp, rules, settings
from ballastd_coord.config import DEFAULT_TEXT, Config, ConfigError, QueueSettings, parse
from ballastd_coord.critical import MOST_IDS, TIERS, Node, Plan, analyse, circle, identifiers
from ballastd_coord.dependencies import UNKNOWN, DependencyError, Graph
from ballastd_coord.overview import lines, overview
from ballastd_coord.queuepolicy import Rules
from ballastd_coord.registry import Entry, Job, LinksUnreadable, Registry

NOW = 1000.0


def node(name: str, *needs: str, **more: Any) -> Node:
    return Node(name, depends_on=frozenset(needs), **{"joined": NOW, **more})


def order(plan: Plan, *, now: float = NOW, ageing_s: float = 300, boost: float = 100) -> list[str]:
    places = plan.places(now, ageing_s, boost)
    return sorted(places, key=places.__getitem__)


def test_the_tiers_are_further_apart_than_all_other_points_together() -> None:
    assert list(TIERS) == ["critical", "high", "normal", "background"]
    lowest = [Node("low", tier=tier, priority=-1000) for tier in TIERS]
    points = [analyse([each]).standings["low"].points for each in lowest]
    best = analyse(
        [node("a", tier="background", priority=1000)]
        + [node(f"b{number}", "a", tier="background") for number in range(1000)]
    )
    assert points == [29000, 19000, 9000, -1000]
    assert best.standings["a"].points == 8900 < points[2]


@pytest.mark.parametrize("tier", list(TIERS))
def test_priority_still_orders_the_jobs_of_one_tier(tier: str) -> None:
    jobs = [Node(str(number), tier=tier, priority=number) for number in (-1000, 0, 7, 1000)]
    assert order(analyse(jobs)) == ["1000", "7", "0", "-1000"]


def test_the_critical_path_is_the_longest_chain_by_count() -> None:
    plan = analyse(
        [
            node("a"),
            node("b", "a"),
            node("c", "b"),
            node("x"),
            node("y", "x"),
            node("z", "x"),
            node("alone"),
        ]
    )
    assert plan.path == ("a", "b", "c")
    assert (plan.standings["a"].length, plan.standings["a"].unblocks) == (3, 2)
    assert (plan.standings["x"].length, plan.standings["x"].unblocks) == (2, 2)
    assert plan.standings["alone"].points == TIERS["normal"]
    assert not plan.in_seconds
    assert order(plan)[:4] == ["a", "b", "c", "x"]


def test_estimates_make_the_path_the_longest_in_seconds() -> None:
    jobs = [node("a"), node("b", "a"), node("c", "b"), node("x"), node("y", "x", estimate_s=900.0)]
    plan = analyse([replace(each, estimate_s=each.estimate_s or 10.0) for each in jobs])
    assert plan.path == ("x", "y")
    assert plan.in_seconds
    assert plan.standings["x"].length == 910
    mixed = analyse([node("a", estimate_s=10.0), node("b", "a", estimate_s=30.0), node("c", "b")])
    assert mixed.standings["c"].length == 20


def test_what_a_critical_job_waits_for_becomes_critical_itself() -> None:
    plan = analyse(
        [
            node("deep", tier="background"),
            node("mid", "deep"),
            node("top", "mid", tier="critical"),
            node("high", tier="high", priority=1000),
        ]
    )
    assert plan.standings["deep"].tier == "critical"
    assert order(plan)[0] == "deep"
    assert plan.path == ("deep", "mid", "top")


def test_the_path_of_a_higher_tier_comes_before_a_longer_one() -> None:
    plan = analyse(
        [node("a"), node("b", "a"), node("c", "b"), node("x"), node("y", "x", tier="high")]
    )
    assert plan.path == ("x", "y")


def test_background_work_that_unblocks_goes_before_background_work_that_does_not() -> None:
    jobs = [node("old", tier="background", joined=NOW - 100, priority=1000)]
    jobs += [node("root", tier="background"), node("leaf", "root", tier="background")]
    assert order(analyse(jobs))[0] == "root"


def test_ties_go_to_the_longer_wait_and_then_to_the_smaller_id() -> None:
    plan = analyse([node("b"), node("a"), node("c", joined=NOW - 1)])
    assert order(plan) == ["c", "a", "b"]


def test_the_order_does_not_depend_on_the_order_of_the_input() -> None:
    jobs = [
        node("a", estimate_s=0.1),
        node("b", "a", estimate_s=0.2, tier="background"),
        node("c", "a", "b", estimate_s=0.7),
        node("d", tier="high", joined=NOW - 5),
        node("e", "d", estimate_s=3.3, joined=NOW - 400),
        node("f", tier="critical"),
    ]
    first = analyse(jobs)
    for each in permutations(jobs):
        again = analyse(each)
        assert (again, order(again)) == (first, order(first))


def test_a_job_that_waits_long_enough_passes_every_newer_one() -> None:
    old = node("old", tier="background", priority=-1000, joined=0.0)

    def newest(now: float, **more: float) -> str:
        rival = node("new", tier="critical", priority=1000, joined=now)
        jobs = [old, rival, node("leaf", "new", tier="critical", joined=now)]
        return order(analyse(jobs), now=now, **more)[0]

    assert newest(300) == "new"
    assert newest(600) == "new"
    assert newest(700) == "old"
    assert newest(10_000_000, ageing_s=0) == "new"
    assert newest(700, boost=1) == "new"
    assert newest(300 + 40_000, boost=1) == "old"


def test_a_circle_from_a_damaged_file_ends_and_changes_no_other_order() -> None:
    plan = analyse([node("a", "b"), node("b", "a"), node("c", "a"), node("free", tier="high")])
    assert set(plan.standings) == {"a", "b", "c", "free"}
    assert order(plan)[0] == "free"


def test_a_long_chain_needs_no_recursion() -> None:
    jobs = [node("0"), *(node(str(each), str(each - 1)) for each in range(1, 3000))]
    plan = analyse(jobs)
    assert plan.path[0] == "0"
    assert len(plan.path) == 3000


def test_a_circle_is_found_with_its_way() -> None:
    needs = {"a": ["b"], "b": ["c"], "c": ["me"], "d": ["d"]}
    assert circle(["d", "a"], "me", lambda each: needs.get(each, [])) == ("a", "b", "c", "me")
    assert circle(["d", "b"], "you", lambda each: needs.get(each, [])) == ()


def test_identifiers_are_bounded_and_strict() -> None:
    ids = [f"{number:012x}" for number in range(MOST_IDS + 1)]
    assert identifiers([f"{ids[0]},{ids[1]}", ids[0]]) == (ids[0], ids[1])
    assert identifiers(["ab" * 16]) == ("ab" * 16,)
    for wrong in (
        "",
        "a",
        ids[0] + ",",
        ids[0].upper().replace("0", "A"),
        "../" + ids[0],
        "x" * 99,
    ):
        with pytest.raises(ValueError, match="no job ID"):
            identifiers([wrong])
    with pytest.raises(ValueError, match="more than 32"):
        identifiers(ids)


@pytest.fixture
def registry(tmp_path: Path) -> Registry:
    return Registry(tmp_path)


def add(registry: Registry, name: str, **more: Any) -> Entry:
    return registry.add(Job(id="", kind=more.pop("kind", "batch"), name=name, **more))


def graph(registry: Registry) -> Graph:
    return Graph(registry, 10.0)


def test_dependencies_block_until_they_succeed(registry: Registry) -> None:
    with registry.locked():
        first = add(registry, "first")
        second = add(registry, "second")
        needed, _ = graph(registry).check([first.job.id, second.job.id], [])
        met: set[str] = set()
        assert graph(registry).verdict(needed, met, allow_failed=False) == (needed, "")
        first.leave("succeeded")
        assert graph(registry).verdict(needed, met, allow_failed=False) == (needed[1:], "")
        second.leave("succeeded")
        assert graph(registry).verdict(needed, met, allow_failed=False) == ((), "")
        (registry.directory / "ended.json").unlink()
        assert graph(registry).verdict(needed, met, allow_failed=False) == ((), "")


@pytest.mark.parametrize("state", ["failed", "cancelled", "gave_up", "dependency_failed", "lost"])
def test_a_dependency_that_did_not_succeed_bars_the_job(registry: Registry, state: str) -> None:
    with registry.locked():
        first = add(registry, "first")
        first.leave(state)
        found = graph(registry)
        pending, why = found.verdict([first.job.id], set(), allow_failed=False)
        assert (pending, why.endswith(f"ended as {state}")) == ((), True)
        allowed = found.verdict([first.job.id], set(), allow_failed=True)
        assert (allowed == ((), "")) is (state != "lost")


def test_a_job_whose_end_nobody_saw_never_counts_as_done(registry: Registry) -> None:
    with registry.locked():
        for allow_failed in (False, True):
            _, why = graph(registry).verdict(["0" * 12], set(), allow_failed=allow_failed)
            assert "nobody saw how" in why
        first = add(registry, "first")
        first.leave("succeeded")
        (registry.directory / "ended.json").write_text("{damaged")
        assert graph(registry).state(first.job.id) == UNKNOWN


def test_what_cannot_be_is_refused(registry: Registry) -> None:
    with registry.locked():
        waits, runs = add(registry, "waits"), add(registry, "runs")
        runs.update(state="running")
        ended = add(registry, "ended")
        ended.leave("succeeded")
        found = graph(registry)
        with pytest.raises(DependencyError, match="there is no job"):
            found.check(["f" * 12], [])
        with pytest.raises(DependencyError, match="there is no job"):
            found.check([], ["f" * 12])
        for late in (runs, ended):
            with pytest.raises(DependencyError, match="has begun or ended"):
                found.check([], [late.job.id])
        with pytest.raises(DependencyError, match="cannot depend on itself"):
            found.check([waits.job.id], [], me=waits.job.id)
        waits.leave()
        runs.leave()


def test_circles_are_refused(registry: Registry) -> None:
    with registry.locked():
        a = add(registry, "a")
        b = add(registry, "b", depends_on=(a.job.id,))
        with pytest.raises(DependencyError, match="wait for each other"):
            graph(registry).check([a.job.id], [a.job.id])
        with pytest.raises(DependencyError, match=f"this job -> {b.job.id} -> {a.job.id} -> this"):
            graph(registry).check([b.job.id], [a.job.id])
        found = graph(registry)
        assert found.check([a.job.id], [b.job.id]) == ((a.job.id,), (b.job.id,))
        c = add(registry, "c", blocks=(a.job.id,))
        found.link(c.job.id, [a.job.id])
        with pytest.raises(DependencyError, match="wait for each other"):
            graph(registry).check([a.job.id], [c.job.id])
        for each in (a, b, c):
            each.leave()


def test_a_job_cannot_wait_for_the_one_that_started_it(registry: Registry) -> None:
    with registry.locked():
        outer = add(registry, "outer")
        inner = add(registry, "inner", parent=outer.job.id)
        waits = add(registry, "waits", depends_on=(outer.job.id,))
        found = graph(registry)
        for needed in (outer, waits):
            with pytest.raises(DependencyError, match="wait for each other"):
                found.check([needed.job.id], [], parent=inner.job.id)
        assert found.check([outer.job.id], []) == ((outer.job.id,), ())
        for each in (outer, inner, waits):
            each.leave()


def test_links_are_written_for_the_other_job_and_forgotten_with_it(registry: Registry) -> None:
    with registry.locked():
        target, first = add(registry, "target"), add(registry, "first")
        graph(registry).link(first.job.id, [target.job.id])
        assert graph(registry).needed(target.job) == (first.job.id,)
        gone = add(registry, "gone")
        graph(registry).link(gone.job.id, [target.job.id])
        graph(registry).unlink(gone.job.id)
        assert registry.links() == {target.job.id: (first.job.id,)}
        target.leave("succeeded")
        assert registry.links() == {}
        first.leave()
        gone.leave()


def block(registry: Registry, target: Entry, name: str) -> Entry:
    """A new job that blocks ``target``, declared as ``bcoord run --blocks`` does it."""
    found = graph(registry)
    _, blocks = found.check([], [target.job.id])
    entry = add(registry, name, blocks=blocks)
    found.link(entry.job.id, blocks)
    return entry


def test_only_blockers_that_have_not_ended_count_for_the_limit(registry: Registry) -> None:
    with registry.locked():
        target = add(registry, "target")
        for number in range(MOST_IDS + 5):
            block(registry, target, str(number)).leave("succeeded")
        live = [block(registry, target, f"live{number}") for number in range(MOST_IDS)]
        assert registry.links() == {target.job.id: tuple(each.job.id for each in live)}
        with pytest.raises(DependencyError, match="32 jobs block"):
            block(registry, target, "one more")
        live[0].leave("succeeded")
        block(registry, target, "in its place").leave("succeeded")
        for each in (*live[1:], target):
            each.leave("succeeded")


@pytest.mark.parametrize("state", ["failed", "cancelled", "lost"])
def test_a_blocker_that_failed_is_kept_until_the_blocked_job_has_seen_it(
    registry: Registry, state: str
) -> None:
    with registry.locked():
        target = add(registry, "target")
        bad = block(registry, target, "bad")
        bad.leave(state)
        for number in range(3):
            block(registry, target, str(number)).leave("succeeded")
        found = graph(registry)
        assert bad.job.id in found.needed(target.job)
        _, why = found.verdict(found.needed(target.job), set(), allow_failed=False)
        assert why.endswith(f"ended as {state}")
        target.leave("dependency_failed")
        assert registry.links() == {}


def test_blockers_that_failed_cannot_fill_the_file_beyond_what_is_read(registry: Registry) -> None:
    with registry.locked():
        target = add(registry, "target")
        for number in range(2 * MOST_IDS):
            block(registry, target, str(number)).leave("failed")
        with pytest.raises(DependencyError, match="jobs block job"):
            block(registry, target, "one more")
        found, met = graph(registry), set[str]()
        assert found.verdict(found.needed(target.job), met, allow_failed=True) == ((), "")
        found.settle(target.job, met)
        assert registry.links() == {}
        block(registry, target, "one more").leave("succeeded")
        target.leave()


def test_blockers_that_count_as_done_are_forgotten_and_no_other(registry: Registry) -> None:
    with registry.locked():
        target, other = add(registry, "target"), add(registry, "other")
        first, second = block(registry, target, "first"), block(registry, target, "second")
        third = block(registry, other, "third")
        found = graph(registry)
        found.settle(target.job, {first.job.id, third.job.id})
        left = {target.job.id: (second.job.id,), other.job.id: (third.job.id,)}
        assert registry.links() == found.links == left
        for each in (target, other, first, second, third):
            each.leave()


@pytest.mark.parametrize("text", ["{", "[]", '{"x": []}', '{"%s": 5}' % ("a" * 12), "[" * 99999])
def test_damaged_links_are_an_error_and_never_no_links(registry: Registry, text: str) -> None:
    with registry.locked():
        (registry.directory / "links.json").write_text(text)
        if text == "[]":
            (registry.directory / "links.json").write_text("[1]")
        with pytest.raises(LinksUnreadable):
            registry.links()
    shown = overview(Config(), registry, None)
    assert "links.json" in shown["problem"]
    assert lines(shown) == [f"problem: {shown['problem']}"]


def test_only_the_newest_ends_are_kept(registry: Registry) -> None:
    with registry.locked():
        done = Job(id="0" * 12, kind="batch", name="x")
        for number in range(515):
            registry.note_end(replace(done, id=f"{number:012x}"), "succeeded", "")
        assert len(registry.ended()) == 512
        assert f"{514:012x}" in registry.ended()


def test_the_largest_job_file_can_be_read_again(registry: Registry) -> None:
    ids = tuple(f"{number:032x}" for number in range(MOST_IDS))
    with registry.locked():
        entry = add(
            registry,
            "\U0001f600" * 60,
            why="\U0001f600" * 500,
            thread='"' * 512,
            run_id='"' * 512,
            depends_on=ids,
            blocks=ids,
            blocked_on=(*ids, *(each[::-1] for each in ids[1:])),
            submitted="f" * 32,
        )
        assert [job.id for job in registry.jobs()] == [entry.job.id]
        assert registry.jobs()[0].blocked_on == entry.job.blocked_on
        entry.leave()


@pytest.mark.parametrize(
    "wrong", [{"tier": "urgent"}, {"depends_on": "x"}, {"blocks": [1]}, {"blocked_on": ["../x"]}]
)
def test_a_job_file_with_wrong_dependencies_is_left_out(
    registry: Registry, wrong: dict[str, object]
) -> None:
    with registry.locked():
        entry = add(registry, "one")
        path = next((registry.directory / "jobs").glob("*.json"))
        data = json.loads(path.read_text()) | wrong
        path.write_text(json.dumps(data).ljust(path.stat().st_size))
        assert registry.jobs() == []
        entry.leave()


def job(name: str, kind: str = "batch", state: str = "waiting", **more: Any) -> Job:
    return Job(id=name, kind=kind, name=name, state=state, **more)


def test_a_benchmark_that_depends_on_a_batch_job_does_not_hold_it_back() -> None:
    build = job("build")
    bench = job("bench", "benchmark", blocked_on=("build",))
    assert rules.turn_reason([build, bench], build) is None
    ready = replace(bench, blocked_on=())
    assert "a benchmark has its turn" in str(rules.turn_reason([build, ready], build))
    running = replace(build, state="running")
    assert rules.must_pause([running, bench], "build") is None
    assert rules.must_pause([running, ready], "build") is not None


def test_what_a_running_batch_job_waits_for_goes_before_a_benchmark() -> None:
    outer = job("outer", state="running")
    inner = job("inner", parent="outer", blocked_on=("other",))
    other = job("other")
    bench = job("bench", "benchmark")
    jobs = [outer, inner, other, bench]
    assert "batch jobs still run: outer" in str(rules.turn_reason(jobs, bench))
    assert rules.turn_reason(jobs, other) is None
    paused = replace(other, state="paused")
    assert rules.turn_reason([outer, inner, paused, bench], bench) is None


def test_a_job_that_goes_on_after_it_submitted_a_dependent_still_holds_up_a_benchmark() -> None:
    outer = job("outer", state="running")
    bench = job("bench", "benchmark")
    for kind in ("batch", "benchmark"):
        later = job("later", kind, parent="outer", submitted="f" * 32, blocked_on=("outer",))
        assert rules.turn_reason([outer, later, bench], bench) is not None


def test_what_a_submitted_job_depends_on_does_not_run_beside_the_one_that_submitted_it() -> None:
    needed = job("needed", "benchmark")
    for kind in ("batch", "benchmark"):
        busy = job("busy", kind, "running")
        later = job("later", parent="busy", submitted="f" * 32, blocked_on=("needed",))
        assert "busy" in str(rules.turn_reason([busy, later, needed], needed))
        assert rules.behind([busy, later, needed], "needed") == {"needed", "later"}
        nested = replace(later, submitted="")
        assert rules.turn_reason([busy, nested, needed], needed) is None


@pytest.mark.parametrize("more", [[], [Job("second", "benchmark", "second")]])
def test_what_a_benchmark_waits_for_does_not_wait_for_that_benchmark(more: list[Job]) -> None:
    bench = job("bench", "benchmark", "running")
    inner = job("inner", "benchmark", parent="bench", blocked_on=("needed",))
    for state in ("waiting", "paused"):
        needed = job("needed", state=state)
        jobs = [bench, inner, needed, *more]
        assert rules.turn_reason(jobs, needed) is None
        assert rules.must_pause(jobs, "needed") is None
        assert rules.must_pause([bench, needed, *more], "needed") is not None


def test_what_the_holder_of_memory_waits_for_does_not_queue_for_memory() -> None:
    holder = job("holder", state="running", memory_bytes=8)
    inner = job("inner", parent="holder", blocked_on=("needed",))
    needed, big = job("needed", memory_bytes=1), job("big", memory_bytes=8)
    places = {"big": (-9.0, 0.0, "big"), "needed": (-1.0, 0.0, "needed")}

    def why(*jobs: Job) -> str | None:
        queue = Rules("priority", 300)
        return rules.queue_reason(
            jobs, needed, queue, turns={}, now=NOW, fits=lambda _: False, places=places
        )

    assert why(holder, needed, big) is not None
    assert why(holder, inner, needed, big) is None


@pytest.mark.parametrize("huge", [1e308, float("inf"), float("nan"), 10**400])
def test_a_huge_estimate_of_a_damaged_file_breaks_no_order(huge: float) -> None:
    jobs = [node("a", estimate_s=huge), node("b", "a", estimate_s=huge), node("c")]
    assert order(analyse(jobs)) == ["a", "b", "c"]


def test_a_block_is_not_forgotten_while_the_blocked_job_cannot_be_read(
    registry: Registry,
) -> None:
    with registry.locked():
        target, other = add(registry, "target"), add(registry, "other")
        registry.write_links({"e" * 32: ("d" * 12,)})
        graph(registry).link("c" * 12, [target.job.id])
        assert registry.links() == {"e" * 32: ("d" * 12,), target.job.id: ("c" * 12,)}
        registry.write_links({f"{each:012x}": ("d" * 12,) for each in range(600)})
        graph(registry).link("c" * 12, [other.job.id])
        assert len(registry.links()) == 513
        target.leave()
        other.leave()


def test_benchmarks_take_their_turns_by_the_critical_path() -> None:
    old, new = job("old", "benchmark", since=1.0), job("new", "benchmark", since=2.0)
    assert rules.turn_reason([old, new], old) is None
    places = {"old": (-10000.0, 1.0, "old"), "new": (-30000.0, 2.0, "new")}
    assert rules.turn_reason([old, new], new, places) is None
    assert "another benchmark is first: new" in str(rules.turn_reason([old, new], old, places))


def test_jobs_that_wait_for_memory_take_their_turns_by_the_critical_path() -> None:
    low = job("low", memory_bytes=1, since=1.0)
    root = job("root", memory_bytes=1, since=2.0)
    leaf = job("leaf", memory_bytes=1, since=1.5, blocked_on=("root",))
    places = {"root": (-3.0, 2.0, "root"), "leaf": (-2.0, 1.5, "leaf"), "low": (-1.0, 1.0, "low")}

    def why(mine: Job, *jobs: Job) -> str | None:
        return rules.queue_reason(
            jobs,
            mine,
            Rules("priority", 300),
            turns={},
            now=NOW,
            fits=lambda _: True,
            places=places,
        )

    assert why(root, low, root, leaf) is None
    assert why(low, low, root, leaf) == "others are ahead (critical path): root (root)"
    ready = replace(leaf, blocked_on=())
    assert why(low, low, ready) == "others are ahead (critical path): leaf (leaf)"
    assert why(low, low, leaf) is None


def test_a_job_is_ready_for_all_others_as_soon_as_its_dependency_ended(
    registry: Registry,
) -> None:
    with registry.locked():
        root = add(registry, "root")
        leaf = add(registry, "leaf", depends_on=(root.job.id,), blocked_on=(root.job.id,))
        before = {each.name: each for each in graph(registry).jobs}
        assert before["leaf"].blocked_on == (root.job.id,)
        assert before["leaf"].joined == leaf.job.since
        root.leave("succeeded")
        seen = graph(registry).jobs[0]
        assert (seen.name, seen.blocked_on) == ("leaf", ())
        assert seen.ready_at >= leaf.job.since
        leaf.leave()


def test_the_time_spent_on_dependencies_is_no_waiting_time() -> None:
    assert job("a", since=5.0).joined == 5.0
    assert job("a", since=5.0, ready_at=90.0).joined == 90.0


def test_the_order_is_in_force_only_if_a_job_asks_for_it(registry: Registry) -> None:
    base, queue = Rules("shortest", 300, True), QueueSettings()
    with registry.locked():
        plain = add(registry, "plain", priority=5)
        assert graph(registry).order(queue, base, NOW) == (base, None)
        tiered = add(registry, "tiered", tier="high")
        rules_now, places = graph(registry).order(queue, base, time.time())
        assert rules_now == Rules("priority", 300, True)
        assert places is not None
        assert min(places, key=places.__getitem__) == tiered.job.id
        off = replace(queue, critical_path=False)
        assert graph(registry).order(off, base, NOW) == (base, None)
        plain.leave()
        tiered.leave()


def test_the_overview_shows_order_blocks_and_path(registry: Registry) -> None:
    with registry.locked():
        runs = add(registry, "runs", state="running", tier="background")
        old = add(registry, "old", tier="background")
        root = add(registry, "root")
        for entry in (old, root):
            entry.update(since=time.time() - 10)
        leaf = add(
            registry,
            "leaf",
            tier="critical",
            depends_on=(root.job.id,),
            blocked_on=(root.job.id,),
        )
    shown = overview(Config(enabled=True), registry, None)
    assert shown["order"] == "critical_path"
    assert [each["name"] for each in shown["running"]] == ["runs"]
    assert [(each["position"], each["name"]) for each in shown["queued"]] == [
        (1, "root"),
        (2, "old"),
    ]
    assert shown["queued"][0]["effective_tier"] == "critical"
    assert shown["blocked"][0]["waiting_on"] == [
        {"id": root.job.id, "name": "root", "state": "waiting"}
    ]
    assert shown["blocked"][0]["waited_s"] is None
    late = overview(Config(enabled=True, queue=QueueSettings(ageing_s=0.001)), registry, None)
    assert late["queued"][0]["score"] > shown["queued"][0]["score"]
    for part in ("running", "blocked"):
        assert late[part][0]["score"] == shown[part][0]["score"]
    path = shown["critical_path"]
    assert (path["current"], path["jobs"]) == (root.job.id, [root.job.id, leaf.job.id])
    text = "\n".join(lines(shown))
    assert "queued 1: root" in text
    assert "normal raised to critical" in text
    assert f"waits for root ({root.job.id}), waiting" in text
    for each in (runs, old, root, leaf):
        each.close()
    assert lines(overview(Config(), registry, None))[-1] == "jobs: none"


def test_the_overview_shows_the_order_in_which_jobs_really_start(registry: Registry) -> None:
    config = Config(enabled=True, queue=QueueSettings(policy="priority"))
    with registry.locked():
        entries = [
            add(registry, "small", memory_bytes=1, priority=1),
            add(registry, "large", memory_bytes=1, priority=9),
            add(registry, "plain"),
            add(registry, "hold", kind="benchmark", state="running"),
            add(registry, "low", kind="benchmark", priority=1),
            add(registry, "high", kind="benchmark", priority=9),
            add(registry, "quick", kind="latency", memory_bytes=1),
        ]
        for age, entry in enumerate(reversed(entries)):
            entry.update(since=time.time() - age)
    shown = overview(config, registry, None)
    names = [each["name"] for each in shown["queued"]]
    assert names == ["quick", "low", "high", "plain", "large", "small"]
    assert (shown["order"], shown["benchmark_order"]) == ("priority", "arrival")
    assert lines(shown)[0] == "order: priority, benchmarks by arrival"
    with registry.locked():
        jobs = registry.jobs()
        waiting = [job for job in jobs if job.kind == "benchmark" and job.state == "waiting"]
        real = []
        jobs = [job for job in jobs if job.name in ("low", "high")]
        while waiting:
            real.append(next(job for job in waiting if rules.turn_reason(jobs, job) is None))
            waiting.remove(real[-1])
            jobs.remove(real[-1])
        assert [job.name for job in real] == ["low", "high"]
        entries[4].update(tier="background")
    shown = overview(config, registry, None)
    names = [each["name"] for each in shown["queued"]]
    assert names == ["quick", "high", "low", "plain", "large", "small"]
    assert (shown["order"], shown["benchmark_order"]) == ("critical_path", "critical_path")
    for entry in entries:
        entry.close()


def test_what_a_running_job_waits_for_is_shown_before_the_benchmarks(registry: Registry) -> None:
    with registry.locked():
        outer = add(registry, "outer", state="running")
        bench = add(registry, "bench", kind="benchmark")
        inner = add(registry, "inner", parent=outer.job.id)
        jobs = registry.jobs()
        assert rules.turn_reason(jobs, inner.job) is None
        assert rules.turn_reason(jobs, bench.job) is not None
    shown = overview(Config(enabled=True), registry, None)
    assert [each["name"] for each in shown["queued"]] == ["inner", "bench"]
    for entry in (outer, bench, inner):
        entry.close()


def names_in_order(jobs: list[Job]) -> list[str]:
    ready = [each for each in jobs if each.state == "waiting"]
    return [each.name for each in rules.upcoming(jobs, ready, Rules(), turns={}, now=NOW)]


def start_order(jobs: list[Job]) -> list[set[str]]:
    """What starts together, by the rules that count. Benchmarks end before other jobs do."""
    found = []
    while any(each.state == "waiting" for each in jobs):
        waiting = [each for each in jobs if each.state == "waiting"]
        if start := {each.id for each in waiting if rules.turn_reason(jobs, each) is None}:
            found.append(start)
            jobs = [replace(each, state="running") if each.id in start else each for each in jobs]
            continue
        go_on = {
            each.id
            for each in jobs
            if each.state == "paused" and rules.must_pause(jobs, each.id) is None
        }
        if go_on:
            jobs = [replace(each, state="running") if each.id in go_on else each for each in jobs]
            continue
        parents = {each.parent for each in jobs}
        done = [each for each in jobs if each.state == "running" and each.id not in parents]
        first = min(done, key=lambda each: each.kind != "benchmark")
        jobs = [each for each in jobs if each is not first]
    return found


def test_a_child_of_a_paused_batch_job_is_shown_where_it_starts() -> None:
    jobs = [
        job("outer", state="paused", since=1.0),
        job("b1", "benchmark", "running", since=2.0),
        job("b2", "benchmark", since=3.0),
        job("child", parent="outer", since=4.0),
    ]
    assert start_order(jobs) == [{"b2"}, {"child"}]
    assert names_in_order(jobs) == ["b2", "child"]
    resumed = [replace(jobs[0], state="running"), *jobs[1:]]
    assert start_order(resumed)[0] == {"child"}
    assert names_in_order(resumed) == ["child", "b2"]


def begun_jobs() -> list[list[Job]]:
    """A job ``outer``, maybe one in it and a benchmark, as far as the rules let them begin."""
    kinds = ("", "latency", "batch", "benchmark")
    found = []
    for mid, mid_state, outer_state, bench in product(
        kinds, ("running", "paused"), ("running", "paused"), (False, True)
    ):
        if mid_state == "paused" and mid != "batch":
            continue
        jobs = [job("outer", state=outer_state, since=1.0)]
        if mid:
            jobs.append(job("mid", mid, mid_state, parent="outer", since=2.0))
        other = job("bench", "benchmark", since=3.0)
        if bench and rules.turn_reason([*jobs, other], other) is not None:
            continue
        found.append([*jobs, replace(other, state="running")] if bench else jobs)
    return found


def test_the_shown_order_is_the_start_order_for_every_mix_of_nested_jobs() -> None:
    checked = 0
    for begun in begun_jobs():
        parents = ["", *(each.id for each in begun)]
        kinds = ("latency", "batch", "benchmark")
        for mix in product(product(kinds, parents), repeat=3):
            waiting = [
                job(f"w{number}", kind, parent=parent, since=4.0 + number)
                for number, (kind, parent) in enumerate(mix)
            ]
            jobs = [*begun, *waiting]
            paused = [each.id for each in begun if each.state == "paused"]
            if any(rules.must_pause(jobs, each) is None for each in paused):
                continue
            at = {name: step for step, names in enumerate(start_order(jobs)) for name in names}
            steps = [at[name] for name in names_in_order(jobs)]
            assert steps == sorted(steps), (mix, names_in_order(jobs))
            checked += 1
    assert checked > 5000


def test_the_defaults_of_the_settings() -> None:
    assert parse("").queue == parse(DEFAULT_TEXT).queue == QueueSettings()
    queue = QueueSettings()
    assert (queue.ageing_s, queue.ageing_boost) == (300, 100)
    assert (queue.default_tier, queue.critical_path) == ("normal", True)
    names = ("ageing_boost", "default_tier", "critical_path")
    assert {f"queue.{name}" for name in names} <= set(settings.KEYS)


@pytest.mark.parametrize(
    ("key", "typed", "found"),
    [
        ("ageing_boost", "0.01", 0.01),
        ("ageing_boost", "1000000", 1e6),
        ("default_tier", "background", "background"),
        ("critical_path", "false", False),
    ],
)
def test_the_settings_can_be_changed(key: str, typed: str, found: object) -> None:
    name = f"queue.{key}"
    text = settings.replaced(DEFAULT_TEXT, name, settings.literal(name, typed))
    assert getattr(parse(text).queue, key) == found


@pytest.mark.parametrize(
    "wrong",
    [
        *("ageing_boost = 0", "ageing_boost = -1", "ageing_boost = 1000001", "ageing_boost = nan"),
        *("ageing_boost = inf", "ageing_boost = true", 'ageing_boost = "1"'),
        *('default_tier = "urgent"', "default_tier = 1", 'default_tier = ""'),
        *('critical_path = "on"', "critical_path = 1", "ageing_s = nan", "tier = 1"),
    ],
)
def test_wrong_settings_are_refused(wrong: str) -> None:
    with pytest.raises(ConfigError, match=r"\[queue\]"):
        parse(f"[queue]\n{wrong}\n")


def _submit(**given: object) -> str:
    """What the MCP server says is wrong with these arguments of ``submit_job``."""
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "submit_job", "arguments": {"command": ["true"], **given}},
    }
    answer = mcp.Server(allow_submit=True).handle(message)
    assert answer is not None
    result = answer["result"]
    assert isinstance(result, dict)
    return str(result["structuredContent"].get("error", ""))


def test_mcp_checks_the_same_as_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    one = "a" * 12
    asked: list[tuple[str, ...]] = []

    def bcoord(*arguments: str, **_: object) -> bytes:
        asked.append(arguments)
        return b'{"state": "queued"}'

    monkeypatch.setattr(mcp, "_bcoord", bcoord)
    assert "one of critical" in _submit(tier="urgent")
    for name in ("depends_on", "blocks"):
        assert "wrong form" in _submit(**{name: ["--force"]})
        assert "wrong form" in _submit(**{name: [f"{one},{one}"]})
        assert "list of text" in _submit(**{name: one})
        assert "at most 32" in _submit(**{name: [one] * 33})
    assert "true or false" in _submit(allow_failed_dependencies="yes")
    assert asked == []
    given = {"tier": "high", "depends_on": [one, "b" * 32], "blocks": ["c" * 12]}
    assert _submit(**given, allow_failed_dependencies=True) == ""
    assert _submit(depends_on=[], blocks=[]) == ""
    assert asked[0][2:-2] == (
        "--tier=high",
        f"--depends-on={one},{'b' * 32}",
        f"--blocks={'c' * 12}",
        "--allow-failed-dependencies",
    )
    assert asked[1] == ("submit", "--json", "--", "true")


def test_mcp_describes_the_new_fields() -> None:
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    answer = mcp.Server(allow_submit=True).handle(message)
    assert answer is not None
    tool = next(each for each in answer["result"]["tools"] if each["name"] == "submit_job")
    fields = tool["inputSchema"]["properties"]
    assert fields["tier"]["enum"] == list(TIERS)
    assert fields["depends_on"]["maxItems"] == MOST_IDS
    assert "pattern" in fields["depends_on"]["items"]
    assert fields["command"]["minItems"] == 1
