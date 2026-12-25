"""The shadow of Auto Optimise: what it would have stopped, and whether that was wrong. Pure.

It gets the same figures as the real one and has no way to stop anything. Each arm is one set of
settings; all see the same samples. What an arm would have stopped counts as gone, and its memory
as free, until it is used again: the time until then says whether the stop was wrong, and the
usual time of its start is what somebody would have waited.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from ballastd.autosettings import ActiveMode, AutoSettings

__all__ = ["CAREFUL", "WINDOWS_S", "Rule", "Shadow", "ShadowArm", "ShadowStop", "Sight"]

_NS: Final = 1_000_000_000
WINDOWS_S: Final = (300, 900, 3600)
"""A stop is counted as missed if its workload is used again within 5, 15 and 60 minutes."""
STOPS_KEPT: Final = 50
CAREFUL: Final = AutoSettings(balanced_room_percent=3.0, balanced_pressure_s=15.0, cooldown_s=30.0)
"""Compared with what is set: act late, but then soon."""


@dataclass(frozen=True, slots=True)
class Rule:
    """One arm: when it would act."""

    name: str
    settings: AutoSettings
    mode: ActiveMode = "balanced"


@dataclass(frozen=True, slots=True)
class Sight:
    """What is known of one running workload at one sample."""

    workload_id: str
    spec_name: str
    last_used_ns: int | None
    """``None`` if its use is not known."""
    reclaimable: bool
    """Proven idle, not pinned and not used several times lately."""
    frees: Mapping[str, int]
    """Bytes per pool that stopping it gives back."""
    start_s: float | None = None
    """How long it takes to start again, as far as known. A workload that only starts now is in
    the list too, not reclaimable: that it starts says that somebody needs it."""


@dataclass(slots=True)
class ShadowStop:
    """A stop, with the figures it was, or would have been, decided on."""

    arm: str
    at_ns: int
    pool: str
    workload_id: str
    spec_name: str
    room_bytes: int
    wanted_bytes: int
    frees_bytes: int
    low_s: float
    idle_s: float
    start_s: float | None
    needed_after_s: float | None = None
    beside: frozenset[str] = frozenset()
    """What else ran then: another instance that was there already does not say it is needed."""

    @property
    def reason(self) -> str:
        room, wanted = self.room_bytes / 2**30, self.wanted_bytes / 2**30
        return (
            f"{self.pool} had {room:.1f} GiB of room, below {wanted:.1f} GiB for "
            f"{self.low_s:.0f} s; idle for {self.idle_s:.0f} s"
        )

    def missed(self, window_s: float) -> bool:
        return self.needed_after_s is not None and self.needed_after_s <= window_s


@dataclass(slots=True)
class ShadowArm:
    rule: Rule
    stops: int = 0
    missed: dict[int, int] = field(default_factory=lambda: dict.fromkeys(WINDOWS_S, 0))
    waited_s: float = 0.0
    """For what was stopped and then used again, as far as the time of its start is known."""
    without_room_s: float = 0.0
    """Time in which a pool had no room for new work, with what this arm would have freed."""
    _low: dict[str, int] = field(default_factory=dict)
    _gone: dict[str, ShadowStop] = field(default_factory=dict)
    _present: set[str] = field(default_factory=set)
    _quiet_until_ns: int = 0
    _loading_until_ns: int = 0

    def took(self, stop: ShadowStop) -> None:
        """From now on, look whether that workload is needed again."""
        self._gone[stop.workload_id] = stop
        self.stops += 1

    @property
    def waiting(self) -> bool:
        """Whether there is a stop to look after."""
        return bool(self._gone)

    def pending(self, now_ns: int) -> int:
        """Stops of the last hour whose workload was not used since: not judged yet."""
        longest = WINDOWS_S[-1] * _NS
        return sum(now_ns - stop.at_ns < longest for stop in self._gone.values())

    def look(self, now_ns: int, sights: Sequence[Sight]) -> None:
        """Did somebody need what is gone? A new instance of the same profile says so, too."""
        self._present = {each.workload_id for each in sights}
        for wid, stop in list(self._gone.items()):
            used = [
                now_ns if each.workload_id != wid else each.last_used_ns
                for each in sights
                if each.workload_id == wid
                or (
                    wid not in self._present
                    and each.spec_name == stop.spec_name
                    and each.workload_id not in stop.beside
                )
            ]
            latest = max((at for at in used if at is not None), default=0)
            if latest <= stop.at_ns:
                continue
            del self._gone[wid]
            stop.needed_after_s = (latest - stop.at_ns) / _NS
            self.waited_s += stop.start_s or 0.0
            for window in WINDOWS_S:
                self.missed[window] += stop.missed(window)
            self._loading_until_ns = max(
                self._loading_until_ns, now_ns + round((stop.start_s or 0.0) * _NS)
            )

    def room(self, pool: str, room: int, sights: Sequence[Sight]) -> int:
        """With the memory of what this arm would have stopped."""
        return room + sum(s.frees.get(pool, 0) for s in sights if s.workload_id in self._gone)

    def decide(
        self,
        now_ns: int,
        pools: Mapping[str, tuple[int, int | None]],
        sights: Sequence[Sight],
        *,
        settled: bool,
    ) -> list[ShadowStop]:
        """The same steps as ``Optimiser.sample_pressure`` and ``automatic``."""
        settings, mode = self.rule.settings, self.rule.mode
        low = {
            pool: settings.room(mode, capacity)
            for pool, (capacity, room) in pools.items()
            if settled
            and now_ns >= self._loading_until_ns
            and room is not None
            and self.room(pool, room, sights) < settings.room(mode, capacity)
        }
        self._low = {pool: self._low.get(pool, now_ns) for pool in low}
        if now_ns < self._quiet_until_ns:
            return []
        for pool, since in sorted(self._low.items()):
            if now_ns - since < settings.pressure_s(mode) * _NS:
                continue
            done: list[ShadowStop] = []
            while len(done) < settings.stops_per_pass:
                room = self.room(pool, pools[pool][1] or 0, sights)
                chosen = self._best(pool, low[pool] - room, sights, now_ns)
                if chosen is None:
                    break
                stop = ShadowStop(
                    arm=self.rule.name,
                    at_ns=now_ns,
                    pool=pool,
                    workload_id=chosen.workload_id,
                    spec_name=chosen.spec_name,
                    room_bytes=room,
                    wanted_bytes=low[pool],
                    frees_bytes=chosen.frees[pool],
                    low_s=(now_ns - since) / _NS,
                    idle_s=(now_ns - (chosen.last_used_ns or 0)) / _NS,
                    start_s=chosen.start_s,
                    beside=frozenset(self._present),
                )
                self.took(stop)
                done.append(stop)
            if done:
                self._low = {}
                self._quiet_until_ns = now_ns + round(settings.cooldown_s * _NS)
                return done
        return []

    def _best(self, pool: str, gap: int, sights: Sequence[Sight], now_ns: int) -> Sight | None:
        if gap <= 0:
            return None
        spared = round(self.rule.settings.protect_recent_s * _NS)

        def rank(each: Sight) -> tuple[bool, int, int]:
            gain = each.frees[pool]
            return gain < gap, abs(gain - gap), each.last_used_ns or 0

        return min(
            (
                each
                for each in sights
                if each.reclaimable
                and each.workload_id not in self._gone
                and each.frees.get(pool, 0)
                and each.last_used_ns is not None
                and now_ns - each.last_used_ns >= spared
            ),
            key=rank,
            default=None,
        )

    def broke(self) -> None:
        """Samples are missing: the memory has to be low for the whole time again."""
        self._low = {}


class Shadow:
    """All arms on the same samples. A change of the rules starts it again."""

    def __init__(self, rules: Sequence[Rule], *, longest_gap_s: float) -> None:
        self.arms = tuple(ShadowArm(rule) for rule in rules)
        self.recent: deque[ShadowStop] = deque(maxlen=STOPS_KEPT)
        self.watched_s = 0.0
        self.idle_without_room_s = 0.0
        """Time without room for new work if nothing is ever stopped."""
        self._gap_ns = round(longest_gap_s * _NS)
        self._last_ns: int | None = None

    def broke(self) -> None:
        """A sample failed: nothing is known of the time around it."""
        self._last_ns = None
        for arm in self.arms:
            arm.broke()

    def note(
        self,
        now_ns: int,
        pools: Mapping[str, tuple[int, int | None]],
        sights: Sequence[Sight],
        *,
        settled: bool,
    ) -> list[ShadowStop]:
        """One sample: capacity and room of each pool. Returns the stops it would lead to."""
        passed = 0 if self._last_ns is None else now_ns - self._last_ns
        self._last_ns = now_ns
        whole = 0 <= passed <= self._gap_ns
        if whole:
            self.watched_s += passed / _NS
            self.idle_without_room_s += passed / _NS * _full(pools, {})
        found: list[ShadowStop] = []
        for arm in self.arms:
            if not whole:
                arm.broke()
            arm.look(now_ns, sights)
            if whole:
                rooms = {
                    pool: arm.room(pool, room, sights)
                    for pool, (_, room) in pools.items()
                    if room is not None
                }
                arm.without_room_s += passed / _NS * _full(pools, rooms)
            found += arm.decide(now_ns, pools, sights, settled=settled)
        self.recent.extendleft(found)
        return found


def _full(pools: Mapping[str, tuple[int, int | None]], rooms: Mapping[str, int]) -> bool:
    return any(room is not None and rooms.get(pool, room) <= 0 for pool, (_, room) in pools.items())
