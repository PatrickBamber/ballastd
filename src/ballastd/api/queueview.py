"""The queues of several machines: ``GET /fleet/queue``, and how much is ahead of a new start.

Every daemon orders its own queue, whoever sent a request to it. Here the queues are only read
and put into one order, with the policy of this daemon and the same function. Nothing is started
or moved. The figures come from ``GET /status``, which a link carries anyway, and what another
machine sent is checked before anything is made of it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel, Field, StringConstraints

from ballastd.api.schemas import ProfileView, QueuedView
from ballastd.queuepolicy import (
    DEFAULT_POLICY,
    POLICIES,
    Rules,
    Share,
    Waiting,
    is_aged,
    ordered,
)
from ballastd.reservation import ReservationLabel
from ballastd.strict import Identifier, StrictModel

__all__ = ["FleetQueue", "queued_ahead", "register_fleet_queue"]

_Request = Callable[[str, str, str, bytes], Awaitable[tuple[int, bytes]]]
_DEADLINE_S = 5.0
_AHEAD_S = 2.0
_NEW = "~new"
"""Stands for the start that is only considered. No request has such an id."""

_Owner = Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,512}$")]
_Bytes = Annotated[int, Field(ge=0, le=2**80)]
_Seconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class _Pool(BaseModel):
    pool: Identifier
    domains: tuple[str, ...] = ()


class _Queued(BaseModel):
    id: Identifier
    kind: Literal["workload", "reservation"]
    stage: Literal["room", "start"]
    name: ReservationLabel | None = None
    owner: _Owner
    pools: tuple[Identifier, ...]
    bytes: _Bytes
    priority: Annotated[int, Field(ge=-1000, le=1000)] = 0
    estimate_s: _Seconds | None = None
    waited_s: _Seconds
    gives_up_in_s: _Seconds | None = None
    is_turn: bool = False


class _Share(BaseModel):
    owner: _Owner
    held_bytes: _Bytes
    served_ago_s: _Seconds | None = None


class _Queue(BaseModel):
    policy: str = DEFAULT_POLICY
    ageing_s: _Seconds = 0.0
    backfill: bool = False
    waiting: tuple[_Queued, ...] = ()
    shares: tuple[_Share, ...] = ()


class _Workload(BaseModel):
    owner: _Owner
    charges: dict[str, _Bytes] = Field(default_factory=dict)
    lease_id: Identifier | None = None


class _Identity(BaseModel):
    thread_id: _Owner | None = None


class _Reservation(BaseModel):
    owner: _Owner
    bytes: _Bytes
    identity: _Identity | None = None


class _Status(BaseModel):
    """What this needs of a status, also of one from an older or a newer version."""

    pools: tuple[_Pool, ...] = ()
    queue: _Queue = Field(default_factory=_Queue)
    workloads: tuple[_Workload, ...] = ()
    reservations: tuple[_Reservation, ...] = ()

    def shares(self) -> tuple[_Share, ...]:
        """What each owner holds there. Only a daemon under ``fair_share`` works it out itself;
        of any other it follows from what its status lists."""
        if self.queue.shares:
            return self.queue.shares
        leased = [(w.owner, sum(w.charges.values())) for w in self.workloads if w.lease_id]
        reserved = [
            ((r.identity and r.identity.thread_id) or r.owner, r.bytes) for r in self.reservations
        ]
        return tuple(_Share(owner=owner, held_bytes=held) for owner, held in leased + reserved)


class FleetQueued(QueuedView):
    environment: str
    environment_name: str


class FleetQueue(StrictModel):
    """Everything that waits on this and the linked machines, by the policy of this one."""

    policy: str
    ageing_s: float
    backfill: bool
    waiting: tuple[FleetQueued, ...] = ()
    """The next one first. ``is_turn`` is what its own machine says."""
    unknown: tuple[str, ...] = ()
    """Names of machines whose queue could not be read."""


def _rules(queue: _Queue) -> Rules:
    return Rules(queue.policy, queue.ageing_s, queue.backfill)


def _shares(machines: list[_Status]) -> dict[str, Share]:
    """What each owner has on all machines together."""
    found: dict[str, Share] = {}
    for share in (share for machine in machines for share in machine.shares()):
        known = found.get(share.owner, Share())
        times = [t for t in (known.served_ago_s, share.served_ago_s) if t is not None]
        found[share.owner] = Share(known.held + share.held_bytes, min(times, default=None))
    return found


def _item(each: _Queued, prefix: str = "") -> Waiting:
    return Waiting(
        id=prefix + each.id,
        owner=each.owner,
        waited_s=each.waited_s,
        amount=each.bytes,
        priority=each.priority,
        estimate_s=each.estimate_s,
        gives_up_in_s=each.gives_up_in_s,
        resources=frozenset(each.pools),
    )


def merged(machines: list[tuple[str, str, _Status | None]]) -> FleetQueue:
    """The queues of ``(id, name, status)``, this machine first."""
    known = [(key, name, found) for key, name, found in machines if found is not None]
    own = known[0][2].queue if known and known[0][0] == machines[0][0] else _Queue()
    rules = _rules(own)
    views: dict[str, FleetQueued] = {}
    items: list[Waiting] = []
    for key, name, status in known:
        for each in status.queue.waiting:
            item = _item(each, f"{key}/")
            items.append(item)
            views[item.id] = FleetQueued(
                **each.model_dump(), environment=key, environment_name=name
            )
    order = ordered(items, rules, _shares([status for _, _, status in known]))
    return FleetQueue(
        policy=rules.policy,
        ageing_s=rules.ageing_s,
        backfill=rules.backfill,
        waiting=tuple(views[item.id] for item in order),
        unknown=tuple(name for _, name, found in machines if found is None),
    )


def _passed(each: _Queued, item: Waiting, rules: Rules) -> bool:
    """With backfill, whoever has its turn and still waits does not fit, so others pass it."""
    return rules.backfill and each.is_turn and not is_aged(item, rules)


def ahead_of(status: _Status, profile: ProfileView) -> int:
    """How many requests on a machine a new start of ``profile`` would have to wait for."""
    rules = _rules(status.queue)
    if not POLICIES[rules.policy].holds_back:
        return 0
    pools = frozenset(
        p.pool for p in status.pools if not profile.charges.keys().isdisjoint(p.domains)
    )
    new = Waiting(
        id=_NEW,
        owner="",
        waited_s=0.0,
        amount=sum(profile.charges.values()),
        priority=profile.priority,
        resources=pools,
    )
    room = [
        item
        for each in status.queue.waiting
        if each.stage == "room" and not _passed(each, item := _item(each), rules)
    ]
    order = ordered([*room, new], rules, _shares([status]))
    return sum(not item.resources.isdisjoint(pools) for item in order[: order.index(new)])


async def queued_ahead(request: _Request, environment: str, profile: ProfileView) -> int:
    """The same for a machine that is asked now. One that does not tell has nobody waiting, as
    far as anybody knows; its own daemon still decides."""
    try:
        async with asyncio.timeout(_AHEAD_S):
            code, data = await request(environment, "GET", "/status", b"")
        return ahead_of(_Status.model_validate_json(data), profile) if code == 200 else 0
    except (ValueError, OSError):
        return 0


def register_fleet_queue(
    app: FastAPI,
    members: Callable[[], list[dict[str, str]]],
    request: _Request,
    read: Callable[[Request], Awaitable[None]],
) -> None:
    slots = asyncio.Semaphore(6)

    async def look(member: dict[str, str]) -> tuple[str, str, _Status | None]:
        found = None
        try:
            async with asyncio.timeout(_DEADLINE_S), slots:
                code, data = await request(member["id"], "GET", "/status", b"")
            if code == 200:
                found = _Status.model_validate_json(data)
                _rules(found.queue)
        except (ValueError, OSError):
            found = None
        return member["id"], member["name"], found

    @app.get("/fleet/queue", dependencies=[Depends(read)])
    async def fleet_queue() -> FleetQueue:
        return merged(list(await asyncio.gather(*(look(member) for member in members()))))
