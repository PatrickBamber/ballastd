"""The simulator of the adaptive trial: like the real ``Optimiser``, and sound arithmetic."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from benchmark import adaptive, adaptive_report, standin
from benchmark.adaptive import GIB, Machine, make_days, make_policy

from ballastd.autosettings import AutoSettings
from ballastd.orchestrator.optimise import AutoMode, Candidate, Kept, Optimiser, _Stop
from ballastd.shadow import Rule, ShadowArm, Sight

_NS = 10**9


class RealMachine(Machine):
    """The simulated machine, but ballastd's own ``Optimiser`` decides when to stop what."""

    def __init__(self, days: adaptive.Days, settings: AutoSettings, mode: AutoMode) -> None:
        super().__init__(days, make_policy("off"))
        self.policy.settings = settings
        self.now: float = 0
        self.tick = 0
        self.outside = 0.0
        self.loop = asyncio.new_event_loop()
        host = SimpleNamespace(
            closing=False,
            last_sweep_error=None,
            store=SimpleNamespace(
                get_workload=lambda name: SimpleNamespace(spec_name=name),
                start_times=lambda _: (),
            ),
            ledger=SimpleNamespace(entries=list, topology=SimpleNamespace(pool_ids=())),
            sweep_age_s=lambda: 0.0,
            now_ns=lambda: round(self.now * _NS),
            status=self._status,
        )
        machine = self

        class Real(Optimiser):
            def _options(self) -> tuple[list[Candidate], list[Kept]]:
                return [
                    Candidate(o.name, o.name, 0, o.idle_s, {"uma": round(o.gib * GIB)})
                    for o in machine.options(machine.tick)
                ], []

            async def _stop(self, candidate: Candidate, plan_id: str, *, guard: Any = None) -> Any:
                if not guard():
                    return _Stop(candidate, skipped=("busy", ""))
                machine.now += machine._unload(candidate.workload_id, machine.tick)
                machine.out.log.append((machine.tick, candidate.workload_id))
                return _Stop(candidate, asyncio.create_task(asyncio.sleep(0, True)))

        self.real = Real(cast(Any, host), {}, idle_after_s=900.0, settings=settings)
        self.real.set_auto(mode)

    def _status(self) -> SimpleNamespace:
        pool = SimpleNamespace(
            capacity=round(adaptive.CAPACITY_GIB * GIB),
            admissible=round(self.room(self.outside) * GIB),
        )
        return SimpleNamespace(
            draining=False,
            inconsistent=False,
            unverified={},
            inflight=0,
            stopping=0,
            reserving=0,
            starting={"uma": ("x",) if self.settling(self.tick) else ()},
            headroom={"uma": pool},
        )

    def _optimise(self, now: int, outside: float) -> None:
        self.now = self.tick = now
        self.outside = outside
        self.real.sample_pressure()
        if self.real._pressure:
            self.loop.run_until_complete(self.real.automatic())


@pytest.mark.parametrize("scenario", adaptive_report.SCENARIOS)
@pytest.mark.parametrize(
    ("mode", "changes"),
    [
        ("balanced", {}),
        ("aggressive", {}),
        ("balanced", {"balanced_room_percent": 30, "stops_per_pass": 3, "cooldown_s": 30}),
        ("aggressive", {"protect_recent_s": 5400}),
    ],
)
def test_the_simulated_optimiser_stops_what_the_real_one_stops(
    scenario: str, mode: AutoMode, changes: dict[str, float]
) -> None:
    days = make_days(scenario, 1)
    settings = AutoSettings.model_validate(changes)
    real = RealMachine(days, settings, mode)
    expected = real.run().log
    real.loop.close()
    assert Machine(days, adaptive.Policy(mode, settings, mode)).run().log == expected
    if scenario != "batch":
        assert expected


class ShadowMachine(Machine):
    """The simulated machine, but the shadow mode of ballastd decides, and is obeyed."""

    def __init__(self, days: adaptive.Days, settings: AutoSettings) -> None:
        super().__init__(days, adaptive.Policy("shadow", settings))
        self.arm = ShadowArm(Rule("balanced", settings))

    def _optimise(self, now: int, outside: float) -> None:
        sights = [
            Sight(o.name, o.name, round((now - o.idle_s) * _NS), True, {"p": round(o.gib * GIB)})
            for o in self.options(now)
        ]
        pools = {"p": (round(adaptive.CAPACITY_GIB * GIB), round(self.room(outside) * GIB))}
        for stop in self.arm.decide(now * _NS, pools, sights, settled=not self.settling(now)):
            took = self._unload(stop.workload_id, now)
            self.arm._quiet_until_ns += round(took * _NS)
            self.out.log.append((now, stop.workload_id))
        self.arm._gone.clear()


@pytest.mark.parametrize("scenario", adaptive_report.SCENARIOS)
@pytest.mark.parametrize("changes", [{}, {"stops_per_pass": 3, "protect_recent_s": 2700}])
def test_the_shadow_mode_decides_like_the_real_one(
    scenario: str, changes: dict[str, float]
) -> None:
    days = make_days(scenario, 2)
    settings = AutoSettings.model_validate({"balanced_room_percent": 25, **changes})
    real = RealMachine(days, settings, "balanced")
    expected = real.run().log
    real.loop.close()
    assert ShadowMachine(days, settings).run().log == expected
    assert expected


def test_the_same_seed_gives_the_same_days_and_another_seed_others() -> None:
    assert make_days("shift", 5) == make_days("shift", 5)
    assert make_days("shift", 5).needs != make_days("shift", 6).needs


def test_the_seeds_that_tune_check_and_score_are_apart() -> None:
    sets = [set(s) for s in (adaptive.TUNING_SEEDS, adaptive.CHECK_SEEDS, adaptive.SCORED_SEEDS)]
    assert len(set.union(*sets)) == sum(map(len, sets))


def test_the_controller_backs_off_fast_and_stays_inside_the_limits() -> None:
    controller = adaptive.Controller()
    controller.regretted()
    assert controller.percent == 5
    controller.short()
    assert controller.percent == 7
    for _ in range(50):
        controller.short()
    assert controller.percent == 50
    for _ in range(50):
        controller.regretted()
    assert controller.percent == 0.5


def test_the_learner_spares_what_is_needed_every_few_minutes() -> None:
    learner = adaptive.Learner()
    for _ in range(20):
        learner.used("often", 1200)
        learner.used("rarely", 40000)
    often = adaptive.Option("often", 40, 100, 900)
    rarely = adaptive.Option("rarely", 10, 100, 900)
    assert learner.choose([often, rarely], 30, 10) == rarely
    assert learner.choose([often], 30, 10) is None
    assert learner.choose([often], 30, 1) == often


_GOOD = (
    '{"balanced_room_percent": 5, "balanced_pressure_s": 60, "cooldown_s": 60, "stops_per_pass": 1}'
)


@pytest.mark.parametrize(
    ("answer", "valid"),
    [
        (_GOOD, True),
        (f"```json\n{_GOOD}\n```", True),
        (_GOOD.replace("5,", "500,", 1), False),
        (_GOOD.replace("cooldown_s", "command"), False),
        ("I would not change anything.", False),
        ("{broken}", False),
        (f"{_GOOD} or {_GOOD}", False),
    ],
)
def test_only_complete_settings_in_their_ranges_are_taken_from_the_advisor(
    answer: str, valid: bool
) -> None:
    assert (adaptive.proposal(answer) is not None) is valid


def test_the_advisor_reads_totals_and_the_ratio_is_paired_by_seed() -> None:
    rows = [
        {"policy": name, "scenario": "agents", "seed": seed, "waited_s": cost, "ooms": ooms}
        for seed in range(4)
        for name, cost, ooms in (("one", 50.0 + seed, 0.0), ("other", 100.0 + 2 * seed, 0.0))
    ]
    found = adaptive_report.compare(rows, "one", "other")
    assert found == pytest.approx({"ratio": 0.5, "low": 0.5, "high": 0.5})


def test_a_stand_in_is_stopped_and_loads_again_and_touches_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole way with the real daemon, sped up: short of memory, idle, stopped, wanted."""
    monkeypatch.setenv("BALLAST_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(standin, "SPEED", 450)
    monkeypatch.setattr(standin, "LOAD_S", 1.0)
    monkeypatch.setattr(standin, "CHUNK", 8 * GIB)
    settings = {"balanced_room_percent": 3.0, "balanced_pressure_s": 5.0, "cooldown_s": 30.0}
    monkeypatch.setattr(
        standin, "ARMS", {"tuned": settings, "guarded": {**settings, "protect_recent_s": 600.0}}
    )
    block: dict[str, object] = {
        "block": 1,
        "kind": "runaway",
        "arms": ["tuned", "guarded"],
        "room_pct": -8.0,
        "at_s": 1.0,
        "until_s": 17.0,
        "again_s": 18.0,
    }
    rows, _ = asyncio.run(standin.play([block]))
    assert [row["arm"] for row in rows["stops"]] == ["tuned"]
    asked = {str(row["arm"]): row for row in rows["requests"]}
    assert (asked["tuned"]["loaded"], asked["guarded"]["loaded"]) == (0, 1)
    assert [row["error"] for row in rows["requests"]] == ["", ""]
    states = {str(row["model"]) for row in rows["samples"] if row["arm"] == "tuned"}
    assert {"running", "gone"} <= states
    assert float(str(asked["tuned"]["waited_s"])) > float(str(asked["guarded"]["waited_s"]))


def test_the_other_program_never_takes_the_last_bytes_and_says_so_once() -> None:
    memory = standin.Memory()
    memory.loaded = True
    memory.hold(standin.CAPACITY)
    for _ in range(1000):
        memory.step()
    assert standin.KEEP <= memory.available < standin.KEEP + standin.CHUNK
    assert memory.short == 1
    memory.hold(0)
    memory.step()
    assert (memory.other, memory.short) == (0, 1)
