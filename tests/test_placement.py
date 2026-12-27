"""Placement compares read-only plans. Only a selected daemon can start a workload."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from ballastd.api.placement import register_placement
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig
from tests.asgi import AsgiClient, running
from tests.test_api import GIB, make_config

_PEER = "a" * 64
_SOURCE = {"environment": "local", "workload": "big"}


def _app(path: Path, profile: str, targets: list[str] | None = None) -> FastAPI:
    raw = make_config(path).model_dump(mode="json")
    for workload in raw["workloads"]:
        if workload["name"] == profile:
            workload.update(placement_group="chat-v2", placement_targets=targets)
    config = DaemonConfig.model_validate(raw)
    return create_app(ServerSettings(config=config, driver="fake"))


def _dashboard(local: AsgiClient, remote: AsgiClient, calls: list[tuple[str, str]]) -> AsgiClient:
    app = FastAPI()

    async def request(peer: str, method: str, path: str, body: bytes) -> tuple[int, bytes]:
        calls.append((peer, path))
        reads = (("GET", "/profiles"), ("GET", "/ready"), ("GET", "/status"), ("POST", "/plan"))
        assert (method, path) in reads
        if peer == "b" * 64:
            return 200, b"{}"
        if peer == "c" * 64:
            raise TimeoutError
        client = local if peer == "local" else remote
        reply = await client.request(method, path, json.loads(body) if body else None)
        return reply.status, reply.body

    def environments() -> list[dict[str, str]]:
        return [
            {"id": "local", "access": "control"},
            {"id": _PEER, "access": "control"},
            {"id": "b" * 64, "access": "control"},
            {"id": "c" * 64, "access": "control"},
            {"id": "d" * 64, "access": "read"},
        ]

    register_placement(app, environments, request)
    return AsgiClient(app)


def test_choose_existing_then_no_eviction_then_other_plans(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with (
            running(_app(tmp_path / "one", "big")) as local,
            running(_app(tmp_path / "two", "small")) as remote,
        ):
            calls: list[tuple[str, str]] = []
            dashboard = _dashboard(local, remote, calls)
            lease = await local.request("POST", "/leases", {"workload": "small", "owner": "me"})
            local_id = lease.data["workload_id"]
            reply = await dashboard.request("POST", "/placement", _SOURCE)
            first, second = reply.data["candidates"]
            assert first["environment"] == _PEER
            assert first["workload"] == "small"
            assert first["headroom_bytes"] == 40 * GIB
            assert first["limiting_pool"] == "unified"
            assert first["victims"] == []
            assert second["environment"] == "local"
            assert second["victims"] == [local_id]
            assert second["headroom_bytes"] == 15 * GIB
            assert len((await local.request("GET", "/leases")).data) == 1
            assert (await remote.request("GET", "/leases")).data == []
            assert all(peer != "d" * 64 for peer, _ in calls)
            chosen = {
                "workload": first["workload"],
                "owner": "me",
                "approved_victims": first["victims"],
                "placement_group": first["placement_group"],
            }
            changed = await remote.request("POST", "/leases", dict(chosen, placement_group="old"))
            assert changed.status == 409
            started = await remote.request("POST", "/leases", chosen)
            assert started.status == 201
            again = await dashboard.request("POST", "/placement", _SOURCE)
            reuse, extra, other = again.data["candidates"]
            assert reuse["reuse"]
            assert reuse["reuse_id"] == started.data["workload_id"]
            assert reuse["victims"] == []
            assert reuse["headroom_bytes"] == 40 * GIB
            assert not extra["reuse"]
            assert extra["headroom_bytes"] == 20 * GIB
            assert second == other
            assert len((await remote.request("GET", "/leases")).data) == 1

    asyncio.run(scenario())


def test_placement_restrictions_apply_before_polling(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with (
            running(_app(tmp_path / "one", "big", [])) as local,
            running(_app(tmp_path / "two", "small", [_PEER])) as remote,
        ):
            calls: list[tuple[str, str]] = []
            dashboard = _dashboard(local, remote, calls)
            for workload in ("small", "big"):
                calls.clear()
                body = dict(_SOURCE, workload=workload)
                reply = await dashboard.request("POST", "/placement", body)
                assert [c["environment"] for c in reply.data["candidates"]] == ["local"]
                assert all(peer == "local" for peer, _ in calls)
            calls.clear()
            await dashboard.request(
                "POST", "/placement", {"environment": _PEER, "workload": "small"}
            )
            assert all(peer == _PEER for peer, _ in calls)
            bad = await local.request("POST", "/placement", dict(_SOURCE, url="bad"))
            assert bad.status == 422
            real = await local.request("POST", "/placement", _SOURCE)
            assert real.data["candidates"][0]["environment"] == "local"

    asyncio.run(scenario())


def test_placement_config_requires_unique_equivalence_and_full_ids(tmp_path: Path) -> None:
    raw = make_config(tmp_path).model_dump(mode="json")
    one, two = raw["workloads"][:2]
    one.update(placement_targets=[_PEER])
    with pytest.raises(ValidationError, match="requires a placement_group"):
        DaemonConfig.model_validate(raw)
    one.update(placement_group="shared", placement_targets=["local"])
    with pytest.raises(ValidationError, match="placement_targets"):
        DaemonConfig.model_validate(raw)
    one.update(placement_targets=[_PEER])
    two.update(placement_group="shared")
    with pytest.raises(ValidationError, match="placement groups must be unique"):
        DaemonConfig.model_validate(raw)
