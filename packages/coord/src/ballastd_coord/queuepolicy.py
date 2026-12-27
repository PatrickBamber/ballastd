"""In which order waiting work gets its turn. Pure, and the same file in ballastd and bcoord.

A policy is one row of :data:`POLICIES`: a name, what to say about it, and a function that
gives every waiting item a sort key. Settings, the command line and the MCP tools take their
choices from that table, so a new policy needs nothing but a row.

Times are ages in seconds, never instants, because the clocks of two machines differ. Every order
is total: whoever waited longer goes first among equals, then the smaller id. So the same items
give the same order everywhere, whatever order they came in.

The order only says who is asked first. It frees nothing and stops nothing: whether an item fits,
and what may be evicted for it, is decided elsewhere.

``packages/coord/src/ballastd_coord/queuepolicy.py`` is a copy of this file, since neither
package imports the other. ``tests/test_queuepolicy.py`` fails if they differ.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Final

__all__ = [
    "DEFAULT_POLICY",
    "POLICIES",
    "Policy",
    "Rules",
    "Share",
    "Waiting",
    "cleared",
    "is_aged",
    "ordered",
]

Key = tuple[float, ...]


@dataclass(frozen=True, slots=True)
class Waiting:
    """One item in the queue, as far as an order needs to know it."""

    id: str
    owner: str
    """Whose share of the machine it uses."""
    waited_s: float
    amount: int = 0
    """Bytes that it asks for."""
    priority: int = 0
    """A higher one goes first. It has no say in what may be evicted."""
    estimate_s: float | None = None
    """How long it will take, as its caller says."""
    gives_up_in_s: float | None = None
    """When it stops waiting. ``None``: it did not say."""
    resources: frozenset[str] = frozenset()
    """What it needs, such as a memory pool. Items that share nothing never wait for each other."""


@dataclass(frozen=True, slots=True)
class Share:
    """What an owner has had already."""

    held: int = 0
    """Bytes that its running work holds."""
    served_ago_s: float | None = None
    """Since something of it last got its turn. ``None``: not that anybody knows."""


@dataclass(frozen=True, slots=True)
class Rules:
    """The settings of a queue."""

    policy: str = "first_fit"
    ageing_s: float = 0.0
    """After this long an item goes ahead of all that waited less. 0: never."""
    backfill: bool = False
    """Whether an item that fits may pass one that is ahead of it and does not fit."""

    def __post_init__(self) -> None:
        if self.policy not in POLICIES:
            raise ValueError(f"no queue policy is named {self.policy!r}")
        if not (math.isfinite(self.ageing_s) and self.ageing_s >= 0):
            raise ValueError("ageing_s must be zero or more")


Shares = Mapping[str, Share]
KeyFunction = Callable[[Collection[Waiting], Shares], Mapping[str, Key]]


@dataclass(frozen=True, slots=True)
class Policy:
    """One way to order a queue."""

    name: str
    summary: str
    keys: KeyFunction = field(repr=False)
    """A sort key for each id; the smallest goes first. Equal keys are ordered by arrival."""
    holds_back: bool = True
    """``False``: the order is only shown, and whoever fits first goes first."""
    uses_shares: bool = False


def _by_arrival(items: Collection[Waiting], _: Shares) -> dict[str, Key]:
    return {item.id: () for item in items}


def _by_priority(items: Collection[Waiting], _: Shares) -> dict[str, Key]:
    return {item.id: (-item.priority,) for item in items}


def _by_estimate(items: Collection[Waiting], _: Shares) -> dict[str, Key]:
    return {i.id: (math.inf if i.estimate_s is None else i.estimate_s,) for i in items}


def _by_deadline(items: Collection[Waiting], _: Shares) -> dict[str, Key]:
    return {i.id: (math.inf if i.gives_up_in_s is None else i.gives_up_in_s,) for i in items}


def _by_share(items: Collection[Waiting], shares: Shares) -> dict[str, Key]:
    """The least that an owner holds, counting its own items ahead of this one. Between owners
    that hold the same, whoever was served longest ago."""
    taken: dict[str, int] = {}
    keys: dict[str, Key] = {}
    for item in sorted(items, key=_arrival):
        share = shares.get(item.owner, Share())
        ahead = taken.get(item.owner, 0)
        ago = math.inf if share.served_ago_s is None else share.served_ago_s
        keys[item.id] = (share.held + ahead, 0.0 if ahead else -ago)
        taken[item.owner] = ahead + max(1, item.amount)
    return keys


DEFAULT_POLICY: Final = "first_fit"
POLICIES: Final[Mapping[str, Policy]] = {
    each.name: each
    for each in (
        Policy(
            DEFAULT_POLICY,
            "no order: whoever fits first goes first",
            _by_arrival,
            holds_back=False,
        ),
        Policy("fifo", "whoever waits longest goes first", _by_arrival),
        Policy("priority", "the highest priority goes first", _by_priority),
        Policy("shortest", "the shortest estimated time goes first", _by_estimate),
        Policy(
            "fair_share", "the owner that holds the least goes first", _by_share, uses_shares=True
        ),
        Policy("deadline", "whoever gives up soonest goes first", _by_deadline),
    )
}


def _arrival(item: Waiting) -> tuple[float, str]:
    return (-item.waited_s, item.id)


def is_aged(item: Waiting, rules: Rules) -> bool:
    return rules.ageing_s > 0 and item.waited_s >= rules.ageing_s


def ordered(
    items: Collection[Waiting], rules: Rules, shares: Shares | None = None
) -> tuple[Waiting, ...]:
    """All items, the next one first. Aged ones are ahead of the others, by arrival."""
    keys = POLICIES[rules.policy].keys(items, shares or {})

    def key(item: Waiting) -> tuple[bool, Key, tuple[float, str]]:
        aged = is_aged(item, rules)
        return (not aged, () if aged else keys[item.id], _arrival(item))

    return tuple(sorted(items, key=key))


def cleared(
    order: Collection[Waiting], rules: Rules, fits: Callable[[Waiting], bool]
) -> frozenset[str]:
    """The ids whose turn it is, of items in the order of :func:`ordered`.

    An item waits for every one ahead of it that needs one of the same resources. With
    ``backfill`` it passes those that do not fit now, but never one that has aged: small work
    could otherwise hold it back for ever.
    """
    if not POLICIES[rules.policy].holds_back:
        return frozenset(item.id for item in order)
    taken: set[str] = set()
    found = set()
    for item in order:
        if taken.isdisjoint(item.resources):
            found.add(item.id)
        if not rules.backfill or is_aged(item, rules) or fits(item):
            taken |= item.resources
    return frozenset(found)
