"""``depends_on``, ``[workloads.metrics]`` and what ``/status`` and ``/plan`` tell the GUI."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig
from ballastd.drivers.fake import FakeDriver
from ballastd.errors import DriverError
from ballastd.orchestrator.optimise import Optimiser
from ballastd.store import StateStore, WorkloadRecord
from ballastd.tray.model import Status
from ballastd.tray.view import Evict, Stop, build_menu, confirmation
from ballastd.usage import Idle, InUse, Use
from ballastd.workload import LaunchSpec
from tests.asgi import AsgiClient, running
from tests.test_tray import actions, healthy

GIB = 2**30


def workload(name: str, gib: int, **fields: Any) -> dict[str, Any]:
    return {
        "name": name,
        "charges": {"host": f"{gib}GiB"},
        "launch": {"argv": ["/bin/true"]},
        "stop_grace_s": 0.5,
        "startup_timeout_s": 2.0,
        **fields,
    }


def parse(tmp_path: Path, *workloads: dict[str, Any], **extra: Any) -> DaemonConfig:
    return DaemonConfig.model_validate(
        {
            "state_dir": str(tmp_path / "state"),
            "daemon": {
                "driver": "fake",
                "sweep_interval_s": 0.05,
                "reap_interval_s": 0.05,
                "admission_timeout_s": 2.0,
            },
            "topology": {
                "pools": [
                    {
                        "id": "unified",
                        "kind": "unified",
                        "capacity_bytes": "64GiB",
                        "floor_bytes": "4GiB",
                    }
                ],
                "domains": [
                    {"id": "host", "kind": "host", "pool": "unified"},
                    {"id": "gpu0", "kind": "device", "pool": "unified"},
                ],
            },
            "workloads": list(workloads),
            **extra,
        }
    )


def run(tmp_path: Path, scenario: Callable[[AsgiClient], Awaitable[None]], *specs: Any) -> None:
    pinned = any(spec["name"] == "pinned" for spec in specs)
    config = parse(tmp_path, *specs, policies={"pinned": {"evictable": False}} if pinned else {})
    settings = ServerSettings(config=config, driver="fake")

    async def main() -> None:
        async with running(create_app(settings)) as client:
            await scenario(client)

    asyncio.run(main())


async def start(c: AsgiClient, name: str) -> tuple[str, str]:
    reply = await c.request("POST", "/leases", {"workload": name, "owner": f"{name}-owner"})
    assert reply.status == 201, reply.data
    return reply.data["workload_id"], reply.data["lease"]["lease_id"]


async def state(c: AsgiClient) -> dict[str, Any]:
    reply = await c.request("GET", "/status")
    assert reply.status == 200, reply.data
    found = reply.data
    assert isinstance(found, dict)
    return found


async def endings(c: AsgiClient) -> dict[str, tuple[str, str, str | None]]:
    found = (await state(c))["endings"]
    assert all(entry["age_s"] >= 0 for entry in found)
    assert len({entry["spec_name"] for entry in found}) == len(found)
    return {e["spec_name"]: (e["workload_id"], e["outcome"], e["reason"]) for e in found}


@pytest.mark.parametrize(
    ("specs", "message"),
    [
        ([workload("a", 1, depends_on=["ghost"])], "depends on unknown workloads"),
        ([workload("a", 1, depends_on=["a"])], "goes round in a circle"),
        (
            [workload("a", 1, depends_on=["b"]), workload("b", 1, depends_on=["a"])],
            "goes round in a circle",
        ),
        (
            [
                workload("a", 1, depends_on=["b"]),
                workload("b", 1, depends_on=["c"]),
                workload("c", 1, depends_on=["a"]),
            ],
            "goes round in a circle",
        ),
    ],
)
def test_depends_on_must_name_known_workloads_without_a_circle(
    tmp_path: Path, specs: list[dict[str, Any]], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        parse(tmp_path, *specs)


def test_a_valid_dependency_graph_is_accepted(tmp_path: Path) -> None:
    config = parse(
        tmp_path,
        workload("app", 1, depends_on=["db", "model"]),
        workload("db", 1),
        workload("model", 1, depends_on=["db"]),
    )
    assert config.workloads[0].depends_on == ("db", "model")


@pytest.mark.parametrize("kind", ["vllm", "ollama"])
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:18000",
        "http://127.0.0.1:18000/",
        "http://localhost:18000",
        "http://[::1]:18000",
    ],
)
def test_a_loopback_base_address_may_report_metrics(tmp_path: Path, kind: str, url: str) -> None:
    config = parse(tmp_path, workload("a", 1, metrics={"kind": kind, "url": url}))
    assert config.workloads[0].metrics is not None
    assert config.workloads[0].metrics.url == url


@pytest.mark.parametrize(
    "metrics",
    [
        {"kind": "vllm", "url": "https://127.0.0.1:18000"},
        {"kind": "vllm", "url": "http://192.0.2.10:18000"},
        {"kind": "vllm", "url": "http://model.example:18000"},
        {"kind": "vllm", "url": "http://127.0.0.1.evil.example"},
        {"kind": "vllm", "url": "http://" + "user" + ":" + "pw" + "@127.0.0.1:18000"},
        {"kind": "vllm", "url": "http://127.0.0.1:18000/metrics"},
        {"kind": "ollama", "url": "http://127.0.0.1:18000/api/ps"},
        {"kind": "vllm", "url": "http://127.0.0.1:18000?x=1"},
        {"kind": "vllm", "url": "http://127.0.0.1:18000?"},
        {"kind": "vllm", "url": "http://127.0.0.1:18000#f"},
        {"kind": "vllm", "url": "http://127.0.0.1:0"},
        {"kind": "vllm", "url": "http://127.0.0.1:65536"},
        {"kind": "vllm", "url": "http://127.0.0.1:18000\r\nX: y"},
        {"kind": "other", "url": "http://127.0.0.1:18000"},
        {"kind": "vllm"},
        {"kind": "vllm", "url": "http://127.0.0.1:18000", "extra": 1},
    ],
)
def test_other_metrics_settings_are_refused(tmp_path: Path, metrics: dict[str, Any]) -> None:
    parse(tmp_path, workload("a", 1))
    with pytest.raises(ValueError, match=r"workloads\.0\.metrics"):
        parse(tmp_path, workload("a", 1, metrics=metrics))


def test_pools_name_their_domains_and_profiles_their_dependencies(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        (pool,) = (await state(c))["pools"]
        assert pool["domains"] == ["host", "gpu0"]
        profiles = (await c.request("GET", "/profiles")).data
        assert {p["name"]: p["depends_on"] for p in profiles} == {"app": ["db"], "db": []}

    run(tmp_path, scenario, workload("app", 1, depends_on=["db"]), workload("db", 1))


def test_a_profile_says_what_it_is_if_the_configuration_does(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        profiles = (await c.request("GET", "/profiles")).data
        said = {p["name"]: p["description"] for p in profiles}
        assert said == {"app": "Answers questions.", "db": None}

    run(tmp_path, scenario, workload("app", 1, description="Answers questions."), workload("db", 1))


@pytest.mark.parametrize("description", ["", " ", "two\nlines", "x" * 201, 5])
def test_a_description_is_one_short_line(tmp_path: Path, description: object) -> None:
    with pytest.raises(ValueError, match=r"workloads\.0\.description"):
        parse(tmp_path, workload("a", 1, description=description))


def test_status_names_the_active_dependants(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        db, _ = await start(c, "db")
        (only,) = (await state(c))["workloads"]
        assert only["dependants"] == []
        app, app_lease = await start(c, "app")
        second, _ = await start(c, "other")
        found = {w["workload_id"]: w["dependants"] for w in (await state(c))["workloads"]}
        assert found == {db: sorted([app, second]), app: [], second: []}
        await c.request("DELETE", f"/leases/{app_lease}", {"owner": "app-owner"})
        found = {w["workload_id"]: w["dependants"] for w in (await state(c))["workloads"]}
        assert found == {db: [second], second: []}

    run(
        tmp_path,
        scenario,
        workload("db", 1),
        workload("app", 1, depends_on=["db"]),
        workload("other", 1, depends_on=["db"]),
    )


@pytest.mark.parametrize("use", [InUse(0), Idle(0)])
def test_status_reads_each_workload_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use: Use
) -> None:
    monkeypatch.setattr(Optimiser, "_use", lambda *_, **__: use)

    async def scenario(c: AsgiClient) -> None:
        started = [await start(c, name) for name in ("one", "two")]
        read: list[str] = []
        state_name = "idle" if isinstance(use, Idle) else "in_use"
        asking = asyncio.current_task()
        original = StateStore.get_workload

        def note(store: StateStore, workload_id: str) -> WorkloadRecord | None:
            if asyncio.current_task() is asking:
                read.append(workload_id)
            return original(store, workload_id)

        monkeypatch.setattr(StateStore, "get_workload", note)
        shown = (await c.request("GET", "/status")).data
        assert sorted(read) == sorted(wid for wid, _ in started)
        assert {lease["state"] for lease in shown["leases"]} == {"running"}
        assert {w["use"]["state"] for w in shown["workloads"]} == {state_name}

    run(tmp_path, scenario, workload("one", 4), workload("two", 4))


def test_the_tray_warns_with_the_dependants_of_a_real_status(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        await start(c, "db")
        app, _ = await start(c, "app")
        menu = build_menu(healthy(Status.model_validate(await state(c))), dashboard=None)
        warned = {
            (type(a), a.workload_id): confirmation(a).text
            for a in actions(menu)
            if isinstance(a, Stop | Evict)
        }
        assert len(warned) == 4
        for (_, workload_id), text in warned.items():
            assert (f"Still in use by: {app}." in text) is (workload_id != app)

    run(tmp_path, scenario, workload("db", 1), workload("app", 1, depends_on=["db"]))


def test_a_plan_names_who_uses_its_victims(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("POST", "/plan", {"workload": "target"})).data["dependants"] == []
        a, _ = await start(c, "a")
        b, _ = await start(c, "b")
        user, _ = await start(c, "pinned")
        plan = (await c.request("POST", "/plan", {"workload": "target"})).data
        assert sorted(plan["victims"]) == sorted([a, b])
        assert plan["dependants"] == [user]
        fits = (await c.request("POST", "/plan", {"workload": "tiny"})).data
        assert (fits["victims"], fits["dependants"]) == ([], [])

    run(
        tmp_path,
        scenario,
        workload("a", 20),
        workload("b", 20, depends_on=["a"]),
        workload("pinned", 10, depends_on=["a"]),
        workload("target", 50),
        workload("tiny", 1),
    )


def test_an_ending_says_how_the_last_workload_of_a_profile_ended(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert await endings(c) == {}

        first, lease = await start(c, "small")
        assert await endings(c) == {}
        await c.request("DELETE", f"/leases/{lease}", {"owner": "small-owner"})
        assert await endings(c) == {"small": (first, "stopped", "lease_released")}

        second, _ = await start(c, "small")
        assert await endings(c) == {"small": (first, "stopped", "lease_released")}
        reply = await c.request("POST", f"/workloads/{second}/stop", {"wait": True})
        assert reply.status == 200, reply.data
        assert await endings(c) == {"small": (second, "evicted", "operator_stop")}

        third, _ = await start(c, "small")
        fourth, _ = await start(c, "large")
        assert await endings(c) == {"small": (third, "evicted", "evicted")}

        drained = (await c.request("POST", "/drain", {"close": False})).data
        assert drained["ok"], drained
        assert await endings(c) == {
            "small": (third, "evicted", "evicted"),
            "large": (fourth, "stopped", "drain"),
        }

    run(tmp_path, scenario, workload("small", 20), workload("large", 45))


@pytest.mark.parametrize("never_ready", [False, True], ids=["launch", "readiness"])
def test_a_start_that_fails_ends_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, never_ready: bool
) -> None:
    fields: dict[str, Any] = {}
    if never_ready:
        probe = {"kind": "tcp", "host": "127.0.0.1", "port": 1, "interval_s": 0.05}
        fields = {"readiness": {**probe, "timeout_s": 0.1}, "startup_timeout_s": 0.3}
        monkeypatch.setattr(FakeDriver, "exit_on_stop", True)
    else:

        def refuse(self: FakeDriver, workload_id: str, spec: LaunchSpec) -> Any:
            raise DriverError("cannot launch")

        monkeypatch.setattr(FakeDriver, "launch", refuse)

    async def scenario(c: AsgiClient) -> None:
        reply = await c.request("POST", "/leases", {"workload": "a", "owner": "me"})
        assert reply.status >= 400, reply.data
        ((workload_id, outcome, reason),) = (await endings(c)).values()
        assert workload_id in reply.data["error"]["message"]
        assert outcome == "failed"
        assert reason
        assert reason != "None"
        if not never_ready:
            assert "cannot launch" in reason

    run(tmp_path, scenario, workload("a", 1, **fields))


def test_a_drain_ends_only_what_was_approved(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        _, first = await start(c, "one")
        body = {"bytes": GIB, "owner": "me"}
        held = (await c.request("POST", "/reservations", body)).data["reservation"]
        approved = [first, held["reservation_id"]]
        _, second = await start(c, "two")
        for listed in ([], approved):
            refused = await c.request("POST", "/drain", {"approved": listed})
            assert (refused.status, refused.data["error"]["code"]) == (409, "drain_not_approved")
            assert second in refused.data["error"]["message"]
        found = await state(c)
        assert (len(found["leases"]), len(found["reservations"])) == (2, 1)
        assert (await c.request("GET", "/ready")).status == 200
        done = await c.request("POST", "/drain", {"approved": [*approved, second, "lease-gone"]})
        assert (done.data["ok"], (await state(c))["leases"]) == (True, [])

    run(tmp_path, scenario, workload("one", 4), workload("two", 4))
