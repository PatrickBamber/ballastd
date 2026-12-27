"""``GET /fleet/suggestions``: what follows from the figures of several machines only."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request

from ballastd.api import fleet
from ballastd.api.auth import AuthConfig
from tests.asgi import AsgiClient, running
from tests.test_api import GIB, READ
from tests.test_machines_api import address, app, machines

_SHORT, _ROOMY, _OLD, _GONE = "a" * 64, "b" * 64, "c" * 64, "d" * 64


def member(key: str, name: str, **more: str) -> dict[str, str]:
    found = {
        "id": key,
        "name": name,
        "access": "control",
        "direction": "both",
        "preference": "normal",
        "offer": "done",
    }
    return {**found, **more}


def profile(name: str, group: str | None) -> dict[str, Any]:
    return {
        "name": name,
        "placement_group": group,
        "charges": {"host": GIB},
        "argv": ["/bin/true"],
        "startup_timeout_s": 1.0,
        "stop_grace_s": 1.0,
        "ttl_s": None,
        "idle_ttl_s": None,
        "priority": 0,
        "evictable": True,
    }


def plan(victims: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "workload": "chat",
        "placement_group": "chat-v1",
        "feasible": True,
        "needs_eviction": bool(victims),
        "victims": victims,
        "reasons": [],
        "pools": [
            {
                "pool": "gpu",
                "required_bytes": GIB,
                "headroom_bytes": 8 * GIB,
                "recovered_bytes": 0,
                "projected_bytes": 8 * GIB,
                "satisfied": True,
            }
        ],
        "summary": "fits",
    }


class Fleet:
    """One machine short of memory, one with room, one of an older version and one that is off."""

    def __init__(self) -> None:
        self.victims: tuple[str, ...] = ()
        self.calls: list[tuple[str, str, str]] = []
        self.hangs = False
        self.known: dict[str, str] = {}
        self.members = [
            member("local", "Desk", direction="self", offer="none"),
            member(_SHORT, "Spark"),
            member(_ROOMY, "Mac"),
            member(_OLD, "Old", direction="out", offer="needs_update"),
            member(_GONE, "Gone"),
        ]

    async def request(self, peer: str, method: str, path: str, body: bytes) -> tuple[int, bytes]:
        self.calls.append((peer, method, path))
        if peer == _GONE and self.hangs:
            await asyncio.sleep(60)
        if peer == _GONE:
            details = [{"reason": "unreachable"}]
            error = {"code": "peer_unavailable", "message": "no", "details": details}
            return 503, json.dumps({"error": error}).encode()
        answers: dict[str, Any] = {
            "/status": {"pools": [{"pool": "gpu", "domains": ["gpu0"]}], "workloads": []},
            "/optimise/plan": {"reclaim": [], "kept": []},
            "/profiles": [profile("chat", "chat-v1")],
            "/ready": {"ready": True, "checks": {}},
            "/plan": plan(self.victims),
        }
        if peer == _SHORT:
            answers["/status"] = {
                "pools": [{"pool": "gpu", "domains": ["gpu0"], "level": "over", "new": 1}],
                "workloads": [
                    {
                        "workload_id": "chat-1",
                        "spec_name": "chat",
                        "state": "running",
                        "charges": {"gpu0": 30 * GIB},
                    }
                ],
            }
            answers["/optimise/plan"] = {
                "reclaim": [{"workload_id": "chat-1", "frees": {"gpu": 30 * GIB}}],
                "advice": [
                    {"kind": "oversized", "workload_id": "chat-1", "bytes": 4 * GIB},
                    {"kind": "cache", "pool": "gpu"},
                ],
            }
        return 200, json.dumps(answers[path]).encode()


async def suggestions(found: Fleet) -> list[dict[str, Any]]:
    application = FastAPI()

    async def read(_: Request) -> None:
        return None

    fleet.register_fleet(application, lambda: found.members, found.request, read, found.known.get)
    client = AsgiClient(application)
    first = await client.request("GET", "/fleet/suggestions")
    asked = len(found.calls)
    again = await client.request("GET", "/fleet/suggestions")
    assert again.data == first.data
    assert len(found.calls) == asked
    return list(first.data["suggestions"])


def test_suggestions_put_the_most_useful_first_and_only_read() -> None:
    found = Fleet()
    shown = asyncio.run(suggestions(found))
    assert [(s["kind"], s["environment"]) for s in shown] == [
        ("move", _SHORT),
        ("repair", _GONE),
        ("free_idle", _SHORT),
        ("resize", _SHORT),
        ("share_back", _OLD),
    ]
    move, repair, free, resize, share = shown
    assert move["target"] in ("local", _ROOMY, _OLD)
    assert (move["workload_id"], move["spec_name"], move["bytes"]) == ("chat-1", "chat", 30 * GIB)
    assert (repair["trouble"], "Gone" in repair["reason"]) == ("unreachable", True)
    assert (free["workload_id"], free["bytes"]) == ("chat-1", 30 * GIB)
    assert (resize["spec_name"], resize["bytes"]) == ("chat", 4 * GIB)
    assert "Update ballastd" in share["reason"]
    assert len({s["id"] for s in shown}) == len(shown)
    assert {(method, path) for _, method, path in found.calls} <= {
        ("GET", "/status"),
        ("GET", "/profiles"),
        ("GET", "/ready"),
        ("POST", "/plan"),
        ("POST", "/optimise/plan"),
    }


def test_nothing_is_moved_that_would_stop_something_or_to_a_manual_machine() -> None:
    crowded = Fleet()
    crowded.victims = ("other-1",)
    assert "move" not in [s["kind"] for s in asyncio.run(suggestions(crowded))]
    chosen = Fleet()
    chosen.members = [
        dict(m, preference="manual") if m["id"] != _SHORT else m for m in chosen.members
    ]
    assert "move" not in [s["kind"] for s in asyncio.run(suggestions(chosen))]
    reader = Fleet()
    reader.members = [dict(m, access="read") for m in reader.members]
    kinds = [s["kind"] for s in asyncio.run(suggestions(reader))]
    assert "move" not in kinds
    assert "free_idle" not in kinds


@pytest.mark.parametrize("known", [None, "one_way", "unreachable"])
def test_a_machine_that_takes_too_long_gets_the_reason_that_is_known(
    monkeypatch: pytest.MonkeyPatch, known: str | None
) -> None:
    monkeypatch.setattr(fleet, "_DEADLINE_S", 0.05)
    found = Fleet()
    found.hangs = True
    found.known = {} if known is None else {_GONE: known}
    (repair,) = [s for s in asyncio.run(suggestions(found)) if s["kind"] == "repair"]
    assert repair["trouble"] == (known or "slow")


def test_at_most_eight_suggestions(monkeypatch: pytest.MonkeyPatch) -> None:
    found = Fleet()
    found.members = [member(f"{n:064x}", f"m{n}", direction="out", offer="none") for n in range(12)]
    assert len(asyncio.run(suggestions(found))) == 8


def test_a_daemon_suggests_sharing_back_and_only_to_those_who_may_read(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            target, _ = await m.pair(address())
            found = await m.here.request("GET", "/fleet/suggestions", token=READ)
            assert found.status == 200, found.data
            (share,) = found.data["suggestions"]
            assert (share["kind"], share["environment"]) == ("share_back", target)
            assert (await m.here.request("GET", "/fleet/suggestions")).status == 401
            across = await m.here.request(
                "GET", f"/environments/{target}/fleet/suggestions", token=READ
            )
            assert across.status == 404
        async with running(app(tmp_path / "solo", "Solo", AuthConfig())) as solo:
            found = await solo.request("GET", "/fleet/suggestions")
            assert found.data == {"suggestions": []}

    asyncio.run(scenario())
