"""How commands under ``ballast reserve`` give way: the settings, the priority and the wait."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from ballastd import cli, cpupriority, hostos, transientscope
from ballastd.api.auth import AuthConfig
from ballastd.autosettings import SettingsBook
from ballastd.client import BallastClient
from ballastd.config import DaemonConfig
from ballastd.cpupriority import cgroup_properties, command_prefix
from ballastd.jobsettings import FILE_NAME, JOB_SETTINGS, JobSettings, JobSettingsChange
from tests.asgi import AsgiClient
from tests.test_autosettings import by_name, daemon
from tests.test_clientconf import Stub, _reservation, stub
from tests.test_optimise import MUTATE, READ

__all__ = ["stub"]

PATH = "/jobs/settings"

NO_ROOM = (409, {"error": {"code": "insufficient_memory", "message": "no room", "details": None}})
MADE = (201, {"reservation": _reservation(), "evicted": []})


def reserve(stub: Stub, *options: str, command: tuple[str, ...] = ("true",)) -> Any:
    stub.routes[("DELETE", "/reservations/rsv-1")] = (200, _reservation())
    line = ["reserve", "1GiB", "--url", stub.url, "--no-scope", *options, "--", *command]
    return CliRunner().invoke(cli.main, line)


def settings_of(**values: Any) -> tuple[int, dict[str, Any]]:
    found = {**JobSettings().model_dump(), **values}
    return 200, {"settings": [{"name": k, "value": v} for k, v in found.items()], "problem": None}


def bodies(stub: Stub) -> list[Any]:
    return [each[3] for each in stub.seen if each[:2] == ("POST", "/reservations")]


def test_the_defaults_and_what_is_refused() -> None:
    assert JobSettings().model_dump() == {k: each.default for k, each in JOB_SETTINGS.items()}
    for wrong in ({"nice": 20}, {"cpu_weight": 0}, {"macos_background": 1}, {"cores": 2}):
        with pytest.raises(ValidationError):
            JobSettings.model_validate(wrong)
        with pytest.raises(ValidationError):
            JobSettingsChange.model_validate(wrong)
    assert "jobs" in DaemonConfig.model_fields


def test_a_change_is_kept_and_can_be_taken_back(tmp_path: Path) -> None:
    configured = JobSettings(nice=10)
    book = SettingsBook(configured, JobSettingsChange, tmp_path / FILE_NAME)
    book.change(JobSettingsChange(nice=5, may_stop_workloads=True))
    again = SettingsBook(configured, JobSettingsChange, tmp_path / FILE_NAME)
    assert (again.current.nice, again.current.may_stop_workloads) == (5, True)
    assert [again.source(n) for n in ("nice", "cpu_weight")] == ["saved", "default"]
    again.change(JobSettingsChange(nice=None, may_stop_workloads=None))
    assert (again.current, again.source("nice")) == (configured, "config")


def test_linux_gets_nice_and_a_weight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hostos, "is_macos", lambda: False)
    monkeypatch.setattr(hostos, "is_windows", lambda: False)
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    assert command_prefix(JobSettings()) == ("/usr/bin/nice", "-n", "19")
    assert command_prefix(JobSettings(nice=0)) == ()
    assert cgroup_properties(JobSettings()) == ("CPUWeight=35",)
    assert cgroup_properties(JobSettings(cpu_weight=100)) == ()


def test_a_mac_gets_the_background_too(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    policy = tmp_path / "taskpolicy"
    policy.touch()
    monkeypatch.setattr(cpupriority, "_TASKPOLICY", str(policy))
    monkeypatch.setattr(hostos, "is_macos", lambda: True)
    monkeypatch.setattr(hostos, "is_windows", lambda: False)
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    assert command_prefix(JobSettings(nice=10)) == (str(policy), "-b", "/usr/bin/nice", "-n", "10")
    milder = (str(policy), "-c", "utility", "/usr/bin/nice", "-n", "19")
    assert command_prefix(JobSettings(macos_background=False)) == milder
    assert command_prefix(JobSettings(macos_background=False, nice=0)) == ()


def test_a_weight_that_systemd_refuses_does_not_cost_the_scope() -> None:
    def runner(argv: list[str], **_: Any) -> Any:
        return type("Done", (), {"returncode": int("CPUWeight=35" in argv)})

    if not hostos.is_linux():
        pytest.skip("scopes are of Linux")
    prefix = transientscope.scope_prefix("u", properties=("CPUWeight=35",), runner=runner)
    assert prefix is not None
    assert "CPUWeight=35" not in prefix


@pytest.mark.skipif(sys.platform == "win32", reason="nice is of Linux and macOS")
@pytest.mark.parametrize(("options", "low"), [((), True), (("--priority", "normal"), False)])
def test_the_command_really_runs_with_that_priority(
    stub: Stub, tmp_path: Path, options: tuple[str, ...], low: bool
) -> None:
    out = tmp_path / "nice.txt"
    stub.routes[("GET", "/jobs/settings")] = settings_of(nice=7, macos_background=False)
    stub.routes[("POST", "/reservations")] = MADE
    code = "import os, sys; open(sys.argv[1], 'w').write(str(os.nice(0)))"
    done = reserve(stub, *options, command=(sys.executable, "-c", code, str(out)))
    assert done.exit_code == 0, done.output
    assert int(out.read_text()) == (min(19, os.nice(0) + 7) if low else os.nice(0))


def test_a_job_waits_until_its_memory_is_free_and_stops_nothing(
    stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "MEMORY_POLL_S", 0.01)
    answers = iter([NO_ROOM, NO_ROOM, MADE])
    call = BallastClient.call

    def answering(self: Any, method: str, path: str, *more: Any, **named: Any) -> Any:
        if (method, path) == ("POST", "/reservations"):
            stub.routes[(method, path)] = next(answers)
        return call(self, method, path, *more, **named)

    monkeypatch.setattr(BallastClient, "call", answering)
    done = reserve(stub)
    assert done.exit_code == 0, done.output
    assert [each["evict"] for each in bodies(stub)] == [False] * 3
    assert done.stderr.count("waits at most 600 s until 1.00GiB are free; stops nothing") == 1


def test_a_job_gives_up_in_the_end(stub: Stub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "MEMORY_POLL_S", 0.01)
    stub.routes[("POST", "/reservations")] = NO_ROOM
    done = reserve(stub, "--wait", "0.3")
    assert done.exit_code == cli.EXIT_REFUSED
    assert "no room" in done.stderr
    assert len(bodies(stub)) >= 2


@pytest.mark.parametrize(
    ("options", "values", "evict"),
    [
        (("--evict",), {}, True),
        (("--no-evict",), {"may_stop_workloads": True}, False),
        ((), {"may_stop_workloads": True, "memory_wait_s": 0.0}, True),
        ((), {"may_stop_workloads": True}, True),
        ((), {"memory_wait_s": 0.0}, False),
    ],
)
def test_who_names_it_decides_at_once(
    stub: Stub, options: tuple[str, ...], values: dict[str, Any], evict: bool
) -> None:
    stub.routes[("GET", "/jobs/settings")] = settings_of(**values)
    stub.routes[("POST", "/reservations")] = NO_ROOM
    assert reserve(stub, *options).exit_code == cli.EXIT_REFUSED
    assert [each["evict"] for each in bodies(stub)] == [evict]


@pytest.mark.parametrize(("status", "code"), [(401, cli.EXIT_AUTH), (500, cli.EXIT_UNAVAILABLE)])
def test_settings_that_cannot_be_read_are_not_guessed(stub: Stub, status: int, code: int) -> None:
    error = {"error": {"code": "no", "message": "not now", "details": None}}
    stub.routes[("GET", PATH)] = (status, error)
    assert reserve(stub).exit_code == code
    assert bodies(stub) == []


def test_the_api_keeps_changes_and_checks_who_asks(tmp_path: Path) -> None:
    async def first(c: AsgiClient) -> None:
        found = await c.request("GET", PATH, token=READ)
        assert {n: e["value"] for n, e in by_name(found.data).items()} == JobSettings().model_dump()
        assert (await c.request("POST", PATH, {"nice": 5}, token=READ)).status == 403
        for body in ({"nice": 20}, {"nice": 1.5}, {"other": 1}, {"macos_background": 1}):
            assert (await c.request("POST", PATH, body, token=MUTATE)).status == 422
        done = await c.request("POST", PATH, {"nice": 5, "cpu_weight": 20}, token=MUTATE)
        assert [by_name(done.data)[n]["value"] for n in ("nice", "cpu_weight")] == [5, 20]

    async def second(c: AsgiClient) -> None:
        found = by_name((await c.request("GET", PATH, token=READ)).data)
        assert (found["nice"]["value"], found["nice"]["source"]) == (5, "saved")
        back = await c.request("POST", PATH, {"nice": None}, token=MUTATE)
        assert by_name(back.data)["nice"]["value"] == 19
        assert by_name(back.data)["cpu_weight"]["value"] == 20

    auth = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
    daemon(tmp_path, first, auth=auth)
    daemon(tmp_path, second, auth=auth)


def test_agents_get_and_change_the_same(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            params = {"name": name, "arguments": arguments}
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
            result: dict[str, Any] = (await c.request("POST", "/mcp", body)).data["result"]
            return result

        done = await call("set_job_settings", {"may_stop_workloads": True})
        assert by_name(done["structuredContent"])["may_stop_workloads"]["value"] is True
        found = await call("get_job_settings", {})
        assert found["structuredContent"] == (await c.request("GET", PATH)).data
        refused = await call("set_job_settings", {"nice": 99})
        assert refused["isError"]
        assert "0 to 19" in json.dumps(refused)

    daemon(tmp_path, scenario)


def test_the_command_line_shows_and_changes_them(stub: Stub) -> None:
    view = {
        "label": "", "help": "", "unit": "switch", "source": "saved", "fallback": False,
        "default": False, "minimum": False, "maximum": True,
        "name": "may_stop_workloads", "value": True,
    }  # fmt: skip
    stub.routes[("POST", "/jobs/settings")] = (200, {"settings": [view], "problem": None})
    line = ["jobs", "set", "may_stop_workloads=on", "nice=5", "--url", stub.url]
    done = CliRunner().invoke(cli.main, line)
    assert done.exit_code == 0, done.output
    assert "may_stop_workloads" in done.output
    assert "on  on or off, changed here" in done.output
    assert stub.seen[-1][3] == {"may_stop_workloads": True, "nice": 5}
    wrong = CliRunner().invoke(cli.main, ["jobs", "set", "nice=50", "--url", stub.url, "--json"])
    assert wrong.exit_code == cli.EXIT_INVALID
    assert "0 to 19" in json.loads(wrong.stdout)["error"]["message"]
