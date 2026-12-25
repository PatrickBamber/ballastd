"""The shadow of Auto Optimise: decides like the real one, stops nothing, and counts mistakes."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from ballastd.autosettings import AutoSettings
from ballastd.shadow import Rule, Shadow, Sight
from tests.asgi import AsgiClient
from tests.test_dashboard_api import GIB, start, state
from tests.test_optimise import Server, ask, serve, servers, until_idle

__all__ = ["servers"]

_NS = 10**9
STEP_S = 5


def play(
    until_s: int,
    room_gib: Callable[[int], float | None],
    uses: dict[str, list[int]],
    settings: AutoSettings | None = None,
    gaps: Callable[[int], bool] = lambda _: False,
) -> Shadow:
    """Every workload has 20 GiB, starts in 60 s and is idle 900 s after its last use."""
    shadow = Shadow([Rule("a", settings or AutoSettings())], longest_gap_s=11)
    for now in range(10_000, 10_000 + until_s, STEP_S):
        if gaps(now - 10_000):
            continue
        sights = []
        for name, times in uses.items():
            last = max(t for t in times if t <= now - 10_000) + 10_000
            idle = now - last >= 900
            sights.append(Sight(name, name, last * _NS, idle, {"p": 20 * GIB}, 60.0))
        room = room_gib(now - 10_000)
        pools = {"p": (100 * GIB, None if room is None else round(room * GIB))}
        shadow.note(now * _NS, pools, sights, settled=True)
    return shadow


def test_it_stops_what_is_idle_after_the_memory_was_low_for_long_enough() -> None:
    shadow = play(1200, lambda t: 5 if t >= 1000 else 50, {"m": [0]})
    (stop,) = shadow.recent
    assert (stop.at_ns / _NS - 10_000, stop.low_s, stop.idle_s) == (1045, 45, 1045)
    assert "p had 5.0 GiB of room, below 10.0 GiB for 45 s; idle for 1045 s" in stop.reason
    assert shadow.arms[0].pending(11_200 * _NS) == 1


@pytest.mark.parametrize(
    ("again_s", "missed"),
    [(200, [1, 1, 1]), (800, [0, 1, 1]), (3000, [0, 0, 1]), (4000, [0, 0, 0])],
)
def test_a_stop_is_missed_if_its_workload_is_used_again_soon(
    again_s: int, missed: list[int]
) -> None:
    shadow = play(900 + 45 + again_s + 60, lambda _: 5, {"m": [0, 945 + again_s]})
    (arm,) = shadow.arms
    assert arm.stops == 1
    assert list(arm.missed.values()) == missed
    assert arm.waited_s == 60
    assert shadow.recent[0].needed_after_s == pytest.approx(again_s, abs=50)


def test_the_memory_of_what_it_stopped_counts_as_free_until_it_is_used_again() -> None:
    shadow = play(3000, lambda _: 5, {"m": [0], "n": [0]})
    assert shadow.arms[0].stops == 1
    both = play(3000, lambda _: -30, {"m": [0], "n": [0]})
    assert both.arms[0].stops == 2
    assert both.recent[0].at_ns - both.recent[1].at_ns >= 120 * _NS
    assert both.arms[0].without_room_s > 0
    assert both.idle_without_room_s > shadow.idle_without_room_s == 0


def test_what_was_used_lately_is_protected_for_as_long_as_set() -> None:
    late = play(3000, lambda _: 5, {"m": [0]}, AutoSettings(protect_recent_s=2000.0))
    assert late.recent[0].idle_s == 2000


@pytest.mark.parametrize("bad", ["missing", "unknown", "healthy"])
def test_a_break_starts_the_time_again(bad: str) -> None:
    def room(t: int) -> float | None:
        if 920 <= t < 940:
            return {"missing": 5, "unknown": None, "healthy": 50}[bad]
        return 5 if t >= 900 else 50

    shadow = play(1000, room, {"m": [0]}, gaps=lambda t: bad == "missing" and 920 <= t < 940)
    assert shadow.recent[0].at_ns == (10_000 + 985) * _NS


def test_a_new_instance_of_the_same_profile_says_that_it_was_needed() -> None:
    shadow = Shadow([Rule("a", AutoSettings())], longest_gap_s=11)
    pools: dict[str, tuple[int, int | None]] = {"p": (100 * GIB, 5 * GIB)}
    old = Sight("m-1", "m", 0, True, {"p": 20 * GIB}, 60.0)
    for now in range(1000, 1060, 5):
        shadow.note(now * _NS, pools, [old], settled=True)
    assert shadow.arms[0].stops == 1
    shadow.note(1060 * _NS, pools, [], settled=True)
    assert shadow.recent[0].needed_after_s is None
    new = Sight("m-2", "m", 1064 * _NS, False, {"p": 20 * GIB}, 60.0)
    shadow.note(1065 * _NS, pools, [new], settled=True)
    assert shadow.recent[0].needed_after_s == 20


def test_the_daemon_only_writes_down_what_it_would_stop(
    tmp_path: Path,
    servers: Callable[[], Server],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = servers()

    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("GET", "/optimise/shadow")).data["on"] is False
        wid, _ = await start(c, "one")
        await until_idle(c, wid)
        await c.request("POST", "/reservations", {"owner": "t", "bytes": 48 * GIB, "ttl_s": 60})
        runtime = c.app.state.runtime

        def never(*_: Any, **__: Any) -> None:
            raise AssertionError("the shadow stopped something")

        monkeypatch.setattr(runtime.orchestrator, "begin_reap", never)
        monkeypatch.setattr(AutoSettings, "pressure_s", lambda *_: 0.0)
        await ask(c, "settings", {"shadow": True, "balanced_room_percent": 50})
        runtime.optimiser.sample_pressure()
        found = (await c.request("GET", "/optimise/shadow")).data
        arms = {arm["name"]: arm["stops"] for arm in found["arms"]}
        assert arms["balanced"] == 1
        assert set(arms) == {"balanced", "aggressive", "careful", "default"}
        assert found["recent"][0]["workload_id"] == wid
        assert (await state(c))["workloads"][0]["state"] == "running"
        assert (await state(c))["auto_optimise"] == "off"
        assert "event=optimise.shadow arm=balanced" in caplog.text
        server.tokens += 5
        await runtime.optimiser.observe()
        runtime.optimiser.sample_pressure()
        found = (await c.request("GET", "/optimise/shadow")).data
        assert found["arms"][0]["missed_5_min"] == 1
        await ask(c, "settings", {"shadow": False})
        assert (await c.request("GET", "/optimise/shadow")).data["on"] is False

    with caplog.at_level("INFO", logger="ballastd.audit"):
        serve(tmp_path, scenario, {"one": server})
