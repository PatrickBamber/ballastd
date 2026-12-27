"""``GET /fleet/suggestions``: what the user of several machines might do next.

It only reads. Every figure comes from an operation that a link carries anyway, and nothing is
started, stopped or moved. A machine of an older version lacks some of them: what is missing
is not known, and nothing is suggested from it.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel, Field, TypeAdapter

from ballastd.api.placement import Candidate, compare_target
from ballastd.api.schemas import ProfileView
from ballastd.link_store import digest
from ballastd.strict import Identifier

__all__ = ["register_fleet"]

_Request = Callable[[str, str, str, bytes], Awaitable[tuple[int, bytes]]]
_Profiles = TypeAdapter(tuple[ProfileView, ...])
_CACHE_S = 10.0
_DEADLINE_S = 5.0
_MOST = 8
_MOVES = 3
_SHORT = ("low", "over")

_REPAIR = {
    "not_running": "Start ballastd on {name}: something answers there, but ballastd does not.",
    "unreachable": "Check that {name} is on and on the same network or VPN, and that no firewall "
    "or access rule of the VPN blocks connections from here.",
    "one_way": "{name} asked this machine for something in the last minutes, but cannot be reached "
    "from here. Check its firewall and the access rules of the VPN.",
    "slow": "{name} does not answer in time. Check its connection.",
    "refused": "{name} no longer accepts this dashboard. Pair it again.",
    "changed": "Another ballastd answers for {name}. Pair again only if you know why.",
    "waiting": "Approve this dashboard on {name}.",
    "failed": "The link to {name} does not work. Pair it again.",
}


class _Pool(BaseModel):
    pool: str
    level: str = "unknown"
    domains: list[str] = Field(default_factory=list)


class _Workload(BaseModel):
    workload_id: Identifier
    spec_name: Identifier
    state: str = ""
    charges: dict[str, int] = Field(default_factory=dict)


class _Status(BaseModel):
    pools: list[_Pool] = Field(default_factory=list)
    workloads: list[_Workload] = Field(default_factory=list)


class _Reclaim(BaseModel):
    workload_id: Identifier
    frees: dict[str, int] = Field(default_factory=dict)


class _Advice(BaseModel):
    kind: str
    workload_id: Identifier | None = None
    spec_name: Identifier | None = None
    amount: int | None = Field(default=None, ge=0, alias="bytes")


class _Optimise(BaseModel):
    reclaim: list[_Reclaim] = Field(default_factory=list)
    advice: list[_Advice] = Field(default_factory=list)


@dataclass
class _Machine:
    member: dict[str, str]
    trouble: str | None = None
    status: _Status | None = None
    optimise: _Optimise | None = None

    @property
    def id(self) -> str:
        return self.member["id"]

    @property
    def name(self) -> str:
        return self.member["name"]

    @property
    def controlled(self) -> bool:
        return self.member["access"] == "control"

    @property
    def short(self) -> list[_Pool]:
        return [p for p in self.status.pools if p.level in _SHORT] if self.status else []


def _suggestion(
    priority: int,
    kind: str,
    machine: _Machine,
    reason: str,
    *,
    workload_id: str | None = None,
    spec_name: str | None = None,
    target: _Machine | None = None,
    amount: int | None = None,
    trouble: str | None = None,
) -> tuple[int, dict[str, Any]]:
    key = [kind, machine.id, workload_id, spec_name, target and target.id]
    return priority, {
        "id": digest(json.dumps(key).encode())[:16],
        "kind": kind,
        "environment": machine.id,
        "environment_name": machine.name,
        "workload_id": workload_id,
        "spec_name": spec_name,
        "target": target and target.id,
        "target_name": target and target.name,
        "bytes": amount,
        "reason": reason,
        "trouble": trouble,
    }


def _own(machine: _Machine) -> list[tuple[int, dict[str, Any]]]:
    """What one machine's own figures suggest."""
    found = []
    name = machine.name
    if machine.trouble:
        reason = _REPAIR[machine.trouble].format(name=name)
        found.append(_suggestion(1, "repair", machine, reason, trouble=machine.trouble))
    elif machine.member["direction"] == "out" and machine.member["offer"] != "pending":
        if machine.member["offer"] == "needs_update":
            reason = f"Update ballastd on {name} to 0.5.3 or later, so that it can see this one."
        else:
            reason = f"{name} cannot see this machine. Share back so that it can."
        found.append(_suggestion(6, "share_back", machine, reason))
    if machine.status is None or machine.optimise is None:
        return found
    specs = {w.workload_id: w.spec_name for w in machine.status.workloads}
    reclaim = machine.optimise.reclaim
    if reclaim and machine.controlled:
        one = reclaim[0].workload_id if len(reclaim) == 1 else None
        what = specs.get(one, one) if one else f"{len(reclaim)} idle workloads"
        found.append(
            _suggestion(
                2 if machine.short else 4,
                "free_idle",
                machine,
                f"Stopping {what} on {name} would free memory. Nothing uses it now.",
                workload_id=one,
                spec_name=specs.get(one) if one else None,
                amount=sum(sum(item.frees.values()) for item in reclaim),
            )
        )
    for advice in machine.optimise.advice:
        if advice.kind not in ("oversized", "undersized"):
            continue
        spec = advice.spec_name or specs.get(advice.workload_id or "")
        what = spec or advice.workload_id or "A workload"
        more = "less" if advice.kind == "oversized" else "more"
        found.append(
            _suggestion(
                5 if advice.kind == "oversized" else 3,
                "resize",
                machine,
                f"{what} on {name} uses {more} memory than its profile reserves.",
                workload_id=advice.workload_id,
                spec_name=spec,
                amount=advice.amount,
            )
        )
    return found


class _Fleet:
    def __init__(
        self,
        members: Callable[[], list[dict[str, str]]],
        request: _Request,
        known: Callable[[str], str | None],
    ) -> None:
        self.members = members
        self.request = request
        self.known = known
        """Why the last call to a machine failed. That waits longer than a suggestion does."""
        self.slots = asyncio.Semaphore(6)
        self.lock = asyncio.Lock()
        self.found: list[dict[str, Any]] = []
        self.until = 0.0

    async def suggestions(self) -> list[dict[str, Any]]:
        async with self.lock:
            if time.monotonic() >= self.until:
                self.found = await self._collect()
                self.until = time.monotonic() + _CACHE_S
            return self.found

    async def _collect(self) -> list[dict[str, Any]]:
        machines = await asyncio.gather(*(self._look(member) for member in self.members()))
        found = [item for machine in machines for item in _own(machine)]
        try:
            async with asyncio.timeout(2 * _DEADLINE_S):
                moves = await asyncio.gather(*(self._moves(m, machines) for m in machines))
        except TimeoutError:
            moves = []
        found += [item for group in moves for item in group]
        found.sort(key=lambda item: (item[0], item[1]["environment_name"]))
        return [item for _, item in found[:_MOST]]

    async def _ask(self, machine: str, method: str, path: str) -> tuple[int, bytes]:
        async with asyncio.timeout(_DEADLINE_S), self.slots:
            return await self.request(machine, method, path, b"")

    async def _look(self, member: dict[str, str]) -> _Machine:
        machine = _Machine(member)
        try:
            status, data = await self._ask(machine.id, "GET", "/status")
            if status != 200:
                machine.trouble = _trouble(data)
                return machine
            machine.status = _Status.model_validate_json(data)
            status, data = await self._ask(machine.id, "POST", "/optimise/plan")
            if status == 200:
                machine.optimise = _Optimise.model_validate_json(data)
        except TimeoutError:
            machine.trouble = None if machine.id == "local" else self.known(machine.id) or "slow"
        except (ValueError, OSError):
            pass
        return machine

    async def _moves(
        self, source: _Machine, machines: list[_Machine]
    ) -> list[tuple[int, dict[str, Any]]]:
        """Workloads of a machine that is short of memory, which fit elsewhere as it is."""
        short = source.short
        targets = [
            m
            for m in machines
            if m is not source
            and m.status is not None
            and m.controlled
            and m.member["preference"] != "manual"
        ]
        if not short or not targets or source.status is None:
            return []
        try:
            status, data = await self._ask(source.id, "GET", "/profiles")
            profiles = _Profiles.validate_json(data) if status == 200 else ()
        except (ValueError, OSError):
            return []
        declared = {p.name: p for p in profiles if p.placement_group is not None}
        domains = {domain for pool in short for domain in pool.domains}
        heavy = sorted(
            (
                (sum(v for k, v in w.charges.items() if k in domains), w)
                for w in source.status.workloads
                if w.state == "running" and w.spec_name in declared
            ),
            key=lambda item: -item[0],
        )
        found = []
        for amount, workload in [item for item in heavy if item[0] > 0][:_MOVES]:
            profile = declared[workload.spec_name]
            best = await self._best(profile, targets)
            if best is None:
                continue
            target = next(m for m in targets if m.id == best.environment)
            reason = (
                f"{source.name} is short of memory. {best.workload} fits on {target.name} "
                "without stopping anything there."
            )
            found.append(
                _suggestion(
                    0,
                    "move",
                    source,
                    reason,
                    workload_id=workload.workload_id,
                    spec_name=workload.spec_name,
                    target=target,
                    amount=amount,
                )
            )
        return found

    async def _best(self, profile: ProfileView, targets: list[_Machine]) -> Candidate | None:
        allowed = profile.placement_targets

        async def compare(machine: _Machine) -> list[Candidate]:
            fingerprint = machine.member.get("fingerprint", machine.id)
            if allowed is not None and fingerprint not in allowed:
                return []
            async with self.slots:
                found = await compare_target(self.request, machine.id, profile, original=False)
            return [c.preferred(machine.member["preference"]) for c in found if not c.victims]

        results = await asyncio.gather(*(compare(m) for m in targets))
        return min((c for group in results for c in group), key=Candidate.rank, default=None)


def _trouble(data: bytes) -> str | None:
    """Why a linked machine could not be asked, if that is what the answer says."""
    try:
        reason = json.loads(data)["error"]["details"][0]["reason"]
    except (ValueError, LookupError, TypeError, RecursionError):
        return None
    return reason if isinstance(reason, str) and reason in _REPAIR else None


def register_fleet(
    app: FastAPI,
    members: Callable[[], list[dict[str, str]]],
    request: _Request,
    read: Callable[[Request], Awaitable[None]],
    known: Callable[[str], str | None],
) -> None:
    fleet = _Fleet(members, request, known)

    @app.get("/fleet/suggestions", dependencies=[Depends(read)])
    async def suggestions() -> dict[str, list[dict[str, Any]]]:
        return {"suggestions": await fleet.suggestions()}
