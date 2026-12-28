"""Every advanced setting is on every surface: configuration, API, CLI, MCP and GUI.

A setting, a group of settings or a tool that is new on one surface fails here until the others
have it as well, with the same defaults, the same range and the same answer to a value.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, get_args

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ballastd import advancedsettings, autosettings, ownership
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.autosettings import Book, Setting
from ballastd.cli import EXIT_INVALID, main
from ballastd.client import BallastClient
from ballastd.config import DaemonConfig
from ballastd.guard.settings import GuardSettingsChange
from ballastd.mcp.server import TOOLS
from ballastd.strict import StrictModel
from tests.test_api import make_config
from tests.test_webui import NODE, SCRIPTS, web_text
from tests.test_webui_dashboard import elements, show


@dataclass(frozen=True)
class Family:
    section: str
    change: type[StrictModel]
    rules: Mapping[str, Setting] | None
    """The ranges, or ``None`` if the values are switches and lists of names."""
    path: str
    cli: str
    tool: str
    area: str
    attribute: str
    script: str
    steps: tuple[Any, ...]
    given: str

    @property
    def configured(self) -> type[StrictModel]:
        model = DaemonConfig.model_fields[self.section].annotation
        assert isinstance(model, type)
        assert issubclass(model, StrictModel)
        return model


OPEN_SETTINGS = ["click", "about-open"]
FAMILIES = (
    Family(
        "auto_optimise",
        autosettings.AutoSettingsChange,
        autosettings.SETTINGS,
        "/optimise/settings",
        "auto",
        "set_auto_optimise_settings",
        "auto-tuning",
        "data-tune",
        "tuning.js",
        (["advanced"],),
        "tuning",
    ),
    Family(
        "ownership",
        ownership.OwnershipChange,
        None,
        "/ownership",
        "ownership",
        "set_ownership_settings",
        "owner-settings",
        "data-own",
        "ownership.js",
        (["owners"],),
        "ownership",
    ),
    Family(
        "advanced",
        advancedsettings.AdvancedSettingsChange,
        advancedsettings.SETTINGS,
        "/settings/advanced",
        "advanced",
        "set_advanced_settings",
        "advanced-settings",
        "data-adv",
        "advanced.js",
        (OPEN_SETTINGS,),
        "advanced",
    ),
)
every_family = pytest.mark.parametrize("family", FAMILIES, ids=[each.section for each in FAMILIES])
with_node = pytest.mark.skipif(NODE is None, reason="needs Node.js")


def subclasses(kind: type[Book[Any, Any]]) -> Iterator[type[Book[Any, Any]]]:
    for each in kind.__subclasses__():
        yield each
        yield from subclasses(each)


def values(family: Family) -> list[tuple[str, Any]]:
    """Of each setting: its limits, and just outside of them."""
    if family.rules is None:
        found: list[tuple[str, Any]] = []
        for name, value in family.configured().model_dump(mode="json").items():
            if isinstance(value, list):
                found += [
                    (name, each)
                    for each in (
                        [],
                        ["A"] * 16,
                        ["A"] * 17,
                        ["1A"],
                        ["A-B"],
                        ["MY_API_KEY"],
                        ["A" * 128],
                        ["A" * 129],
                        ["X_TOKEN"],
                        ["KEYBOARD"],
                    )
                ]
            else:
                found += [(name, True), (name, False)]
        return found
    found = []
    for name, rule in family.rules.items():
        if rule.unit == "switch":
            found += [(name, True), (name, False)]
            continue
        if rule.unit == "choice":
            found += [(name, each) for each in (*rule.choices, "", "nobody", "FIFO")]
            continue
        if rule.unit == "folder":
            inside = str(Path.cwd().resolve())
            wrong = (
                "here",
                "~",
                "//host/share",
                "\\\\host\\share",
                inside + "\n",
                "~/" + "x" * 1023,
            )
            found += [(name, each) for each in ("", "~/x", "~/" + "x" * 1022, inside, *wrong)]
            continue
        beyond = 2**30 if rule.unit == "bytes" else 1
        found += [
            (name, each)
            for each in (rule.low, rule.high, rule.default, rule.low - beyond, rule.high + beyond)
        ]
        if rule.unit == "count":
            found.append((name, rule.low + 0.5))
    return found


def scale(rule: Setting) -> int:
    """What the page divides a size by: small ones are shown in MiB."""
    if rule.unit != "bytes":
        return 1
    return 2**20 if isinstance(rule.default, int) and 0 < rule.default < 2**30 else 2**30


def accepts(model: type[StrictModel], name: str, value: Any) -> bool:
    try:
        model.model_validate_json(json.dumps({name: value}))
    except ValidationError:
        return False
    return True


def answer(tmp_path: Path, family: Family) -> dict[str, Any]:
    settings = ServerSettings(config=make_config(tmp_path), driver="fake")
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        reply: dict[str, Any] = client.get(family.path).json()
    return reply


def told(reply: dict[str, Any]) -> dict[str, Any]:
    found = reply["settings"]
    return found if isinstance(found, dict) else {each["name"]: each["value"] for each in found}


def test_every_group_of_settings_is_checked_here() -> None:
    """A new book, section or MCP tool has to be added to ``FAMILIES``, and so to the GUI.

    ``[guard]`` is in the configuration, the API and ``ballast-guard`` so far; its group in
    ``ballast``, its MCP tool and its GUI are still to come (decision 0024)."""
    import_module("ballastd.api.runtime")
    books = {
        each.change_model for each in subclasses(Book) if each.__module__.startswith("ballastd")
    }
    assert books == {family.change for family in FAMILIES} | {GuardSettingsChange}
    tools = {t.name for t in TOOLS if t.name.startswith("set_") and t.name.endswith("_settings")}
    assert tools == {family.tool for family in FAMILIES}
    groups = {
        name
        for name, command in main.commands.items()
        if {"show", "set", "reset"} <= set(getattr(command, "commands", {}))
    }
    assert groups == {family.cli for family in FAMILIES}


@every_family
def test_the_same_names_and_defaults_everywhere(tmp_path: Path, family: Family) -> None:
    defaults = family.configured().model_dump(mode="json")
    assert set(family.change.model_fields) == set(defaults)
    (tool,) = [t for t in TOOLS if t.name == family.tool]
    assert set(tool.describe()["inputSchema"]["properties"]) == set(defaults)
    shown = dict(defaults)
    if "sweep_interval_s" in shown:
        shown["sweep_interval_s"] = make_config(tmp_path).daemon.sweep_interval_s
    assert told(answer(tmp_path, family)) == shown
    if family.rules is not None:
        assert {name: rule.default for name, rule in family.rules.items()} == defaults


@every_family
def test_the_command_line_reaches_every_setting(
    monkeypatch: pytest.MonkeyPatch, family: Family
) -> None:
    sent: list[tuple[str, str, Any]] = []

    def call(self: BallastClient, method: str, path: str, body: Any = None, **_: Any) -> Any:
        sent.append((method, path, body))
        return {"settings": {} if family.rules is None else [], "problem": None, "mode": "off"}

    monkeypatch.setattr(BallastClient, "call", call)
    local = ["--url", "http://127.0.0.1:1"]
    done = CliRunner().invoke(main, [family.cli, "reset", "--all", *local])
    assert done.exit_code == 0, done.output
    names = family.configured.model_fields
    assert sent == [("POST", family.path, dict.fromkeys(names))]
    for name, value in values(family):
        sent.clear()
        text = ",".join(value) if isinstance(value, list) else json.dumps(value)
        text = value if isinstance(value, str) else text
        done = CliRunner().invoke(main, [family.cli, "set", f"{name}={text}", *local])
        if accepts(family.change, name, value):
            assert done.exit_code == 0, (name, value, done.output)
            assert sent == [("POST", family.path, {name: value})]
        else:
            assert (done.exit_code, sent) == (EXIT_INVALID, []), (name, value, done.output)


@every_family
def test_file_api_and_mcp_accept_the_same_values(tmp_path: Path, family: Family) -> None:
    settings = ServerSettings(config=make_config(tmp_path), driver="fake")
    with TestClient(create_app(settings), base_url="http://127.0.0.1") as client:
        for name, value in values(family):
            wanted = accepts(family.configured, name, value)
            case = (name, value)
            assert accepts(family.change, name, value) is wanted, case
            assert (client.post(family.path, json={name: value}).status_code == 200) is wanted, case
            call = {"name": family.tool, "arguments": {name: value}}
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
            reply = client.post("/mcp", json=message).json()
            refused = "error" in reply or reply["result"].get("isError", False)
            assert refused is not wanted, case


@with_node
@every_family
def test_the_page_shows_every_setting_with_its_value(tmp_path: Path, family: Family) -> None:
    reply = answer(tmp_path, family)
    status = {
        "auto_optimise": "off",
        "auto_settings": autosettings.AutoSettings().model_dump(),
        "reservation_coverage": {"active": 0, "identified": 0, "measured": 0},
    }
    result = show(
        tmp_path,
        about={"access": "control"},
        status=status,
        steps=list(family.steps),
        **{family.given: reply},
    )
    page = result["seen"][-1]
    inputs = {
        each["attrs"][family.attribute]: each["attrs"]
        for each in elements(page, family.area)
        if family.attribute in each["attrs"]
    }
    assert set(inputs) == set(family.configured.model_fields)
    chosen = [
        each["attrs"]["value"]
        for each in elements(page, family.area)
        if "selected" in each["attrs"]
    ]
    texts = {name: value for name, value in told(reply).items() if isinstance(value, str)}
    folders = {n for n in texts if family.rules and family.rules[n].unit == "folder"}
    assert chosen == [value for name, value in texts.items() if name not in folders]
    assert all(inputs[name].get("value", "") == texts[name] for name in folders)
    for name, value in told(reply).items():
        attrs = inputs[name]
        if isinstance(value, bool):
            assert ("checked" in attrs) is value
        elif isinstance(value, list):
            assert attrs["value"] == ", ".join(value)
        elif not isinstance(value, str):
            assert family.rules is not None
            rule = family.rules[name]
            unit = scale(rule)
            shown = [float(attrs[key]) * unit for key in ("value", "min", "max")]
            assert shown == [value, rule.low, rule.high]


_CHECK = """
import {{ readFileSync }} from "node:fs";
import {{ problemOf }} from {script};
const cases = JSON.parse(readFileSync(process.argv[2], "utf-8"));
console.log(JSON.stringify(cases.map(([setting, value]) =>
  problemOf(...(setting ? [setting, value] : [value])) === null)));
"""


@with_node
@every_family
def test_the_page_refuses_what_the_daemon_refuses(tmp_path: Path, family: Family) -> None:
    assert NODE is not None
    for name in SCRIPTS:
        (tmp_path / name).write_text(web_text(name), "utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', "utf-8")
    script = tmp_path / "check.js"
    script.write_text(_CHECK.format(script=json.dumps(f"./{family.script}")), "utf-8")
    found = values(family)
    cases = []
    for name, value in found:
        rule = None if family.rules is None else family.rules[name]
        given = value
        if rule is not None and rule.unit not in ("switch", "choice", "folder"):
            given = str(value / scale(rule))
        setting = rule and {
            "name": name,
            "unit": rule.unit,
            "value": rule.default,
            "default": rule.default,
            "minimum": rule.low,
            "maximum": rule.high,
            "choices": rule.choices,
        }
        cases.append([setting, given])
    given_file = tmp_path / "cases.json"
    given_file.write_text(json.dumps(cases), "utf-8")
    done = subprocess.run(  # noqa: S603
        [NODE, str(script), str(given_file)],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    wanted = [accepts(family.change, name, value) for name, value in found]
    assert list(zip(found, json.loads(done.stdout), strict=True)) == list(
        zip(found, wanted, strict=True)
    )


def test_every_unit_is_one_that_the_page_can_draw() -> None:
    every = set(get_args(autosettings.Unit))
    drawn = {"tuning.js": every - {"switch", "bytes", "choice", "folder"}, "advanced.js": every}
    for family in FAMILIES:
        if family.rules is not None:
            assert {rule.unit for rule in family.rules.values()} <= drawn[family.script]
