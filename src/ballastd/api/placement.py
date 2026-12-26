"""Compare independent dry runs. A choice never acquires a lease here."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import FastAPI
from pydantic import TypeAdapter

from ballastd.api.queueview import queued_ahead
from ballastd.api.schemas import PlanRequest, PlanResponse, ProfileView, ReadyResponse
from ballastd.strict import Identifier, StrictModel
from ballastd.workload import TargetFingerprint

_Environment = Literal["local"] | TargetFingerprint
_Request = Callable[[str, str, str, bytes], Awaitable[tuple[int, bytes]]]
_Profiles = TypeAdapter(tuple[ProfileView, ...])
_DEADLINE_S = 5.0
_PREFERENCE = {"prefer": 0, "normal": 1, "less": 2, "manual": 3}


class PlacementRequest(StrictModel):
    environment: _Environment
    workload: Identifier


class Candidate(PlacementRequest):
    placement_group: Identifier | None
    reuse: bool
    reuse_id: Identifier | None = None
    limiting_pool: Identifier
    headroom_bytes: int
    victims: tuple[Identifier, ...] = ()
    dependants: tuple[Identifier, ...] = ()
    queued: int = 0
    """Requests that wait there and would go first, by the queue policy of that machine."""
    preference: str = "normal"
    """What the user of this dashboard says about the machine."""
    recommended: bool = True
    """``False`` for a machine that is for choosing by hand only."""

    def rank(self) -> tuple[bool, bool, int, int, int, int, str]:
        return (
            not self.recommended,
            not self.reuse,
            len(self.victims),
            self.queued,
            _PREFERENCE.get(self.preference, 1),
            -self.headroom_bytes,
            self.environment,
        )

    def preferred(self, preference: str) -> Candidate:
        update = {"preference": preference, "recommended": preference != "manual"}
        return self.model_copy(update=update)


class PlacementResponse(StrictModel):
    candidates: tuple[Candidate, ...] = ()


def _choices(
    environment: _Environment, profile: ProfileView, plan: PlanResponse
) -> list[Candidate]:
    if (
        plan.workload != profile.name
        or plan.placement_group != profile.placement_group
        or plan.observation_error is not None
        or plan.thrashing
        or not plan.pools
    ):
        return []
    options = []
    if plan.reusable is not None:
        options.append(
            Candidate(
                environment=environment,
                workload=profile.name,
                placement_group=profile.placement_group,
                reuse=True,
                reuse_id=plan.reusable.workload_id,
                limiting_pool=plan.reusable.limiting_pool,
                headroom_bytes=plan.reusable.headroom_bytes,
            )
        )
    if plan.feasible:
        remaining = []
        for pool in plan.pools:
            if not pool.satisfied or pool.projected_bytes is None:
                return options
            remaining.append((pool.projected_bytes - pool.required_bytes, pool.pool))
        headroom, limiting = min(remaining)
        options.append(
            Candidate(
                environment=environment,
                workload=profile.name,
                placement_group=profile.placement_group,
                reuse=False,
                limiting_pool=limiting,
                headroom_bytes=headroom,
                victims=plan.victims,
                dependants=plan.dependants,
            )
        )
    return options


async def _profiles(request: _Request, environment: str) -> tuple[ProfileView, ...]:
    status, data = await request(environment, "GET", "/profiles", b"")
    return _Profiles.validate_json(data) if status == 200 else ()


async def compare_target(
    request: _Request,
    environment: _Environment,
    source: ProfileView,
    *,
    original: bool,
) -> list[Candidate]:
    try:
        async with asyncio.timeout(_DEADLINE_S):
            profile = source
            if not original:
                matches = [
                    item
                    for item in await _profiles(request, environment)
                    if item.placement_group == source.placement_group
                ]
                if len(matches) != 1:
                    return []
                profile = matches[0]
            status, data = await request(environment, "GET", "/ready", b"")
            if status != 200 or not ReadyResponse.model_validate_json(data).ready:
                return []
            body = PlanRequest(workload=profile.name).model_dump_json().encode()
            status, data = await request(environment, "POST", "/plan", body)
            if status == 200:
                found = _choices(environment, profile, PlanResponse.model_validate_json(data))
                if all(choice.reuse for choice in found):
                    return found
                queued = await queued_ahead(request, environment, profile)
                return [c if c.reuse else c.model_copy(update={"queued": queued}) for c in found]
    except (ValueError, OSError):
        return []
    return []


def register_placement(
    app: FastAPI, environments: Callable[[], list[dict[str, str]]], request: _Request
) -> None:
    slots = asyncio.Semaphore(6)

    @app.post("/placement")
    async def placement(body: PlacementRequest) -> PlacementResponse:
        available = {
            item["id"]: item for item in environments() if item["access"] in ("control", "open")
        }
        if body.environment not in available:
            return PlacementResponse()
        try:
            async with asyncio.timeout(_DEADLINE_S), slots:
                profiles = await _profiles(request, body.environment)
        except (ValueError, OSError):
            return PlacementResponse()
        source = next((p for p in profiles if p.name == body.workload), None)
        if source is None:
            return PlacementResponse()

        async def compare(key: str, target: dict[str, str]) -> list[Candidate]:
            original = key == body.environment
            if not original:
                if source.placement_group is None:
                    return []
                allowed = source.placement_targets
                if allowed is not None and target.get("fingerprint", key) not in allowed:
                    return []
            async with slots:
                found = await compare_target(request, key, source, original=original)
            return [c.preferred(target.get("preference", "normal")) for c in found]

        results = await asyncio.gather(*(compare(k, v) for k, v in available.items()))
        ranked = sorted((c for group in results for c in group), key=Candidate.rank)
        return PlacementResponse(candidates=tuple(ranked))
