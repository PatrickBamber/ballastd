"""The guard over HTTP, and how the daemon runs it."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, nullcontext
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
from ballastd.guard.engine import GuardEngine
from ballastd.guard.model import GuardHost, ProcessKey, ProcessRow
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


def _lease(key: ProcessKey, scope: str = "/a/none", boot_id: str = "synthetic") -> Lease:
    process = SimpleNamespace(
        pid=key.pid, start_time_ticks=key.started, boot_id=boot_id, cgroup_path=scope
    )
    return cast(Lease, SimpleNamespace(process=process))


def _process(key: ProcessKey) -> PidTarget:
    """Not validated, as the PIDs of the scripted host are above every real one."""
    return PidTarget.model_construct(pid=key.pid, start_time_ticks=key.started)


def _reservation(
    target: PidTarget | CgroupTarget | None, boot_id: str = "synthetic"
) -> Reservation:
    return cast(Reservation, SimpleNamespace(target=target, boot_id=boot_id))


def _service(
    tmp_path: Path,
    host: SyntheticGuardHost,
    leases: list[Lease],
    reservations: list[Reservation],
    scopes: Callable[[str], tuple[int, ...]] | None = None,
) -> GuardService:
    """The guard's service with this ledger, which it has read once."""
    ledger = SimpleNamespace(topology=SimpleNamespace(pools=()), headroom=dict)
    guard = GuardService(
        GuardSettings(),
        tmp_path,
        host.host,
        cast(Orchestrator, SimpleNamespace(ledger=ledger)),
        cast(StateStore, _Store(leases, reservations)),
        scopes=scopes,
    )
    guard._snapshot()
    return guard


def test_workloads_and_reservation_targets_are_never_touched(tmp_path: Path) -> None:
    host = SyntheticGuardHost()
    keys = [host.spawn("python") for _ in range(6)]
    first, second, alone, *held, late = keys
    lease = _lease(first, "/a/lease")
    pid = _reservation(_process(alone))
    group = _reservation(CgroupTarget(cgroup_path="/a/held", cgroup_inode=1))
    gone = _reservation(CgroupTarget(cgroup_path="/a/gone", cgroup_inode=2))
    members = {
        "/a/lease": (first.pid, second.pid),
        "/a/held": tuple(each.pid for each in held),
    }

    def scopes(path: str) -> tuple[int, ...]:
        if path not in members:
            raise ScopeGone("gone")
        return members[path]

    guard = _service(tmp_path, host, [lease], [pid, group, gone], scopes)
    assert guard._workload_pids() == (first, second, alone, *held)
    host.exit(held[1])
    assert guard._workload_pids() == (first, second, alone, held[0])
    members["/a/held"] = (held[0].pid, late.pid)
    assert guard._workload_pids() == (first, second, alone, held[0], late)


def _reserved(
    tmp_path: Path, host: SyntheticGuardHost, scopes: Callable[[str], tuple[int, ...]]
) -> GuardService:
    """The guard of a daemon with one reservation for a cgroup."""
    target = _reservation(CgroupTarget(cgroup_path="/a/held", cgroup_inode=1))
    return _service(tmp_path / "service", host, [], [target], scopes)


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

    service = _reserved(tmp_path, host, scopes)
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

    service = _reserved(tmp_path, host, scopes)
    engine = engine_for(host, tmp_path, STOP, workload_pids=service._workload_pids)
    run(engine, host, 30)
    assert "terminate" in {call.action for call in host.calls}
    engine.close()


def test_a_ledger_that_cannot_be_read_is_not_an_empty_one(tmp_path: Path) -> None:
    host = SyntheticGuardHost()
    member = host.spawn("python")
    service = _reserved(tmp_path, host, lambda _: (member.pid,))
    assert service._workload_pids() == (member,)
    listed = service._store.list_reservations

    def broken() -> tuple[Reservation, ...]:
        raise StateStoreError("no")

    cast(Any, service._store).list_reservations = broken
    service._snapshot()
    with pytest.raises(ProbeError):
        service._workload_pids()
    cast(Any, service._store).list_reservations = listed
    service._snapshot()
    assert service._workload_pids() == (member,)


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

    ledger = SimpleNamespace(topology=SimpleNamespace(pools=()), headroom=dict)
    host = SyntheticGuardHost()
    lease = _lease(host.spawn("python"), "/a/lease")

    async def run() -> None:
        guard = GuardService(
            GuardSettings(interval_s=0.2),
            tmp_path,
            host.host,
            cast(Orchestrator, SimpleNamespace(ledger=ledger)),
            cast(StateStore, _Store([lease], [])),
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


@contextmanager
def _missing(host: SyntheticGuardHost, *keys: ProcessKey) -> Iterator[None]:
    """The lists leave these out meanwhile, though they live."""
    read = host.read

    def without(*, first: int | None = None) -> tuple[ProcessRow, ...]:
        return tuple(row for row in read(first=first) if row.key not in keys)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(host, "read", without)
        yield


def _family(
    tmp_path: Path,
) -> tuple[SyntheticGuardHost, GuardEngine, ProcessKey, ProcessKey]:
    """A declared workload with a child, and the guard that watches both."""
    host = pressed()
    workload = host.spawn("python", memory=GIB)
    middle = host.spawn("python", parent=workload, memory=GIB)
    service = _service(tmp_path / "service", host, [_lease(workload)], [])
    engine = engine_for(host, tmp_path, STOP, workload_pids=service._workload_pids)
    return host, engine, workload, middle


@pytest.mark.parametrize("missing", [False, True])
def test_what_a_protected_orphan_starts_is_never_touched(tmp_path: Path, missing: bool) -> None:
    """Also if the orphan is not in the first list that has its child, and then ends."""
    host, engine, workload, middle = _family(tmp_path)
    orphan = host.spawn("python", parent=middle, memory=GIB)
    run(engine, host, 4)
    host.exit(middle)
    run(engine, host, 2)
    late = host.spawn("pytest", parent=orphan, memory=46 * GIB)
    if missing:
        with _missing(host, orphan):
            run(engine, host, 2)
        host.exit(orphan)
    run(engine, host, 16)
    assert host.alive(late)
    assert host.alive(workload)
    assert not host.calls
    engine.close()


@pytest.mark.parametrize("seen", [True, False])
@pytest.mark.parametrize("adopted", [True, False])
def test_what_starts_while_its_protected_parent_is_not_listed_is_never_touched(
    tmp_path: Path, seen: bool, adopted: bool
) -> None:
    """Also if no list ever had that parent, and if a listed process takes the orphan in."""
    host, engine, workload, middle = _family(tmp_path)
    reaper = host.spawn("systemd", memory=0)
    if seen:
        run(engine, host, 4)
    late = host.spawn("pytest", parent=middle, memory=46 * GIB)
    below = host.spawn("pytest", parent=late, memory=GIB)
    with _missing(host, middle):
        run(engine, host, 2)
    host.exit(middle)
    if adopted:
        host._find(late).parent = reaper.pid
    run(engine, host, 8)
    host.exit(late)
    host.set_memory(below, 46 * GIB)
    run(engine, host, 16)
    assert host.alive(below)
    assert host.alive(workload)
    assert not host.calls
    engine.close()


def test_what_is_nobodys_is_touched_once_its_parent_was_listed(tmp_path: Path) -> None:
    host, engine, workload, _ = _family(tmp_path)
    shell = host.spawn("bash")
    heavy_one = host.spawn("pytest", parent=shell, memory=46 * GIB)
    with _missing(host, shell):
        run(engine, host, 16)
        assert not host.calls
    run(engine, host, 16)
    assert not host.alive(heavy_one)
    assert host.alive(workload)
    engine.close()


def test_a_parent_that_this_user_may_not_see_protects_nobody_for_ever(tmp_path: Path) -> None:
    """As with ``hidepid``: no list ever has it, and the system says that there is none."""
    host, engine, workload, _ = _family(tmp_path)
    heavy_one = host.spawn("pytest", parent=4242, memory=46 * GIB)
    run(engine, host, 20)
    assert not host.alive(heavy_one)
    assert host.alive(workload)
    engine.close()


Lookup = Callable[[SyntheticGuardHost, int], int | None]


def _answers(kind: str) -> Lookup:
    """How the system answers for a PID: ``once`` knows no such process the first time."""
    asked: list[int] = []

    def answer(host: SyntheticGuardHost, pid: int) -> int | None:
        asked.append(pid)
        if kind == "refused":
            raise PermissionError(13, "no")
        if kind == "always" or (kind == "once" and len(asked) == 1):
            return None
        return SyntheticGuardHost.started(host, pid)

    return answer


@contextmanager
def _asked(host: SyntheticGuardHost, key: ProcessKey, kind: str) -> Iterator[None]:
    """No list has ``key``, and the system answers for it as ``kind`` says."""
    answer = _answers(kind)

    def started(pid: int) -> int | None:
        return answer(host, pid) if pid == key.pid else SyntheticGuardHost.started(host, pid)

    def key_of(pid: int) -> ProcessKey | None:
        found = started(pid)
        return None if found is None else ProcessKey(pid, found)

    with _missing(host, key), pytest.MonkeyPatch.context() as patch:
        patch.setattr(host, "started", started)
        patch.setattr(host, "key_of", key_of)
        yield


@pytest.mark.parametrize("answer", ["once", "always", "refused", "known"])
@pytest.mark.parametrize("declared_by", ["lease", "reservation", "scope"])
def test_a_child_of_a_workload_that_no_list_ever_had_is_never_touched(
    tmp_path: Path, declared_by: str, answer: str
) -> None:
    """Whatever the system says of the workload when it is asked for its start time."""
    host = pressed()
    workload = host.spawn("python", memory=GIB)
    leases = [_lease(workload)] if declared_by == "lease" else []
    target = CgroupTarget(cgroup_path="/a/held", cgroup_inode=1)
    reservations = {
        "lease": [],
        "reservation": [_reservation(_process(workload))],
        "scope": [_reservation(target)],
    }[declared_by]

    def scopes(path: str) -> tuple[int, ...]:
        return (workload.pid,) if path == "/a/held" else ()

    service = _service(tmp_path / "service", host, leases, reservations, scopes)
    more: dict[str, Any] = {}
    if declared_by == "scope":
        more["unmatched_pids"] = service.engine._unmatched_pids
    engine = engine_for(host, tmp_path, STOP, workload_pids=service._workload_pids, **more)
    child = host.spawn("pytest", parent=workload, memory=46 * GIB)
    with _asked(host, workload, answer):
        run(engine, host, 16)
    assert not host.calls
    assert host.alive(child)
    run(engine, host, 16)
    assert not host.calls
    assert host.alive(workload)
    engine.close()


def _scoped(
    tmp_path: Path, host: SyntheticGuardHost, scopes: Callable[[str], tuple[int, ...]]
) -> tuple[GuardService, GuardEngine]:
    """The guard of a daemon with one reservation for a cgroup, as the daemon wires it."""
    service = _reserved(tmp_path, host, scopes)
    engine = engine_for(
        host,
        tmp_path,
        STOP,
        workload_pids=service._workload_pids,
        unmatched_pids=service.engine._unmatched_pids,
    )
    return service, engine


@contextmanager
def _unidentified(host: SyntheticGuardHost, key: ProcessKey, kind: str) -> Iterator[None]:
    """The lists have ``key``, but the system answers for its PID as ``kind`` says."""
    answer = _answers(kind)

    def key_of(pid: int) -> ProcessKey | None:
        if pid != key.pid:
            return SyntheticGuardHost.key_of(host, pid)
        found = answer(host, pid)
        return None if found is None else ProcessKey(pid, found)

    def started(pid: int) -> int | None:
        hidden = pid == key.pid and kind == "always"
        return None if hidden else SyntheticGuardHost.started(host, pid)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(host, "key_of", key_of)
        patch.setattr(host, "started", started)
        yield


@pytest.mark.parametrize("answer", ["once", "always", "refused", "known"])
@pytest.mark.parametrize("below", [False, True])
@pytest.mark.parametrize("watched", [False, True])
def test_a_listed_member_of_a_scope_is_never_touched_whatever_its_identity(
    tmp_path: Path, watched: bool, below: bool, answer: str
) -> None:
    """``below``: the heavy one is a child of the member and not in the scope itself.
    ``watched``: both were known to be nobody's before the scope was declared. Once identified
    or listed under a PID of the scope, they stay protected after the reservation; if the
    system refuses to answer, nobody was ever identified, so the scope stays."""
    host = pressed()
    member = host.spawn("python" if below else "pytest", memory=GIB)
    heavy_one = host.spawn("pytest", parent=member, memory=GIB) if below else member
    held: list[int] = []
    _, engine = _scoped(tmp_path, host, lambda _: tuple(held))
    if watched:
        run(engine, host, 4)
    held.append(member.pid)
    host.set_memory(heavy_one, 46 * GIB)
    with _unidentified(host, member, answer):
        run(engine, host, 16)
        assert not host.calls
        if answer != "refused":
            held.clear()
        run(engine, host, 16)
    assert not host.calls
    assert host.alive(member)
    assert host.alive(heavy_one)
    engine.close()


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("deep", [False, True])
def test_what_a_member_left_that_ended_before_it_was_identified_is_never_touched(
    tmp_path: Path, deep: bool, scoped: bool
) -> None:
    """The scope still named the member, which then ended before its start time was read.
    ``scoped``: what it left is in the scope too."""
    host = pressed()
    member = host.spawn("python", memory=GIB)
    above = host.spawn("python", parent=member, memory=GIB) if deep else member
    child = host.spawn("pytest", parent=above, memory=46 * GIB)
    left = (child.pid,) if scoped else ()

    def scopes(_: str) -> tuple[int, ...]:
        if not host.alive(member):
            return left
        host.exit(member)
        return (member.pid, *left)

    service, engine = _scoped(tmp_path, host, scopes)
    run(engine, host, 2)
    assert service._unmatched == {member.pid}
    late = host.spawn("pytest", parent=child, memory=GIB)
    run(engine, host, 16)
    assert not host.calls
    assert host.alive(child)
    assert host.alive(late)
    assert not service._unmatched
    assert not engine._unmatched
    engine.close()


def test_a_later_process_with_the_pid_of_an_ended_member_is_not_taken_for_it(
    tmp_path: Path,
) -> None:
    """The member ended before it was identified; what it left stays protected."""
    host = pressed()
    member = host.spawn("python", memory=GIB)
    child = host.spawn("pytest", parent=member, memory=GIB)

    def scopes(_: str) -> tuple[int, ...]:
        if not host.alive(member):
            return ()
        host.exit(member)
        return (member.pid,)

    service, engine = _scoped(tmp_path, host, scopes)
    run(engine, host, 2)
    assert service._unmatched == {member.pid}
    host._next_pid = member.pid
    later = host.spawn("pytest", memory=46 * GIB)
    assert later.pid == member.pid
    run(engine, host, 16)
    assert not host.alive(later)
    assert host.alive(child)
    assert {call.key for call in host.calls} == {later}
    assert member not in engine._ancestry.spared
    engine.close()


def _reusing(
    host: SyntheticGuardHost, member: ProcessKey, left: tuple[int, ...], name: str, memory: int
) -> tuple[Callable[[str], tuple[int, ...]], list[ProcessKey]]:
    """A scope whose ``member`` ends, and whose PID a later process gets, after the scope named
    it and before its start time is read. ``left`` stays in the scope."""
    later: list[ProcessKey] = []

    def scopes(_: str) -> tuple[int, ...]:
        if later:
            return left
        host.exit(member)
        following, host._next_pid = host._next_pid, member.pid
        later.append(host.spawn(name, memory=memory))
        host._next_pid = following
        assert later[0].pid == member.pid
        assert later[0] != member
        return (member.pid, *left)

    return scopes, later


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("deep", [False, True])
@pytest.mark.parametrize("watched", [False, True])
@pytest.mark.parametrize("omitted", [False, True])
def test_what_a_member_left_is_never_touched_if_its_pid_was_reused_before_it_was_identified(
    tmp_path: Path, omitted: bool, watched: bool, deep: bool, scoped: bool
) -> None:
    """``scoped``: what it left is in the scope too. ``watched``: all were known to be nobody's
    before the scope was declared. ``omitted``: the list of that look misses the member."""
    host = pressed()
    member = host.spawn("python", memory=GIB)
    above = host.spawn("python", parent=member, memory=GIB) if deep else member
    child = host.spawn("pytest", parent=above, memory=GIB)
    left = (child.pid,) if scoped else ()
    reusing, later = _reusing(host, member, left, "python", GIB)
    held = not watched
    _, engine = _scoped(tmp_path, host, lambda path: reusing(path) if held else ())
    if watched:
        run(engine, host, 4)
    held = True
    host.set_memory(child, 46 * GIB)
    with _missing(host, member) if omitted else nullcontext():
        run(engine, host, 2)
    assert later
    late = host.spawn("pytest", parent=child, memory=GIB)
    run(engine, host, 16)
    host.exit(later[0])
    run(engine, host, 16)
    assert not {call.key for call in host.calls} & {child, late, above}
    assert host.alive(child)
    assert host.alive(late)
    assert not engine._unmatched
    assert member not in engine._ancestry.spared
    engine.close()


@pytest.mark.parametrize("below", [False, True])
def test_a_process_that_reused_the_pid_of_a_member_before_it_was_identified_is_not_spared(
    tmp_path: Path, below: bool
) -> None:
    """``below``: the heavy one is a later child of it. A list that is read again before the
    next look at the scopes has them already."""
    host = pressed()
    member = host.spawn("python", memory=GIB)
    child = host.spawn("pytest", parent=member, memory=GIB)
    memory = GIB if below else 46 * GIB
    scopes, later = _reusing(host, member, (), "python" if below else "pytest", memory)
    _, engine = _scoped(tmp_path, host, scopes)
    run(engine, host, 2)
    heavy_one = host.spawn("pytest", parent=later[0], memory=46 * GIB) if below else later[0]
    assert engine._look_again(host.host)
    assert heavy_one.pid in engine._ancestry.untouchable
    run(engine, host, 16)
    assert not host.alive(heavy_one)
    assert host.alive(child)
    assert {call.key for call in host.calls} == {heavy_one}
    assert not {later[0], heavy_one} & engine._ancestry.spared
    engine.close()


def test_a_member_with_the_pid_of_a_process_that_the_list_still_had_is_protected(
    tmp_path: Path,
) -> None:
    """It is in the scope itself, and stays there: only the look that found it leaves it out."""
    host = pressed()
    before = host.spawn("python", memory=GIB)
    reusing, later = _reusing(host, before, (), "pytest", 46 * GIB)
    _, engine = _scoped(tmp_path, host, lambda path: reusing(path) or (later[0].pid,))
    run(engine, host, 16)
    assert not host.calls
    assert host.alive(later[0])
    assert later[0] in engine._ancestry.spared
    engine.close()


def test_a_list_newer_than_the_scopes_protects_an_unidentified_pid_only_meanwhile(
    tmp_path: Path,
) -> None:
    """The guard lists again after a pause and does not walk the scopes for that. Whoever has
    the PID by then may be the member that the list before missed, or a later process."""
    host = pressed()
    member = host.spawn("python", memory=GIB)

    def scopes(_: str) -> tuple[int, ...]:
        if not host.alive(member):
            return ()
        host.exit(member)
        return (member.pid,)

    _, engine = _scoped(tmp_path, host, scopes)
    run(engine, host, 2)
    host._next_pid = member.pid
    later = host.spawn("pytest", memory=46 * GIB)
    below = host.spawn("python", parent=later, memory=GIB)
    assert engine._look_again(host.host)
    assert {later.pid, below.pid} <= engine._ancestry.untouchable
    run(engine, host, 16)
    assert not host.alive(later)
    engine.close()


def test_what_was_nobodys_is_left_alone_once_its_hidden_parent_is_an_unidentified_member(
    tmp_path: Path,
) -> None:
    host = pressed()
    member = host.spawn("python", memory=GIB)
    child = host.spawn("pytest", parent=member, memory=GIB)
    held: list[int] = []
    _, engine = _scoped(tmp_path, host, lambda _: tuple(held))
    run(engine, host, 4)
    held.append(member.pid)
    host.set_memory(child, 46 * GIB)
    with _asked(host, member, "always"):
        run(engine, host, 16)
    run(engine, host, 16)
    assert not host.calls
    assert host.alive(child)
    engine.close()


def test_a_child_of_an_unlisted_workload_stays_protected_after_its_lease(tmp_path: Path) -> None:
    host = pressed()
    workload = host.spawn("python", memory=GIB)
    leases = [_lease(workload)]
    service = _service(tmp_path / "service", host, leases, [])
    engine = engine_for(host, tmp_path, STOP, workload_pids=service._workload_pids)
    child = host.spawn("pytest", parent=workload, memory=46 * GIB)
    with _asked(host, workload, "always"):
        run(engine, host, 4)
        leases.clear()
        service._snapshot()
        run(engine, host, 16)
    assert host.alive(child)
    assert not host.calls
    engine.close()


@pytest.mark.parametrize("answer", ["once", "always"])
@pytest.mark.parametrize("orphan", [False, True])
def test_a_new_child_of_a_protected_process_that_seems_to_have_ended_is_never_touched(
    tmp_path: Path, answer: str, orphan: bool
) -> None:
    host, engine, workload, middle = _family(tmp_path)
    parent = host.spawn("python", parent=middle, memory=GIB)
    run(engine, host, 4)
    if orphan:
        host.exit(middle)
        run(engine, host, 2)
    child = host.spawn("pytest", parent=parent, memory=46 * GIB)
    with _asked(host, parent, answer):
        run(engine, host, 16)
    run(engine, host, 16)
    assert not host.calls
    assert host.alive(child)
    assert host.alive(workload)
    engine.close()


@pytest.mark.parametrize("hidden", ["workload", "parent"])
def test_one_wrong_answer_for_a_parent_below_a_workload_costs_nobody(
    tmp_path: Path, hidden: str
) -> None:
    """The parent was never listed. ``workload``: the workload above it is missing too, so
    that the parent may be of it even if the system never knows it."""
    host, engine, workload, middle = _family(tmp_path)
    child = host.spawn("pytest", parent=middle, memory=46 * GIB)
    if hidden == "workload":
        with _missing(host, workload), _asked(host, middle, "always"):
            assert not {workload, middle} & {row.key for row in host.read()}
            run(engine, host, 16)
    else:
        with _asked(host, middle, "once"):
            run(engine, host, 16)
    run(engine, host, 16)
    assert not host.calls
    assert host.alive(child)
    engine.close()


def test_a_hidden_parent_protects_nobody_once_every_workload_is_listed(tmp_path: Path) -> None:
    host, engine, workload, _ = _family(tmp_path)
    heavy_one = host.spawn("pytest", parent=4242, memory=46 * GIB)
    with _missing(host, workload):
        run(engine, host, 16)
        assert not host.calls
    run(engine, host, 20)
    assert not host.alive(heavy_one)
    assert host.alive(workload)
    engine.close()


def test_what_ran_before_its_ancestor_was_declared_is_protected_from_then_on(
    tmp_path: Path,
) -> None:
    host = pressed()
    workload = host.spawn("python", memory=GIB)
    middle = host.spawn("python", parent=workload, memory=GIB)
    worker = host.spawn("pytest", parent=middle, memory=GIB)
    leases: list[Lease] = []
    service = _service(tmp_path / "service", host, leases, [])
    engine = engine_for(host, tmp_path, STOP, workload_pids=service._workload_pids)
    host.advance(2)
    host.spawn("sleep")
    run(engine, host, 4)
    leases.append(_lease(workload))
    service._snapshot()
    host.set_memory(worker, 46 * GIB)
    with _missing(host, middle):
        run(engine, host, 2)
    host.exit(middle)
    run(engine, host, 16)
    assert host.alive(worker)
    assert not host.calls
    engine.close()


@pytest.mark.parametrize("reserved", [False, True])
@pytest.mark.parametrize("watched", [False, True])
def test_a_later_process_with_the_pid_of_a_workload_is_not_taken_for_it(
    tmp_path: Path, reserved: bool, watched: bool
) -> None:
    """The ledger still names the one that has ended when the later one is first seen."""
    host = pressed()
    workload = host.spawn("python", memory=GIB)
    target = _process(workload)
    leases = [] if reserved else [_lease(workload)]
    reservations = [_reservation(target)] if reserved else []
    service = _service(tmp_path / "service", host, leases, reservations)
    engine = engine_for(host, tmp_path, STOP, workload_pids=service._workload_pids)
    if watched:
        run(engine, host, 4)
    host.exit(workload)
    host.advance(1)
    host._next_pid = workload.pid
    later = host.spawn("pytest", memory=46 * GIB)
    assert later.pid == workload.pid
    run(engine, host, 2)
    leases.clear()
    reservations.clear()
    service._snapshot()
    run(engine, host, 16)
    assert not host.alive(later)
    engine.close()


def test_a_workload_of_an_earlier_boot_protects_nobody(tmp_path: Path) -> None:
    host = pressed()
    key = host.spawn("pytest", memory=46 * GIB)
    target = _process(key)
    service = _service(
        tmp_path, host, [_lease(key, boot_id="before")], [_reservation(target, "before")]
    )
    assert service._workload_pids() == ()


def test_while_the_boot_cannot_be_told_nobody_knows_who_is_a_workload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = pressed()
    service = _service(tmp_path, host, [_lease(host.spawn("python"))], [])

    def unknown(*_: object) -> ProcessKey | None:
        raise ProbeError("not now")

    monkeypatch.setattr(host, "recorded", unknown)
    engine = engine_for(host, tmp_path / "engine", STOP, workload_pids=service._workload_pids)
    host.spawn("pytest", memory=46 * GIB)
    run(engine, host, 16)
    assert not host.calls
    engine.close()
