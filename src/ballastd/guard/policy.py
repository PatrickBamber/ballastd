"""What to do about the trees, given the level of pressure. Pure.

:func:`decide` says what should happen now; :func:`apply` records that it did. Pausing and
lowering are separate facts of a tree, so that one that was lowered, paused and resumed is
still restored in the end.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from ballastd.guard.model import Decision, DecisionKind, Effect, Level, Relief, Tree
from ballastd.guard.model import ProcessKey as Key
from ballastd.guard.pressure import PressureState
from ballastd.guard.settings import GuardSettings

__all__ = ["Held", "History", "apply", "ceiling", "decide", "forget", "relief"]

_NS: Final = 1_000_000_000


@dataclass(frozen=True, slots=True)
class Held:
    """What is done to one tree."""

    lowered_at_ns: int | None = None
    paused_at_ns: int | None = None

    @property
    def paused(self) -> bool:
        return self.paused_at_ns is not None

    @property
    def lowered(self) -> bool:
        return self.lowered_at_ns is not None


@dataclass(frozen=True, slots=True)
class History:
    held: Mapping[Key, Held] = field(default_factory=dict)
    rested: frozenset[Key] = frozenset()
    """Trees that had their longest pause in this round: the others are paused first."""
    stopped: frozenset[Key] = frozenset()
    """Trees that were asked to end."""
    last_action_ns: int | None = None
    """When a tree was last paused, resumed or stopped."""


def ceiling(tree: Tree, settings: GuardSettings) -> Effect:
    """The most that may ever be done to this tree."""
    if tree.protected is not None:
        return Effect.OBSERVE
    if tree.guarded:
        return settings.guarded_action
    return settings.unmanaged_action if tree.kind in settings.act_on else Effect.OBSERVE


def relief(state: PressureState, settings: GuardSettings, now_ns: int) -> Relief | None:
    """What is asked of declared workloads."""
    if (
        not settings.enabled
        or not state.known
        or state.level is not Level.CRITICAL
        or state.better_since_ns is not None
        or settings.declared_action == "observe"
    ):
        return None
    lasted = now_ns - state.since_ns
    return "idle" if lasted >= settings.action_gap_s * _NS else None


def decide(
    state: PressureState,
    trees: Sequence[Tree],
    history: History,
    settings: GuardSettings,
    now_ns: int,
    *,
    can_pause: bool = True,
) -> tuple[Decision, ...]:
    """What to do now: any number of lowers, restores and forced resumes, and one tree at
    most to pause, resume in turn or stop, ``action_gap_s`` after the last such step."""
    if not settings.enabled or not state.known:
        why = "the guard is off" if not settings.enabled else "the pressure is not known"
        return tuple(_release(history, why))
    found, gone = _withdrawn(trees, history, settings, now_ns)
    paused = {root: held for root, held in history.held.items() if held.paused and root not in gone}
    gap = history.last_action_ns is None or (
        now_ns - history.last_action_ns >= settings.action_gap_s * _NS
    )
    calm = state.level is Level.NORMAL
    if not calm:
        found.extend(_lowers(state, trees, history, settings))
    running, rescue = _running(trees, history, paused, settings)
    if rescue is not None:
        found.append(Decision(DecisionKind.RESUME, rescue, "one tree always keeps running"))
    elif calm:
        if not gone:
            found.extend(_calm(history, paused, gap, found))
    elif state.better_since_ns is None and gap and not gone:
        stop = _stop(state, trees, history, settings, now_ns)
        if stop is not None:
            found.append(stop)
        elif can_pause:
            found.extend(_pause(state, running, history))
    return tuple(found)


def _release(history: History, why: str) -> Iterator[Decision]:
    for root, held in history.held.items():
        if held.paused:
            yield Decision(DecisionKind.RESUME, root, why)
        if held.lowered:
            yield Decision(DecisionKind.RESTORE, root, why)


def _withdrawn(
    trees: Sequence[Tree], history: History, settings: GuardSettings, now_ns: int
) -> tuple[list[Decision], set[Key]]:
    """What has to be undone whatever the level is, and the trees whose pause ends."""
    by_root = {tree.root: tree for tree in trees}
    found: list[Decision] = []
    gone: set[Key] = set()
    for root, held in history.held.items():
        tree = by_root.get(root)
        limit = Effect.OBSERVE if tree is None else ceiling(tree, settings)
        why = None
        if held.paused_at_ns is not None:
            if not limit.allows(Effect.PAUSE):
                why = "it may no longer be paused"
            elif now_ns - held.paused_at_ns >= settings.max_pause_s * _NS:
                why = "it was paused for as long as is allowed"
        if why is not None:
            found.append(Decision(DecisionKind.RESUME, root, why))
            gone.add(root)
        if held.lowered and not limit.allows(Effect.DEPRIORITISE):
            found.append(Decision(DecisionKind.RESTORE, root, "it may no longer be lowered"))
    return found, gone


def _longest(paused: Mapping[Key, Held], among: Iterable[Key]) -> Key:
    return min(among, key=lambda each: (paused[each].paused_at_ns or 0, each))


def _calm(
    history: History, paused: Mapping[Key, Held], gap: bool, found: Sequence[Decision]
) -> Iterator[Decision]:
    why = "the pressure is over"
    if paused:
        if gap:
            yield Decision(DecisionKind.RESUME, _longest(paused, paused), why)
        return
    restored = {each.root for each in found}
    for root, held in history.held.items():
        if held.lowered and root not in restored:
            yield Decision(DecisionKind.RESTORE, root, why)


def _eligible(trees: Sequence[Tree], history: History, settings: GuardSettings) -> list[Tree]:
    return [
        tree
        for tree in trees
        if ceiling(tree, settings) is not Effect.OBSERVE
        and (tree.memory >= settings.min_tree_bytes or tree.root in history.held)
    ]


def _lowers(
    state: PressureState, trees: Sequence[Tree], history: History, settings: GuardSettings
) -> Iterator[Decision]:
    why = f"memory pressure is {state.level.name.lower()}"
    for tree in _eligible(trees, history, settings):
        held = history.held.get(tree.root)
        if held is None or not held.lowered:
            yield Decision(DecisionKind.DEPRIORITISE, tree.root, why)


def _running(
    trees: Sequence[Tree],
    history: History,
    paused: Mapping[Key, Held],
    settings: GuardSettings,
) -> tuple[list[Tree], Key | None]:
    """The trees that could be paused and run, and the one to resume if none does.

    ``paused`` is without those whose pause ends now; they run, whatever their rows say."""
    pausable = [
        tree
        for tree in _eligible(trees, history, settings)
        if ceiling(tree, settings).allows(Effect.PAUSE) and tree.root not in history.stopped
    ]
    ours = {root for root, held in history.held.items() if held.paused}
    running = [
        tree
        for tree in pausable
        if tree.root not in paused and (tree.root in ours or not _suspended(tree))
    ]
    waiting = [tree.root for tree in pausable if tree.root in paused]
    return running, _longest(paused, waiting) if waiting and not running else None


def _stop(
    state: PressureState,
    trees: Sequence[Tree],
    history: History,
    settings: GuardSettings,
    now_ns: int,
) -> Decision | None:
    if state.level is not Level.CRITICAL or now_ns - state.since_ns < settings.stop_after_s * _NS:
        return None
    stoppable = [
        tree
        for tree in _eligible(trees, history, settings)
        if ceiling(tree, settings).allows(Effect.STOP) and tree.root not in history.stopped
    ]
    if not stoppable:
        return None
    latest = max(stoppable, key=_started)
    return Decision(DecisionKind.STOP, latest.root, "memory pressure stayed critical")


def _pause(state: PressureState, running: list[Tree], history: History) -> Iterator[Decision]:
    """The most recently started one, never the only one that runs."""
    choices = [tree for tree in running if tree.root not in history.rested] or running
    if len(running) >= 2:
        why = f"memory pressure is {state.level.name.lower()}"
        yield Decision(DecisionKind.PAUSE, max(choices, key=_started).root, why)


def _started(tree: Tree) -> tuple[int, int]:
    return tree.root.started, tree.root.pid


def _suspended(tree: Tree) -> bool:
    """Someone else has it suspended."""
    return all(row.paused for row in tree.members)


def apply(
    history: History,
    decision: Decision,
    now_ns: int,
    *,
    done: bool = True,
    forced: bool = False,
) -> History:
    """The history after a decision was carried out. ``done`` is False if nothing changed.

    ``forced`` tells that a pause ended because it reached its longest time. Such a tree is
    paused again only after the others; if it has to be, a new round begins."""
    root = decision.root
    held = dict(history.held)
    after = held.get(root, Held())
    if done:
        after = _changed(after, decision.kind, now_ns)
    rested, stopped, last = history.rested, history.stopped, history.last_action_ns
    if decision.kind in (DecisionKind.PAUSE, DecisionKind.RESUME, DecisionKind.STOP):
        last = now_ns
    if decision.kind is DecisionKind.PAUSE and done and root in rested:
        rested = frozenset()
    if decision.kind is DecisionKind.RESUME and done and forced:
        rested = rested | {root}
    if decision.kind is DecisionKind.STOP:
        stopped = stopped | {root}
        after = replace(after, paused_at_ns=None)
    if after.paused or after.lowered:
        held[root] = after
    else:
        held.pop(root, None)
    return History(held, rested, stopped, last)


def _changed(held: Held, kind: DecisionKind, now_ns: int) -> Held:
    match kind:
        case DecisionKind.DEPRIORITISE:
            return replace(held, lowered_at_ns=now_ns)
        case DecisionKind.RESTORE:
            return replace(held, lowered_at_ns=None)
        case DecisionKind.PAUSE:
            return replace(held, paused_at_ns=now_ns)
        case DecisionKind.RESUME:
            return replace(held, paused_at_ns=None)
    return held


def forget(history: History, alive: Iterable[Key]) -> History:
    """Without the trees that have ended."""
    kept = set(alive)
    return History(
        {root: held for root, held in history.held.items() if root in kept},
        history.rested & kept,
        history.stopped & kept,
        history.last_action_ns,
    )
