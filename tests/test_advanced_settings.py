"""``[advanced]``: the commit guard settings on every surface."""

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

from ballastd import hostos
from ballastd.advancedsettings import (
    FILE_NAME,
    SETTINGS,
    AdvancedBook,
    AdvancedSettings,
    AdvancedSettingsChange,
)
from ballastd.api.auth import AuthConfig
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.autosettings import AutoSettings
from ballastd.cli import main
from ballastd.client import BallastClient
from ballastd.delegation import AUTO_CGROUP_PARENT, resolve_config_cgroups
from ballastd.ledger import CommitReading
from ballastd.link_scope import operation
from ballastd.orchestrator.sweep import SweepReading
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import GIB, parse, workload
from tests.test_optimise import MUTATE, READ

PATH = "/settings/advanced"


def by_name(reply: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {each["name"]: each for each in reply["settings"]}


def daemon(
    tmp_path: Path,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    advanced: dict[str, Any] | None = None,
    auth: AuthConfig | None = None,
) -> None:
    config = parse(tmp_path, workload("one", 4), advanced=advanced or {})

    async def run() -> None:
        settings = ServerSettings(config=config, driver="fake", auth=auth or AuthConfig())
        async with running(create_app(settings)) as client:
            await scenario(client)

    asyncio.run(run())


def test_defaults_and_ranges() -> None:
    assert (AdvancedSettings().commit_guard, AdvancedSettings().commit_floor_bytes) == (True, GIB)
    assert set(AdvancedSettings.model_fields) == set(SETTINGS)
    assert set(AdvancedSettingsChange.model_fields) == set(SETTINGS)
    assert {n: s.default for n, s in SETTINGS.items()} == AdvancedSettings().model_dump()
    for bad in (
        {"commit_floor_bytes": -1},
        {"commit_floor_bytes": 2**40 + 1},
        {"commit_floor_bytes": 1.5},
        {"commit_guard": 1},
        {"colour": True},
    ):
        with pytest.raises(ValidationError):
            AdvancedSettingsChange.model_validate(bad)


def test_saved_changes_survive_and_null_goes_back(tmp_path: Path) -> None:
    configured = AdvancedSettings(commit_floor_bytes=2 * GIB)
    book = AdvancedBook(configured, tmp_path)
    book.change(AdvancedSettingsChange(commit_guard=False, commit_floor_bytes=0))
    again = AdvancedBook(configured, tmp_path)
    assert (again.current.commit_guard, again.current.commit_floor_bytes) == (False, 0)
    assert again.source("commit_guard") == "saved"
    again.change(AdvancedSettingsChange.model_validate({"commit_floor_bytes": None}))
    assert again.current.commit_floor_bytes == 2 * GIB
    assert again.source("commit_floor_bytes") == "config"


def test_a_damaged_file_is_left_out_as_a_whole(tmp_path: Path) -> None:
    (tmp_path / FILE_NAME).write_text(json.dumps({"commit_guard": False, "x": 1}))
    book = AdvancedBook(AdvancedSettings(), tmp_path)
    assert book.current == AdvancedSettings()
    assert book.problem is not None


def test_a_number_too_large_for_a_float_is_refused_and_does_not_stop_a_start(
    tmp_path: Path,
) -> None:
    (tmp_path / FILE_NAME).write_text(json.dumps({"commit_floor_bytes": 10**400}))
    book = AdvancedBook(AdvancedSettings(), tmp_path)
    assert book.current == AdvancedSettings()
    assert book.problem is not None
    for model, name in ((AdvancedSettings, "commit_floor_bytes"), (AutoSettings, "cooldown_s")):
        with pytest.raises(ValidationError, match="has to be a"):
            model.model_validate({name: 10**400})
    for value in (float("nan"), float("inf")):
        with pytest.raises(ValidationError, match="has to be a"):
            AutoSettings.model_validate({"cooldown_s": value})


def test_a_link_does_not_carry_the_settings() -> None:
    assert operation("GET", PATH) is None
    assert operation("POST", PATH) is None


def test_the_api_applies_a_change_at_once_and_after_a_restart(tmp_path: Path) -> None:
    async def change(c: AsgiClient) -> None:
        found = (await c.request("GET", PATH, token=READ)).data
        assert by_name(found)["commit_guard"]["value"] is True
        assert by_name(found)["commit_floor_bytes"]["unit"] == "bytes"
        assert (await c.request("POST", PATH, {"commit_guard": False}, token=READ)).status == 403
        bad = await c.request("POST", PATH, {"colour": 1}, token=MUTATE)
        assert bad.status == 422
        done = await c.request("POST", PATH, {"commit_floor_bytes": 0}, token=MUTATE)
        assert by_name(done.data)["commit_floor_bytes"]["value"] == 0

    async def restarted(c: AsgiClient) -> None:
        found = (await c.request("GET", PATH, token=READ)).data
        assert by_name(found)["commit_floor_bytes"]["source"] == "saved"
        status = (await c.request("GET", "/status", token=READ)).data
        assert "commit" not in status

    auth = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
    daemon(tmp_path, change, auth=auth)
    daemon(tmp_path, restarted, auth=auth)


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
        done = await call(c, "set_advanced_settings", {"commit_guard": False})
        assert by_name(done["structuredContent"])["commit_guard"]["value"] is False
        found = await call(c, "get_advanced_settings", {})
        assert found["structuredContent"] == (await c.request("GET", PATH)).data
        refused = await call(c, "set_advanced_settings", {"commit_floor_bytes": -1})
        assert refused["isError"]

    daemon(tmp_path, scenario)


def test_the_cli_takes_sizes_and_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str, Any]] = []

    def call(_: BallastClient, method: str, path: str, body: Any = None) -> Any:
        sent.append((method, path, body))
        row = {"name": "commit_guard", "value": True, "unit": "switch", "source": "saved"}
        size = {"name": "commit_floor_bytes", "value": GIB, "unit": "bytes", "source": "default"}
        rows = [row | {"minimum": False, "maximum": True}, size | {"minimum": 0, "maximum": GIB}]
        return {"settings": rows, "problem": None}

    monkeypatch.setattr(BallastClient, "call", call)

    def ballast(*args: str) -> tuple[int, str]:
        done = CliRunner().invoke(main, ["advanced", *args, "--url", "http://127.0.0.1:1"])
        return done.exit_code, done.output

    assert ballast("set", "commit_floor_bytes=2GiB", "commit_guard=off")[0] == 0
    assert sent[-1] == ("POST", PATH, {"commit_floor_bytes": 2 * GIB, "commit_guard": False})
    assert ballast("set", "commit_floor_bytes=0", "commit_guard=true")[0] == 0
    assert sent[-1][2] == {"commit_floor_bytes": 0, "commit_guard": True}
    for zero in ("0B", "0GiB"):
        assert ballast("set", f"commit_floor_bytes={zero}")[0] == 0
        assert sent[-1][2] == {"commit_floor_bytes": 0}
    code, shown = ballast("show")
    assert code == 0
    assert "commit_guard" in shown
    assert "1.00GiB" in shown
    assert ballast("set", "commit_guard=maybe")[0] == 2
    assert ballast("set", "colour=1")[0] == 2
    assert ballast("reset", "--all")[0] == 0
    assert sent[-1][2] == dict.fromkeys(SETTINGS)
    assert ballast("reset")[0] == 2


def test_status_and_plan_show_the_commit_limit_of_a_windows_like_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(c: AsgiClient) -> None:
        components = c.app.state.runtime.components
        assert components is not None
        read = components.sweeper.read

        def windows_like(*args: Any, **kwargs: Any) -> SweepReading:
            found: SweepReading = read(*args, **kwargs)
            return replace(found, commit=CommitReading(64 * GIB, 3 * GIB))

        monkeypatch.setattr(components.sweeper, "read", windows_like)
        plan = (await c.request("POST", "/plan", {"workload": "one"})).data
        assert plan["feasible"] is False
        assert plan["commit"]["required_bytes"] == 5 * GIB
        assert plan["commit"]["headroom_bytes"] == 3 * GIB
        status = (await c.request("GET", "/status")).data
        assert status["commit"]["admissible_bytes"] == 2 * GIB
        assert status["pools"][0]["admissible_bytes"] == 2 * GIB

    daemon(tmp_path, scenario)


def test_an_interval_of_either_section_survives_the_resolved_cgroup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hostos, "is_windows", lambda: True)
    monkeypatch.setattr(hostos, "is_macos", lambda: False)
    config = parse(tmp_path)
    daemon = config.daemon.model_copy(update={"cgroup_parent": AUTO_CGROUP_PARENT})
    config = config.model_copy(update={"daemon": daemon})
    resolved = resolve_config_cgroups(config, "process")
    assert resolved.daemon.cgroup_parent != AUTO_CGROUP_PARENT
    assert resolved.advanced_settings() == config.advanced_settings()
