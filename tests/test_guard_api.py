"""The guard over HTTP, and how the daemon runs it."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from ballastd.api import server
from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import Components, ServerSettings, build_components
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig, DriverKind
from ballastd.errors import ProbeError, ScopeGone, StateStoreError
from ballastd.guard.model import GuardHost
from ballastd.guard.service import GuardService
from ballastd.guard.settings import GuardSettings
from ballastd.guard.synthetic import SyntheticGuardHost
from ballastd.lease import Lease
from ballastd.link_scope import operation
from ballastd.orchestrator.engine import Orchestrator
from ballastd.orchestrator.optimise import OptimisePlan
from ballastd.reservation import CgroupTarget, PidTarget, Reservation
from ballastd.store import StateStore
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import parse, workload
from tests.test_guard_engine import engine_for, heavy, pressed, run
from tests.test_optimise import MUTATE, READ

GIB = 2**30
AUTH = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
WAITER = "a" * 32
TICKET = "grd-" + "0" * 16
ROUTES = (
    ("GET", "/guard"),
    ("GET", "/guard/log"),
    ("GET", "/settings/guard"),
    ("POST", "/settings/guard"),
    ("POST", "/guard/tickets"),
    ("POST", f"/guard/tickets/{TICKET}/renew"),
    ("DELETE", f"/guard/tickets/{TICKET}"),
)


def app_for(
    tmp_path: Path, host: Callable[[], GuardHost | None] | None = None, **sections: Any
) -> FastAPI:
    config = parse(tmp_path, workload("one", 4), **sections)
    settings = ServerSettings(config=config, driver="fake", auth=AUTH)
    return create_app(settings, guard_host=host)


def daemon(
    tmp_path: Path,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    host: Callable[[], GuardHost | None] | None = None,
    **sections: Any,
) -> None:
    async def run() -> None:
        async with running(app_for(tmp_path, host, **sections)) as client:
            await scenario(client)

    asyncio.run(run())


def ask(**more: Any) -> dict[str, Any]:
    return {"waiter": WAITER, "program": "pytest", "kind": "test_runner", "workers": 2, **more}


def by_name(reply: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {each["name"]: each for each in reply["settings"]}


async def eventually(true: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not true():
            await asyncio.sleep(0.05)


def test_no_route_of_the_guard_crosses_a_link() -> None:
    for method, path in ROUTES:
        assert operation(method, path) is None


def test_a_token_is_needed_and_a_read_token_changes_nothing(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for method, path in ROUTES:
            body = {"/settings/guard": {}, "/guard/tickets": ask()}.get(path, {})
            sent = None if method != "POST" else body
            assert (await c.request(method, path, sent)).status == 401, path
            wanted = 200 if method == "GET" else 403
            assert (await c.request(method, path, sent, token=READ)).status == wanted, path

    daemon(tmp_path, scenario)


def test_a_foreign_web_page_changes_nothing(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        reply = await c.request(
            "POST",
            "/settings/guard",
            {"max_guarded": 3},
            token=MUTATE,
            headers={"origin": "https://example.org"},
        )
        assert reply.status == 403

    daemon(tmp_path, scenario)


def test_bodies_and_ids_are_checked(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for path, body in (
            ("/settings/guard", {"colour": 1}),
            ("/settings/guard", {"max_guarded": 0}),
            ("/guard/tickets", ask(argv=["x"])),
            ("/guard/tickets", ask(program="/srv/bin/pytest")),
            (f"/guard/tickets/{TICKET}/renew", {"owner": "x"}),
            ("/guard/tickets/nope/renew", {}),
        ):
            assert (await c.request("POST", path, body, token=MUTATE)).status == 422, body
        for limit in (0, 1001):
            reply = await c.request("GET", f"/guard/log?limit={limit}", token=READ)
            assert reply.status == 422
        reply = await c.request(
            "POST", "/settings/guard", {"critical_available_percent": 80}, token=MUTATE
        )
        assert (reply.status, reply.data["error"]["code"]) == (422, "conflicting_settings")

    daemon(tmp_path, scenario)


@pytest.mark.parametrize(
    "section",
    [{"colour": 1}, {"max_guarded": 0}, {"interval_s": 0.0}, {"declared_action": "stop"}],
)
def test_the_configuration_refuses_what_it_does_not_know(
    tmp_path: Path, section: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        parse(tmp_path, workload("one", 4), guard=section)


def test_a_ticket_from_start_to_end(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        taken = (await c.request("POST", "/guard/tickets", ask(), token=MUTATE)).data
        assert taken["admitted"] is True
        ticket = taken["ticket"]["ticket_id"]
        path = f"/guard/tickets/{ticket}"
        assert (await c.request("POST", f"{path}/renew", {}, token=MUTATE)).status == 200
        unknown = await c.request(
            "POST", f"{path}/renew", {"pid": 999_999, "pid_start": 1}, token=MUTATE
        )
        assert (unknown.status, unknown.data["error"]["code"]) == (409, "invalid_ticket_target")
        status = (await c.request("GET", "/guard", token=READ)).data
        assert [each["ticket_id"] for each in status["tickets"]] == [ticket]
        assert (await c.request("DELETE", path, token=MUTATE)).status == 204
        gone = await c.request("DELETE", path, token=MUTATE)
        assert (gone.status, gone.data["error"]["code"]) == (404, "unknown_ticket")
        entries = (await c.request("GET", "/guard/log", token=READ)).data["entries"]
        assert "ticket_granted" in {each["event"] for each in entries}
        for path in ("/guard", "/guard/log"):
            assert "argv" not in json.dumps((await c.request("GET", path, token=READ)).data)

    daemon(tmp_path, scenario)


def test_what_the_ledger_owes_is_not_free_for_a_launch(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        held = await c.request(
            "POST",
            "/reservations",
            {"size": "55GiB", "owner": "render", "evict": False},
            token=MUTATE,
        )
        assert held.status == 201
        answer = (
            await c.request("POST", "/guard/tickets", ask(memory_bytes=6 * GIB), token=MUTATE)
        ).data
        assert (answer["admitted"], answer["position"]) == (False, 1)

    daemon(tmp_path, scenario)


def test_changes_stay_and_are_logged_by_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def change(c: AsgiClient) -> None:
        body = {"max_guarded": 3, "protected_names": ["ollama", "vllm"]}
        with caplog.at_level(logging.INFO, logger="ballastd"):
            done = await c.request("POST", "/settings/guard", body, token=MUTATE)
        assert by_name(done.data)["max_guarded"]["value"] == 3
        assert "guard: settings changed: max_guarded, protected_names" in caplog.text
        assert "ollama" not in caplog.text

    async def later(c: AsgiClient) -> None:
        found = by_name((await c.request("GET", "/settings/guard", token=READ)).data)
        assert found["max_guarded"]["source"] == "saved"
        assert found["max_guarded"]["value"] == 3
        assert found["max_guarded"]["fallback"] == 2
        assert found["max_workers"]["source"] == "config"
        reset = await c.request("POST", "/settings/guard", {"max_guarded": None}, token=MUTATE)
        assert by_name(reset.data)["max_guarded"]["source"] == "default"

    daemon(tmp_path, change, guard={"max_workers": 5})
    daemon(tmp_path, later, guard={"max_workers": 5})


def test_a_damaged_file_is_left_out_as_a_whole(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir(mode=0o700)
    (tmp_path / "state" / "guard.json").write_text('{"max_guarded": 3, "colour": 1}')

    async def scenario(c: AsgiClient) -> None:
        found = (await c.request("GET", "/settings/guard", token=READ)).data
        assert found["problem"]
        assert by_name(found)["max_guarded"]["value"] == 2

    daemon(tmp_path, scenario)


def test_closing_resumes_everything_held(tmp_path: Path) -> None:
    host = SyntheticGuardHost()
    heavy = [host.spawn("pytest", memory=31 * GIB) for _ in range(2)]

    async def scenario(c: AsgiClient) -> None:
        await eventually(lambda: bool(host.paused()))

    daemon(
        tmp_path,
        scenario,
        lambda: host.host,
        guard={"unmanaged_action": "pause", "interval_s": 0.2, "action_gap_s": 0.0},
    )
    assert host.paused() == frozenset()
    assert all(host.alive(each) and not host.niceness(each) for each in heavy)
    assert host.closed


class _Store:
    def __init__(self, leases: list[Lease], reservations: list[Reservation]) -> None:
        self.list_leases = lambda: tuple(leases)
        self.list_reservations = lambda: tuple(reservations)


def test_workloads_and_reservation_targets_are_never_touched(tmp_path: Path) -> None:
    lease = SimpleNamespace(process=SimpleNamespace(pid=11, cgroup_path="/a/lease"))
    pid = SimpleNamespace(target=PidTarget(pid=21, start_time_ticks=1))
    group = SimpleNamespace(target=CgroupTarget(cgroup_path="/a/held", cgroup_inode=1))
    gone = SimpleNamespace(target=CgroupTarget(cgroup_path="/a/gone", cgroup_inode=2))
    members = {"/a/lease": (11, 12), "/a/held": (31, 32)}

    def scopes(path: str) -> tuple[int, ...]:
        if path not in members:
            raise ScopeGone("gone")
        return members[path]

    ledger = SimpleNamespace(topology=SimpleNamespace(pools=()), headroom=dict)
    guard = GuardService(
        GuardSettings(),
        tmp_path,
        None,
        cast(Orchestrator, SimpleNamespace(ledger=ledger)),
        cast(StateStore, _Store([cast(Lease, lease)], cast(list[Reservation], [pid, group, gone]))),
        scopes=scopes,
    )
    guard._snapshot()
    assert guard._workload_pids() == (11, 12, 21, 31, 32)
    members["/a/held"] = (31, 33)
    assert guard._workload_pids() == (11, 12, 21, 31, 33)


def _reserved(tmp_path: Path, scopes: Callable[[str], tuple[int, ...]]) -> GuardService:
    """The guard of a daemon with one reservation for a cgroup."""
    target = SimpleNamespace(target=CgroupTarget(cgroup_path="/a/held", cgroup_inode=1))
    ledger = SimpleNamespace(topology=SimpleNamespace(pools=()), headroom=dict)
    guard = GuardService(
        GuardSettings(),
        tmp_path / "service",
        None,
        cast(Orchestrator, SimpleNamespace(ledger=ledger)),
        cast(StateStore, _Store([], cast(list[Reservation], [target]))),
        scopes=scopes,
    )
    guard._snapshot()
    return guard


STOP = GuardSettings.model_validate({"unmanaged_action": "stop", "stop_after_s": 6.0})


@pytest.mark.parametrize(
    "error", [None, ProbeError("no"), PermissionError(13, "no"), ValueError("no")]
)
def test_a_reservation_whose_scope_cannot_be_listed_is_never_touched(
    tmp_path: Path, error: Exception | None
) -> None:
    host = pressed()
    heavy(host, 24)
    held = heavy(host, 22)
    failing = [error]

    def scopes(_: str) -> tuple[int, ...]:
        if failing[0] is not None:
            raise failing[0]
        return tuple(key.pid for key in held)

    service = _reserved(tmp_path, scopes)
    engine = engine_for(host, tmp_path, STOP, workload_pids=service._workload_pids)
    run(engine, host, 30)
    assert [key for key in held if not host.alive(key)] == []
    assert not [call for call in host.calls if call.key in held]
    if error is not None:
        assert not host.calls
        assert any("cannot be told" in each for each in engine.status().problems)
        failing[0] = None
        run(engine, host, 30)
        assert not [call for call in host.calls if call.key in held]
    assert host.calls
    engine.close()


def test_a_scope_that_is_gone_does_not_stop_the_guard(tmp_path: Path) -> None:
    host = pressed()
    heavy(host, 24)
    heavy(host, 22)

    def scopes(_: str) -> tuple[int, ...]:
        raise ScopeGone("gone")

    service = _reserved(tmp_path, scopes)
    engine = engine_for(host, tmp_path, STOP, workload_pids=service._workload_pids)
    run(engine, host, 30)
    assert "terminate" in {call.action for call in host.calls}
    engine.close()


def test_a_ledger_that_cannot_be_read_is_not_an_empty_one(tmp_path: Path) -> None:
    service = _reserved(tmp_path, lambda _: (31,))
    assert service._workload_pids() == (31,)
    listed = service._store.list_reservations

    def broken() -> tuple[Reservation, ...]:
        raise StateStoreError("no")

    cast(Any, service._store).list_reservations = broken
    service._snapshot()
    with pytest.raises(ProbeError):
        service._workload_pids()
    cast(Any, service._store).list_reservations = listed
    service._snapshot()
    assert service._workload_pids() == (31,)


def test_a_host_that_cannot_be_made_leaves_the_guard_unsupported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def broken() -> GuardHost:
        raise OSError("/srv/secret/path")

    async def scenario(c: AsgiClient) -> None:
        reply = await c.request("GET", "/guard", token=READ)
        assert (reply.status, reply.data["supported"]) == (200, False)
        assert (await c.request("GET", "/status", token=READ)).status == 200

    daemon(tmp_path, scenario, broken)
    assert "OSError" in caplog.text
    assert "/srv/secret/path" not in caplog.text


def test_a_guard_that_cannot_start_or_close_does_not_break_the_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise RuntimeError("no")

    async def refuse_later(*_: object) -> None:
        raise RuntimeError("no")

    async def without(c: AsgiClient) -> None:
        for method, path in ROUTES:
            body = ask() if path == "/guard/tickets" else {}
            reply = await c.request(method, path, body if method == "POST" else None, token=MUTATE)
            assert (reply.status, reply.data["error"]["code"]) == (503, "guard_unavailable")
        assert (await c.request("GET", "/status", token=READ)).status == 200

    async def with_one(c: AsgiClient) -> None:
        assert (await c.request("GET", "/guard", token=READ)).status == 200

    with monkeypatch.context() as patched:
        patched.setattr(server, "GuardService", refuse)
        daemon(tmp_path, without)
    with monkeypatch.context() as patched:
        patched.setattr(GuardService, "close", refuse_later)
        daemon(tmp_path, with_one)
    daemon(tmp_path, with_one)


def test_injected_components_never_reach_real_processes(tmp_path: Path) -> None:
    config = parse(tmp_path, workload("one", 4))

    def fake(found: DaemonConfig, driver: DriverKind) -> Components:
        return build_components(found, "fake")

    async def run() -> None:
        settings = ServerSettings(config=config, driver="process", auth=AUTH)
        async with running(create_app(settings, components_factory=fake)) as c:
            assert (await c.request("GET", "/guard", token=READ)).data["supported"] is False

    asyncio.run(run())


class _Optimiser:
    def __init__(self) -> None:
        self.applied: list[str] = []
        self.on_plan: Callable[[], None] = lambda: None

    def plan(self) -> OptimisePlan:
        self.on_plan()
        return OptimisePlan("opt-1", (), ())

    async def apply(self, plan_id: str) -> None:
        self.applied.append(plan_id)


@pytest.mark.parametrize(("still_asked", "applied"), [(True, ["opt-1"]), (False, [])])
def test_relief_is_applied_only_while_it_is_still_asked(
    tmp_path: Path, still_asked: bool, applied: list[str]
) -> None:
    async def run() -> None:
        guard = GuardService(
            GuardSettings(declared_action="idle"),
            tmp_path,
            None,
            cast(Orchestrator, None),
            cast(StateStore, None),
        )
        optimiser = _Optimiser()
        guard._asked = "idle"
        if not still_asked:
            optimiser.on_plan = lambda: setattr(guard, "_asked", None)
        await guard._relieve(optimiser)
        assert optimiser.applied == applied

    asyncio.run(run())


def test_closing_releases_before_it_waits_for_a_slow_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        guard = GuardService(
            GuardSettings(),
            tmp_path,
            None,
            cast(Orchestrator, None),
            cast(StateStore, None),
        )
        closed: list[bool] = []
        monkeypatch.setattr(guard.engine, "close", lambda: closed.append(True))
        slow = asyncio.create_task(asyncio.sleep(30))
        guard._loop = slow
        await guard.close(0.5)
        assert closed == [True]
        slow.cancel()

    asyncio.run(run())


def test_scopes_are_walked_away_from_the_event_loop(tmp_path: Path) -> None:
    walked: list[int] = []

    def scopes(_: str) -> tuple[int, ...]:
        walked.append(threading.get_ident())
        return (12,)

    lease = SimpleNamespace(process=SimpleNamespace(pid=11, cgroup_path="/a/lease"))
    ledger = SimpleNamespace(topology=SimpleNamespace(pools=()), headroom=dict)
    host = SyntheticGuardHost()

    async def run() -> None:
        guard = GuardService(
            GuardSettings(interval_s=0.2),
            tmp_path,
            host.host,
            cast(Orchestrator, SimpleNamespace(ledger=ledger)),
            cast(StateStore, _Store([cast(Lease, lease)], [])),
            scopes=scopes,
            recover=False,
        )
        guard._snapshot()
        assert not walked
        guard.start(_Optimiser())
        await eventually(lambda: bool(walked))
        await guard.close(5)
        assert threading.get_ident() not in walked

    asyncio.run(run())
