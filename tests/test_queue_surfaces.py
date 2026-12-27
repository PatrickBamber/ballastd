"""The queue settings are the same on every surface, and the queue is shown the same way."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from ballastd.advancedsettings import SETTINGS, AdvancedSettings, AdvancedSettingsChange
from ballastd.api import placement, queueview
from ballastd.api.queueview import _Status, ahead_of, merged
from ballastd.api.schemas import PlanResponse, ProfileView
from ballastd.autosettings import Setting
from ballastd.cli import main
from ballastd.client import BallastClient
from ballastd.mcp.server import TOOLS
from ballastd.queuepolicy import POLICIES
from tests.asgi import AsgiClient
from tests.test_advanced_settings import PATH, by_name, daemon
from tests.test_machines_api import address, machines

GIB = 2**30


def _another(rule: Setting) -> Any:
    """A value that is allowed and is not the default."""
    if rule.unit == "switch":
        return not rule.default
    if rule.unit == "folder":
        return "~/results"
    middle = (rule.low + rule.high) / 2
    return int(middle) if rule.unit in ("count", "bytes") else middle


OTHERS: dict[str, tuple[Any, ...]] = {
    **{name: (_another(rule),) for name, rule in SETTINGS.items()},
    "sweep_interval_s": (0.05,),
    "commit_guard": (False,),
    "commit_floor_bytes": (0, 2 * GIB),
    "queue_policy": tuple(POLICIES),
    "queue_ageing_s": (0.0, 12.5),
    "queue_backfill": (True,),
}
"""Values to try for each setting. The file of the tests has ``[daemon] sweep_interval_s``, and two
different values are refused."""
CASES = [(name, value) for name, values in OTHERS.items() for value in values]


def test_every_surface_knows_every_setting() -> None:
    names = set(SETTINGS)
    assert set(OTHERS) == names
    assert set(AdvancedSettings.model_fields) == names
    assert set(AdvancedSettingsChange.model_fields) == names
    tool = next(t for t in TOOLS if t.name == "set_advanced_settings")
    schema = tool.arguments.model_json_schema()["properties"]
    assert set(schema) == names
    assert schema["queue_policy"]["anyOf"][0]["enum"] == list(POLICIES)
    assert SETTINGS["queue_policy"].choices == tuple(POLICIES)
    docs = Path(__file__).resolve().parents[1] / "docs"
    pages = (docs / "REFERENCE.md", docs / "reference" / "advanced-settings.md")
    text = "".join(page.read_text(encoding="utf-8") for page in pages)
    assert [name for name in (*names, *POLICIES) if f"`{name}`" not in text] == []


def _typed(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> dict[str, Any]:
    """What the command line sends for what a person types."""
    sent: list[Any] = []

    def call(_: BallastClient, method: str, path: str, body: Any = None) -> Any:
        assert (method, path) == ("POST", PATH)
        sent.append(body)
        return {"settings": [], "problem": None}

    monkeypatch.setattr(BallastClient, "call", call)
    text = {True: "on", False: "off"}[value] if isinstance(value, bool) else str(value)
    url = ["--url", "http://127.0.0.1:1"]
    done = CliRunner().invoke(main, ["advanced", "set", f"{name}={text}", *url])
    assert done.exit_code == 0, done.output
    (body,) = sent
    found: dict[str, Any] = body
    return found


@pytest.mark.parametrize(("name", "value"), CASES)
def test_config_cli_http_and_mcp_mean_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: Any
) -> None:
    typed = _typed(monkeypatch, name, value)
    assert typed == {name: value}
    seen: dict[str, Any] = {}

    async def mcp(c: AsgiClient, arguments: dict[str, Any]) -> dict[str, Any]:
        params = {"name": "set_advanced_settings", "arguments": arguments}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        found: dict[str, Any] = (await c.request("POST", "/mcp", body)).data["result"]
        return found["structuredContent"]  # type: ignore[no-any-return]

    def surface(kind: str) -> Any:
        async def scenario(c: AsgiClient) -> None:
            if kind == "mcp":
                await mcp(c, {name: value})
            elif kind == "http":
                assert (await c.request("POST", PATH, typed)).status == 200
            shown = by_name((await c.request("GET", PATH)).data)
            in_force = c.app.state.runtime.orchestrator.queue_state().rules
            seen[kind] = ({n: each["value"] for n, each in shown.items()}, in_force)

        return scenario

    for kind in ("config", "http", "mcp"):
        directory = tmp_path / kind
        directory.mkdir()
        daemon(directory, surface(kind), {name: value} if kind == "config" else None)
    assert seen["config"][0][name] == value
    assert seen["config"] == seen["http"] == seen["mcp"]


def test_a_request_over_a_link_waits_in_the_queue_of_the_other_machine(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with machines(tmp_path) as m:
            target, _ = await m.pair(address(), "control")
            await m.call(m.there, "POST", PATH, {"queue_policy": "priority"}, status=200)
            await m.call(m.here, "POST", PATH, {"queue_policy": "priority"}, status=200)
            held = {"size": "58GiB", "owner": "blocker"}
            blocker = await m.call(m.there, "POST", "/reservations", held, status=201)
            far = f"/environments/{target}/reservations"
            asked = {"size": "40GiB", "wait_s": 30.0}
            low = {**asked, "owner": "low", "queue_priority": 1}
            high = {**asked, "owner": "high", "queue_priority": 2}
            tasks = []
            for number, (client, path, body) in enumerate(
                ((m.there, "/reservations", low), (m.here, far, high))
            ):
                tasks.append(asyncio.ensure_future(m.call(client, "POST", path, body, status=201)))
                async with asyncio.timeout(15):
                    while True:
                        fleet = await m.call(m.here, "GET", "/fleet/queue", status=200)
                        if len(fleet["waiting"]) > number:
                            break
                        await asyncio.sleep(0.02)
            assert [(w["owner"], w["environment"]) for w in fleet["waiting"]] == [
                ("high", target),
                ("low", target),
            ]
            key = blocker["reservation"]["reservation_id"]
            mine = {"owner": "blocker"}
            await m.call(m.there, "DELETE", f"/reservations/{key}", mine, status=200)
            async with asyncio.timeout(15):
                won = await tasks[1]
            assert won["reservation"]["owner"] == "high"
            assert not tasks[0].done()
            tasks[0].cancel()
            await asyncio.gather(tasks[0], return_exceptions=True)

    asyncio.run(scenario())


def test_a_wrong_policy_is_refused_everywhere(tmp_path: Path) -> None:
    done = CliRunner().invoke(main, ["advanced", "set", "queue_policy=random"])
    assert done.exit_code == 2
    assert "has to be one of first_fit, fifo" in done.output
    with pytest.raises(ValueError, match="has to be one of"):
        AdvancedSettings.model_validate({"queue_policy": "random"})

    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("POST", PATH, {"queue_policy": "random"})).status == 422
        assert (await c.request("POST", PATH, {"queue_ageing_s": -1})).status == 422

    daemon(tmp_path, scenario)


def test_the_status_shows_the_queue_only_if_there_is_something_to_say(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert "queue" not in (await c.request("GET", "/status")).data
        await c.request("POST", PATH, {"queue_policy": "priority"})
        assert (await c.request("GET", "/status")).data["queue"]["policy"] == "priority"
        held = {"size": "58GiB", "owner": "first"}
        assert (await c.request("POST", "/reservations", held)).status == 201
        more = {"size": "40GiB", "owner": "b", "wait_s": 20.0, "queue_priority": 3}
        body = {"workload": "one", "owner": "a", "wait_s": 20.0, "estimate_s": 9.0}
        waiting = [
            asyncio.ensure_future(c.request("POST", "/reservations", more)),
            asyncio.ensure_future(c.request("POST", "/leases", body)),
        ]
        async with asyncio.timeout(10):
            while True:
                queue = (await c.request("GET", "/status")).data["queue"]
                if len(queue["waiting"]) == 2:
                    break
                await asyncio.sleep(0.01)
        first, second = queue["waiting"]
        assert (first["kind"], first["priority"], first["is_turn"]) == ("reservation", 3, True)
        assert (second["name"], second["estimate_s"], second["is_turn"]) == ("one", 9.0, False)
        fleet = (await c.request("GET", "/fleet/queue")).data
        assert [w["id"] for w in fleet["waiting"]] == [first["id"], second["id"]]
        refused = await c.request("POST", "/reservations", {"size": "1GiB", "owner": "late"})
        assert (refused.status, refused.data["error"]["code"]) == (409, "queue_ahead")
        for task in waiting:
            task.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)

    daemon(tmp_path, scenario)


def _profile(**fields: Any) -> ProfileView:
    made: Any = ProfileView
    found: ProfileView = made.model_construct(**fields)
    return found


def queued(key: str, waited: float, **more: Any) -> dict[str, Any]:
    fields = {"kind": "reservation", "stage": "room", "pools": ["ram"], "bytes": GIB}
    return {"id": key, "owner": key, "waited_s": waited, **fields, **more}


def status(policy: str, *waiting: dict[str, Any], **more: Any) -> _Status:
    queue = {"policy": policy, "ageing_s": 30.0, "backfill": False, "waiting": waiting, **more}
    data = {"version": "9", "pools": [{"pool": "ram", "domains": ["host"]}], "queue": queue}
    return _Status.model_validate_json(json.dumps(data))


def test_the_queues_of_several_machines_get_one_order() -> None:
    here = status("priority", queued("a", 3.0, priority=1), queued("b", 1.0, priority=7))
    there = status("fifo", queued("a", 9.0, priority=5), queued("old", 31.0, priority=-5))
    found = merged([("local", "here", here), ("p", "there", there), ("q", "gone", None)])
    assert [(w.environment, w.id) for w in found.waiting] == [
        ("p", "old"),
        ("local", "b"),
        ("p", "a"),
        ("local", "a"),
    ]
    assert found.policy == "priority"
    assert found.unknown == ("gone",)
    old_version = _Status.model_validate_json('{"pools": [{"pool": "ram"}]}')
    assert merged([("local", "here", old_version)]).waiting == ()


def test_a_fair_share_counts_what_an_owner_holds_on_all_machines() -> None:
    ann = {"owner": "ann", "held_bytes": 3 * GIB}
    bob = {"owner": "bob", "held_bytes": 2 * GIB}
    here = status(
        "fair_share", queued("a", 9.0, owner="ann"), queued("b", 1.0, owner="bob"), shares=[bob]
    )
    there = status("fair_share", shares=[ann])
    assert [w.id for w in merged([("local", "x", here)]).waiting] == ["a", "b"]
    both = merged([("local", "x", here), ("p", "y", there)])
    assert [w.id for w in both.waiting] == ["b", "a"]


@pytest.mark.parametrize(
    "bad",
    [
        {"owner": "\x1b[2J"},
        {"bytes": -1},
        {"waited_s": -1.0},
        {"priority": 10**6},
        {"name": "two\nlines"},
    ],
)
def test_what_a_peer_sends_is_checked(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        status("fifo", queued("a", 1.0, **bad))


def test_placement_counts_who_would_go_first() -> None:
    profile = ProfileView.model_validate(
        {
            "name": "chat",
            "charges": {"host": GIB},
            "argv": ("x",),
            "startup_timeout_s": 1.0,
            "stop_grace_s": 1.0,
            "ttl_s": None,
            "idle_ttl_s": None,
            "priority": 5,
            "evictable": True,
        }
    )
    waiting = (
        queued("a", 3.0, priority=1),
        queued("b", 1.0, priority=7),
        queued("c", 1.0, priority=9, pools=["vram"]),
        queued("d", 1.0, priority=9, stage="start"),
    )
    for policy, ahead in (("first_fit", 0), ("fifo", 2), ("priority", 1)):
        assert ahead_of(status(policy, *waiting), profile) == ahead


def test_a_fair_share_counts_what_is_held_where_another_policy_rules() -> None:
    here = status("fair_share", queued("ann", 9.0), queued("bob", 1.0))
    held = {"owner": "cli", "bytes": 40 * GIB, "identity": {"thread_id": "ann", "later": 1}}
    leased = {"owner": "bob", "charges": {"host": GIB}, "lease_id": "l1"}
    data = {"reservations": [held], "workloads": [leased]}
    there = _Status.model_validate_json(json.dumps(data))
    order = merged([("a", "A", here), ("b", "B", there)]).waiting
    assert [each.owner for each in order] == ["bob", "ann"]


def test_placement_does_not_count_who_is_passed() -> None:
    stuck = queued("big", 5.0, passed=True)
    behind = queued("next", 4.0)
    profile = _profile(charges={"host": GIB}, priority=0)
    assert ahead_of(status("fifo", stuck, behind), profile) == 1
    assert ahead_of(status("fifo", {**stuck, "passed": False}, behind), profile) == 2


def test_an_amount_over_several_pools_can_be_larger_than_one_pool() -> None:
    seen = merged([("a", "A", status("fifo", queued("big", 1.0, bytes=2**63)))])
    assert seen.waiting[0].bytes == 2**63


def test_a_slow_look_at_the_queue_does_not_lose_a_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    async def request(_: str, __: str, path: str, ___: bytes) -> tuple[int, bytes]:
        if path == "/status":
            await asyncio.sleep(5)
        return 200, b'{"ready": true, "checks": {}}'

    candidate: Any = placement.Candidate
    plan = candidate.model_construct(reuse=False, environment="there")
    monkeypatch.setattr(queueview, "_AHEAD_S", 0.05)
    monkeypatch.setattr(placement, "_DEADLINE_S", 1.0)
    monkeypatch.setattr(placement, "_choices", lambda *_: [plan])
    monkeypatch.setattr(PlanResponse, "model_validate_json", lambda _: None)
    profile = _profile(name="one", charges={"host": GIB}, priority=0)
    found = asyncio.run(placement.compare_target(request, "there", profile, original=True))
    assert [each.environment for each in found] == ["there"]


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-1", "1e999"])
@pytest.mark.parametrize(
    "command",
    [
        ["run", "one", "--wait"],
        ["run", "one", "--estimate"],
        ["lease", "acquire", "one", "--wait"],
        ["lease", "acquire", "one", "--estimate"],
        ["reserve", "1GiB", "--estimate"],
        ["reserve", "1GiB", "--priority"],
    ],
)
def test_a_figure_that_is_no_number_is_refused_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch, command: list[str], value: str
) -> None:
    def call(*_: object, **__: object) -> None:
        raise AssertionError("it was sent")

    monkeypatch.setattr(BallastClient, "call", call)
    if command[-1] == "--priority" and value == "-1":
        value = "-1001"
    command = [*command, value, "--url", "http://127.0.0.1:1"]
    done = CliRunner().invoke(main, command)
    assert (done.exit_code, type(done.exception)) == (2, SystemExit), done.output


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--priority", "5", "one"],
        ["run", "one", "--priority", "5"],
        ["run", "--thread", "t1", "one"],
        ["reserve", "--not-a-flag", "1GiB"],
    ],
)
def test_run_and_reserve_refuse_an_unknown_option(argv: list[str]) -> None:
    done = CliRunner().invoke(main, argv)
    assert done.exit_code == 2, done.output
    assert "No such option" in done.output


def test_command_flags_after_a_double_dash_are_not_ballast_options() -> None:
    done = CliRunner().invoke(
        main, ["run", "one", "--url", "http://127.0.0.1:1", "--", "true", "--priority", "5"]
    )
    assert done.exit_code == 3, done.output
    assert "No such option" not in done.output


def test_the_daemon_refuses_what_is_no_number_as_well(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for value in (float("nan"), float("inf"), -1.0, 10**400, True, "5"):
            for name in ("wait_s", "estimate_s", "queue_priority"):
                body = {"size": "1GiB", "owner": "a", name: value}
                wrong = not (name == "queue_priority" and value == -1.0)
                status = (await c.request("POST", "/reservations", body)).status
                assert status == 422 or not wrong, (name, value)
            assert (await c.request("POST", PATH, {"queue_ageing_s": value})).status == 422

    daemon(tmp_path, scenario)
