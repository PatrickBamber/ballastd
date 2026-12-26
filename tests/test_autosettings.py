"""The settings of Auto Optimise: what they do, what is refused, and that every surface agrees."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.autosettings import (
    FILE_NAME,
    SETTINGS,
    AutoSettings,
    AutoSettingsChange,
    SettingsBook,
)
from ballastd.cli import main
from ballastd.client import BallastClient
from ballastd.errors import SettingsNotSaved
from ballastd.idlepolicy import IdleOverrides
from ballastd.metrics import MetricsSource, Reading, read_metrics
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import GIB, parse, start, state, workload
from tests.test_optimise import MUTATE, READ, Server, ask, serve, servers, until_idle

__all__ = ["servers"]

PATH = "/optimise/settings"
DEFAULTS = {
    "balanced_room_percent": 10.0,
    "balanced_pressure_s": 45.0,
    "aggressive_room_percent": 20.0,
    "aggressive_pressure_s": 15.0,
    "cooldown_s": 120.0,
    "stops_per_pass": 1,
    "protect_recent_s": 0.0,
    "plan_lifetime_s": 300.0,
    "answer_timeout_s": 1.5,
    "shadow": False,
    "shadow_room_percent": 3.0,
    "shadow_pressure_s": 15.0,
    "shadow_cooldown_s": 30.0,
    "shadow_protect_recent_s": 0.0,
    "idle_after_s": 900.0,
    "recent_uses": 3,
    "recent_within_s": 3600.0,
    "read_every_s": 15.0,
}
NUMBERS = [name for name, each in SETTINGS.items() if each.unit != "switch"]


def by_name(reply: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {each["name"]: each for each in reply["settings"]}


def daemon(
    tmp_path: Path,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    auto: dict[str, Any] | None = None,
    auth: AuthConfig | None = None,
) -> None:
    config = parse(tmp_path, workload("one", 4), auto_optimise=auto or {})

    async def run() -> None:
        settings = ServerSettings(config=config, driver="fake", auth=auth or AuthConfig())
        async with running(create_app(settings)) as client:
            await scenario(client)

    asyncio.run(run())


def test_the_defaults_are_what_was_fixed_before() -> None:
    assert AutoSettings().model_dump() == DEFAULTS
    assert {name: each.default for name, each in SETTINGS.items()} == DEFAULTS
    assert set(AutoSettingsChange.model_fields) == set(SETTINGS)
    for capacity in (64 * GIB, 7 * GIB + 3, 999):
        assert AutoSettings().room("balanced", capacity) == capacity // 10
        assert AutoSettings().room("aggressive", capacity) == capacity // 5


@pytest.mark.parametrize("name", NUMBERS)
@pytest.mark.parametrize("model", [AutoSettings, AutoSettingsChange])
def test_what_is_not_allowed_is_refused_and_the_range_named(
    name: str, model: type[AutoSettings | AutoSettingsChange]
) -> None:
    each = SETTINGS[name]
    for good in (each.low, each.high):
        assert getattr(model.model_validate({name: good}), name) == good
    for bad in (each.low - 0.1, each.high + 1, True, "10", float("nan"), float("inf")):
        with pytest.raises(ValidationError, match=f"from {each.low:g} to {each.high:g}"):
            model.model_validate({name: bad})
    with pytest.raises(ValidationError, match="Extra inputs"):
        model.model_validate({"cooldown": 10})


@pytest.mark.parametrize("model", [AutoSettings, AutoSettingsChange])
def test_a_switch_is_on_or_off_and_nothing_else(
    model: type[AutoSettings | AutoSettingsChange],
) -> None:
    assert model.model_validate({"shadow": True}).shadow is True
    for bad in (1, 0, "on", 1.0):
        with pytest.raises(ValidationError, match="has to be true or false"):
            model.model_validate({"shadow": bad})


def test_no_setting_is_forgotten_in_the_dashboard_or_the_reference() -> None:
    root = Path(__file__).parents[1]
    script = (root / "src/ballastd/web/tuning.js").read_text(encoding="utf-8")
    groups = script.split("const GROUPS = [")[1].split("\n];")[0]
    text = (root / "docs/REFERENCE.md").read_text(encoding="utf-8")
    table = "".join(line for line in text.splitlines() if line.startswith("| `"))
    for name in SETTINGS:
        assert f'"{name}"' in groups, name
        assert f"`{name}`" in table, name
        assert name in AutoSettings.model_fields
        assert name in AutoSettingsChange.model_fields


def test_the_schema_for_agents_names_the_ranges() -> None:
    properties = AutoSettingsChange.model_json_schema()["properties"]
    for name in NUMBERS:
        each = SETTINGS[name]
        number = next(part for part in properties[name]["anyOf"] if part["type"] != "null")
        assert (number["minimum"], number["maximum"]) == (each.low, each.high)
        assert number["description"] == each.help


def test_a_change_counts_more_than_the_file_and_can_be_taken_back(tmp_path: Path) -> None:
    configured = AutoSettings.model_validate({"cooldown_s": 60})
    book = SettingsBook(configured, tmp_path)
    book.change(AutoSettingsChange.model_validate({"cooldown_s": 30, "stops_per_pass": 2}))
    again = SettingsBook(configured, tmp_path)
    assert (again.current.cooldown_s, again.current.stops_per_pass) == (30, 2)
    assert [again.source(n) for n in ("cooldown_s", "stops_per_pass", "plan_lifetime_s")] == [
        "saved",
        "saved",
        "default",
    ]
    again.change(AutoSettingsChange(cooldown_s=None))
    assert (again.current.cooldown_s, again.source("cooldown_s")) == (60, "config")
    assert again.current.stops_per_pass == 2
    again.change(AutoSettingsChange(stops_per_pass=None))
    assert not (tmp_path / FILE_NAME).exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("text", ["{", "[]", '{"cooldown_s": 0}', '{"other": 1}', "\xff"])
def test_a_damaged_file_never_stops_the_daemon(tmp_path: Path, text: str) -> None:
    (tmp_path / FILE_NAME).write_text(text, encoding="latin-1")
    book = SettingsBook(AutoSettings(), tmp_path)
    assert book.current == AutoSettings()
    assert book.problem is not None
    book.change(AutoSettingsChange(cooldown_s=20.0))
    assert SettingsBook(AutoSettings(), tmp_path).current.cooldown_s == 20


def test_what_cannot_be_saved_does_not_apply(tmp_path: Path) -> None:
    book = SettingsBook(AutoSettings(), tmp_path / "missing")
    with pytest.raises(SettingsNotSaved, match="nothing changed"):
        book.change(AutoSettingsChange(cooldown_s=20.0))
    assert book.current == AutoSettings()


def test_the_api_shows_changes_and_checks_the_settings(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        found = await c.request("GET", PATH, token=READ)
        assert found.data["mode"] == "off"
        assert {n: e["value"] for n, e in by_name(found.data).items()} == {
            **DEFAULTS,
            "cooldown_s": 60,
        }
        assert by_name(found.data)["cooldown_s"]["source"] == "config"
        assert (await c.request("POST", PATH, {"cooldown_s": 30}, token=READ)).status == 403
        for body in ({"cooldown_s": 1}, {"stops_per_pass": 1.5}, {"other": 1}, {"mode": "off"}):
            assert (await c.request("POST", PATH, body, token=MUTATE)).status == 422
        refused = await c.request("POST", PATH, {"cooldown_s": 1}, token=MUTATE)
        assert "from 10 to 86400 seconds, not 1" in refused.data["error"]["details"][0]["msg"]
        done = await c.request("POST", PATH, {"cooldown_s": 30}, token=MUTATE)
        assert by_name(done.data)["cooldown_s"]["value"] == 30
        assert by_name(done.data)["cooldown_s"]["fallback"] == 60
        shown = (await c.request("GET", "/status", token=READ)).data["auto_settings"]
        assert shown == {**DEFAULTS, "cooldown_s": 30}

    auth = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
    daemon(tmp_path, scenario, {"cooldown_s": 60}, auth)


def test_changes_outlast_the_daemon_but_the_mode_does_not(tmp_path: Path) -> None:
    async def first(c: AsgiClient) -> None:
        await ask(c, "auto", {"mode": "balanced"})
        await ask(c, "settings", {"stops_per_pass": 3})

    async def second(c: AsgiClient) -> None:
        found = (await c.request("GET", PATH)).data
        assert (found["mode"], by_name(found)["stops_per_pass"]["value"]) == ("off", 3)

    daemon(tmp_path, first)
    config = parse(tmp_path, workload("one", 4))

    async def run() -> None:
        settings = ServerSettings(config=config, driver="fake", auth=AuthConfig())
        async with running(create_app(settings)) as client:
            await second(client)

    asyncio.run(run())


def test_agents_get_and_change_the_same_settings(tmp_path: Path) -> None:
    async def call(c: AsgiClient, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        result: dict[str, Any] = (await c.request("POST", "/mcp", body)).data["result"]
        return result

    async def scenario(c: AsgiClient) -> None:
        done = await call(c, "set_auto_optimise_settings", {"cooldown_s": 45})
        assert by_name(done["structuredContent"])["cooldown_s"]["value"] == 45
        found = await call(c, "get_auto_optimise_settings", {})
        assert found["structuredContent"] == (await c.request("GET", PATH)).data
        refused = await call(c, "set_auto_optimise_settings", {"stops_per_pass": 99})
        assert refused["isError"]
        assert "from 1 to 10" in json.dumps(refused)
        back = await call(c, "set_auto_optimise_settings", {"cooldown_s": None})
        assert by_name(back["structuredContent"])["cooldown_s"]["source"] == "default"

    daemon(tmp_path, scenario)


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch) -> Callable[..., tuple[int, str, list[Any]]]:
    def run(*arguments: str) -> tuple[int, str, list[Any]]:
        sent: list[Any] = []

        def call(_: BallastClient, method: str, path: str, body: Any = None) -> Any:
            sent.append((method, path, body))
            if path == "/optimise/auto":
                return body
            each = SETTINGS["cooldown_s"]
            row = {"name": "cooldown_s", "value": 60, "unit": "seconds", "source": "saved"}
            row |= {"minimum": each.low, "maximum": each.high}
            return {"mode": "off", "problem": None, "settings": [row]}

        monkeypatch.setattr(BallastClient, "call", call)
        done = CliRunner().invoke(main, ["auto", *arguments, "--url", "http://127.0.0.1:9"])
        return done.exit_code, done.output, sent

    return run


def test_the_command_line(cli: Callable[..., tuple[int, str, list[Any]]]) -> None:
    code, output, sent = cli("show")
    assert (code, sent) == (0, [("GET", PATH, None)])
    assert "10 to 86400, changed here" in output
    body = {"cooldown_s": 60, "stops_per_pass": 2}
    assert cli("set", "cooldown_s=60", "stops_per_pass=2")[2] == [("POST", PATH, body)]
    assert cli("set", "shadow=on")[2] == [("POST", PATH, {"shadow": True})]
    assert cli("reset", "cooldown_s")[2] == [("POST", PATH, {"cooldown_s": None})]
    assert cli("reset", "--all")[2] == [("POST", PATH, dict.fromkeys(SETTINGS))]
    assert cli("mode", "balanced")[2] == [("POST", "/optimise/auto", {"mode": "balanced"})]


@pytest.mark.parametrize(
    ("arguments", "words"),
    [
        (["set", "cooldown_s=1"], "cooldown_s has to be a number from 10 to 86400 seconds, not 1"),
        (["set", "cooldown_s"], "cooldown_s has to be a number"),
        (["set", "cooldown_s=soon"], "cooldown_s has to be a number"),
        (["set", "stops_per_pass=1.5"], "has to be a whole number from 1 to 10"),
        (["set", "speed=1"], "speed is no setting"),
        (["reset"], "--all"),
    ],
)
def test_the_command_line_refuses_before_it_asks(
    cli: Callable[..., tuple[int, str, list[Any]]], arguments: list[str], words: str
) -> None:
    code, output, sent = cli(*arguments)
    assert (code, sent) == (2, [])
    assert words in output


@pytest.mark.parametrize(("stops", "left"), [(1, 2), (2, 1), (10, 0)])
def test_stops_in_a_row_are_limited_and_end_the_pass(
    tmp_path: Path,
    servers: Callable[[], Server],
    monkeypatch: pytest.MonkeyPatch,
    stops: int,
    left: int,
) -> None:
    async def scenario(c: AsgiClient) -> None:
        ids = [(await start(c, name))[0] for name in ("one", "two", "three")]
        await until_idle(c, *ids)
        reply = await c.request(
            "POST", "/reservations", {"owner": "test", "bytes": 48 * GIB, "ttl_s": 60}
        )
        assert reply.status == 201, reply.data
        opt = c.app.state.runtime.optimiser
        await ask(c, "settings", {"stops_per_pass": stops, "balanced_room_percent": 50})
        await ask(c, "auto", {"mode": "balanced"})
        monkeypatch.setattr(AutoSettings, "pressure_s", lambda *_: 0.0)
        opt.sample_pressure()
        await opt.automatic()
        assert len((await state(c))["workloads"]) == left
        opt.sample_pressure()
        await opt.automatic()
        assert len((await state(c))["workloads"]) == left

    serve(tmp_path, scenario, {name: servers() for name in ("one", "two", "three")})


@pytest.mark.parametrize("change", ["settings", "mode", "recovered", "unverified"])
def test_a_pass_ends_early_if_something_changes_after_its_first_stop(
    tmp_path: Path,
    servers: Callable[[], Server],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    async def scenario(c: AsgiClient) -> None:
        ids = [(await start(c, name))[0] for name in ("one", "two", "three")]
        await until_idle(c, *ids)
        body = {"owner": "test", "bytes": 48 * GIB, "ttl_s": 60}
        held = (await c.request("POST", "/reservations", body)).data["reservation"]
        opt = c.app.state.runtime.optimiser
        await ask(c, "settings", {"stops_per_pass": 3, "balanced_room_percent": 50})
        await ask(c, "auto", {"mode": "balanced"})
        monkeypatch.setattr(AutoSettings, "pressure_s", lambda *_: 0.0)
        original = opt._stop_one

        async def stop_one(*args: Any) -> bool:
            done = bool(await original(*args))
            if change == "settings":
                await ask(c, "settings", {"cooldown_s": 60})
            if change == "mode":
                await ask(c, "auto", {"mode": "off"})
            if change == "recovered":
                path = f"/reservations/{held['reservation_id']}"
                assert (await c.request("DELETE", path, {"owner": "test"})).status == 200
                await ask(c, "auto", {"mode": "balanced"})
                opt.settings = AutoSettings(stops_per_pass=3, balanced_room_percent=1)
            return done and change != "unverified"

        monkeypatch.setattr(opt, "_stop_one", stop_one)
        opt.sample_pressure()
        await opt.automatic()
        assert len((await state(c))["workloads"]) == 2

    serve(tmp_path, scenario, {name: servers() for name in ("one", "two", "three")})


def test_the_pause_counts_from_the_end_of_a_slow_stop(
    tmp_path: Path, servers: Callable[[], Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "one")
        await until_idle(c, wid)
        await c.request("POST", "/reservations", {"owner": "t", "bytes": 48 * GIB, "ttl_s": 60})
        orch, opt = c.app.state.runtime.orchestrator, c.app.state.runtime.optimiser
        await ask(c, "settings", {"cooldown_s": 10, "balanced_room_percent": 50})
        await ask(c, "auto", {"mode": "balanced"})
        monkeypatch.setattr(AutoSettings, "pressure_s", lambda *_: 0.0)
        begin, real_now, late = orch.begin_reap, orch.now_ns, [0]

        def slow(*args: Any, **more: Any) -> Any:
            task = begin(*args, **more)
            task.add_done_callback(lambda _: late.__setitem__(0, 12 * 10**9))
            return task

        opt.sample_pressure()
        monkeypatch.setattr(orch, "begin_reap", slow)
        monkeypatch.setattr(orch, "now_ns", lambda: real_now() + late[0])
        await opt.automatic()
        assert late[0]
        assert opt._cooling()

    serve(tmp_path, scenario, {"one": servers()})


def test_a_change_of_the_settings_restarts_the_measurement(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "one")
        await until_idle(c, wid)
        await c.request("POST", "/reservations", {"owner": "t", "bytes": 48 * GIB, "ttl_s": 60})
        opt = c.app.state.runtime.optimiser
        await ask(c, "auto", {"mode": "balanced"})
        opt.sample_pressure()
        assert not opt._pressure
        await ask(c, "settings", {"balanced_room_percent": 25})
        opt.sample_pressure()
        assert opt._pressure
        await ask(c, "settings", {"balanced_pressure_s": 5})
        assert not opt._pressure

    serve(tmp_path, scenario, {"one": servers()})


def test_plans_and_questions_use_their_settings(
    tmp_path: Path, servers: Callable[[], Server], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = []

    def read(source: MetricsSource, timeout_s: float) -> Reading | None:
        asked.append(timeout_s)
        return read_metrics(source, timeout_s)

    async def scenario(c: AsgiClient) -> None:
        wid, _ = await start(c, "one")
        await until_idle(c, wid)
        await ask(c, "settings", {"plan_lifetime_s": 40, "answer_timeout_s": 0.7})
        assert 0 < (await ask(c, "plan"))["expires_in_s"] <= 40
        monkeypatch.setattr(c.app.state.runtime.optimiser, "_read", read)
        await c.app.state.runtime.optimiser.observe()
        assert asked[-1] == 0.7

    serve(tmp_path, scenario, {"one": servers()})


@pytest.mark.parametrize(
    ("old", "new", "value", "source"),
    [
        (None, None, 900, "default"),
        (120.0, None, 120, "config"),
        (None, 240.0, 240, "config"),
        (0.2, None, 0.2, "config"),
        (700_000.0, None, 700_000, "config"),
    ],
)
def test_idle_after_comes_from_either_place_and_a_saved_change_counts_more(
    tmp_path: Path, old: float | None, new: float | None, value: float, source: str
) -> None:
    config = parse(
        tmp_path,
        workload("one", 4),
        daemon={} if old is None else {"idle_after_s": old},
        auto_optimise={} if new is None else {"idle_after_s": new},
    )

    async def scenario() -> None:
        async with running(create_app(ServerSettings(config=config, driver="fake"))) as c:

            async def found() -> tuple[float, str]:
                reply = await c.request("GET", PATH)
                assert reply.status == 200, reply.data
                each = by_name(reply.data)["idle_after_s"]
                status = await c.request("GET", "/status")
                assert status.data["auto_settings"]["idle_after_s"] == each["value"]
                return each["value"], each["source"]

            assert await found() == (value, source)
            await ask(c, "settings", {"cooldown_s": 30})
            assert await found() == (value, source)
            await ask(c, "settings", {"idle_after_s": 60})
            assert await found() == (60, "saved")
            await ask(c, "settings", {"idle_after_s": None})
            assert await found() == (value, source)

    asyncio.run(scenario())


def test_idle_after_in_both_places_is_refused_and_both_are_named(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match=r"daemon\.idle_after_s or auto_optimise\.idle_after"):
        parse(
            tmp_path,
            workload("one", 4),
            daemon={"idle_after_s": 900},
            auto_optimise={"idle_after_s": 900},
        )


def test_a_policy_that_says_it_counts_more_than_the_setting() -> None:
    settings = AutoSettings(idle_after_s=60, recent_uses=5, recent_within_s=120)
    followed = IdleOverrides().rules(settings)
    assert (followed.idle_after_s, followed.recent_uses, followed.recent_within_s) == (60, 5, 120)
    own = IdleOverrides(idle_after_s=7, recent_uses=0, recent_within_s=9).rules(settings)
    assert (own.idle_after_s, own.recent_uses, own.recent_within_s) == (7, 0, 9)


def test_what_counts_as_idle_changes_at_once(tmp_path: Path, servers: Callable[[], Server]) -> None:
    config = parse(tmp_path, workload("one", 4, metrics={"kind": "vllm", "url": servers().url}))

    async def scenario() -> None:
        async with running(create_app(ServerSettings(config=config, driver="fake"))) as c:
            wid, _ = await start(c, "one")
            optimiser = c.app.state.runtime.optimiser
            await ask(c, "settings", {"idle_after_s": 1, "read_every_s": 1})
            await until_idle(c, wid)
            assert [r["workload_id"] for r in (await ask(c, "plan"))["reclaim"]] == [wid]
            await ask(c, "settings", {"recent_uses": 1})
            optimiser._tracker._tracks[wid] = replace(
                optimiser._tracker._tracks[wid], uses_ns=(optimiser._orch.now_ns(),)
            )
            assert (await ask(c, "plan"))["kept"][0]["code"] == "recently_used"
            await ask(c, "settings", {"recent_uses": 0})
            assert (await ask(c, "plan"))["reclaim"]
            await ask(c, "settings", {"idle_after_s": 3600})
            assert (await ask(c, "plan"))["kept"][0]["code"] == "in_use"

    asyncio.run(scenario())


def test_the_readings_follow_the_setting_without_a_restart(
    tmp_path: Path, servers: Callable[[], Server]
) -> None:
    server = servers()
    asked: list[None] = []
    server.before_answer = lambda: asked.append(None)
    config = parse(tmp_path, workload("one", 4, metrics={"kind": "vllm", "url": server.url}))

    async def scenario() -> None:
        async with running(create_app(ServerSettings(config=config, driver="fake"))) as c:
            await start(c, "one")
            optimiser = c.app.state.runtime.optimiser
            assert optimiser.interval_s == 15
            await ask(c, "settings", {"read_every_s": 30})
            assert optimiser.interval_s == 30
            await ask(c, "settings", {"idle_after_s": 8})
            assert optimiser.interval_s == 2
            await ask(c, "settings", {"idle_after_s": 900, "read_every_s": 1})
            seen = len(asked)
            for _ in range(100):
                if len(asked) >= seen + 2:
                    return
                await asyncio.sleep(0.1)
            raise AssertionError("still reading at the old interval")

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("change", "with_default"),
    [
        ({}, False),
        ({"shadow_room_percent": 4}, False),
        ({"idle_after_s": 60, "read_every_s": 5, "aggressive_room_percent": 30}, False),
        ({"balanced_room_percent": 12}, True),
        ({"protect_recent_s": 60}, True),
    ],
)
def test_the_arms_of_the_shadow_follow_the_settings(
    tmp_path: Path, change: dict[str, Any], with_default: bool
) -> None:
    careful = {
        "shadow_room_percent": 7,
        "shadow_pressure_s": 20,
        "shadow_cooldown_s": 40,
        "shadow_protect_recent_s": 50,
    }

    async def scenario(c: AsgiClient) -> None:
        await ask(c, "settings", {"shadow": True, **change})
        arms = (await c.request("GET", "/optimise/shadow")).data["arms"]
        assert ("default" in {arm["name"] for arm in arms}) is with_default
        await ask(c, "settings", careful)
        arms = (await c.request("GET", "/optimise/shadow")).data["arms"]
        found = {arm["name"]: arm for arm in arms}["careful"]
        figures = ("room_percent", "pressure_s", "cooldown_s", "protect_recent_s")
        assert [found[name] for name in figures] == [7, 20, 40, 50]

    daemon(tmp_path, scenario)
