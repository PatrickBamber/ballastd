"""The first steps on the dashboard, the commit limit in the settings, and who built it."""

from __future__ import annotations

import re
import tomllib
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from ballastd.advancedsettings import SETTINGS
from ballastd.config import DaemonConfig
from tests.test_api import make_config
from tests.test_webui import NODE, web_text
from tests.test_webui_dashboard import GIB, elements, keyed, show, text

with_node = pytest.mark.skipif(NODE is None, reason="needs Node.js")
OPEN_SETTINGS = ["click", "about-open"]
AREA = "advanced-settings"


def settings(**changed: Any) -> dict[str, Any]:
    rows = [
        {
            "name": name,
            "label": each.label,
            "help": each.help,
            "unit": each.unit,
            "value": changed.get(name, each.default),
            "source": "saved" if name in changed else "default",
            "fallback": each.default,
            "default": each.default,
            "minimum": each.low,
            "maximum": each.high,
            "choices": list(each.choices),
        }
        for name, each in SETTINGS.items()
    ]
    return {"problem": None, "settings": rows}


def opened(tmp_path: Path, *steps: Any, access: str = "control", **more: Any) -> Any:
    given = {"about": {"access": access}, "advanced": settings(), **more}
    return show(tmp_path, steps=[OPEN_SETTINGS, *steps], **given)


@with_node
def test_a_new_user_sees_the_first_steps_and_others_do_not(tmp_path: Path) -> None:
    empty: dict[str, Any] = {"workloads": [], "leases": [], "reservations": []}
    new = show(tmp_path, profiles=[], status=empty)["seen"][0]
    said = text(new["areas"]["start"])
    for part in ("ballastd is running", "Add your first model", "ballast mcp config"):
        assert part in said
    states = [
        e["attrs"]["data-state"] for e in elements(new, "start") if "data-state" in e["attrs"]
    ]
    assert states == ["done", "done", "now", "now"]
    known = show(tmp_path, status=empty)["seen"][0]
    assert known["areas"]["start"]["children"] == []


def test_the_example_of_the_first_steps_is_a_valid_workload(tmp_path: Path) -> None:
    found = re.search(r"EXAMPLE = `(.*?)`;", web_text("start.js"), re.DOTALL)
    assert found is not None
    config = make_config(tmp_path).model_dump(mode="json", exclude_unset=True)
    (example,) = tomllib.loads(found.group(1))["workloads"]
    config["workloads"].append(example)
    assert DaemonConfig.model_validate(config).workloads[-1].name == "my-model"


@with_node
def test_a_change_is_sent_in_bytes_and_only_that_one(tmp_path: Path) -> None:
    result = opened(
        tmp_path,
        ["adjust", ["commit_floor_bytes", "2.5"]],
        ["adjust", ["commit_guard", False]],
        ["adjust", ["commit_guard", True]],
        ["adjusted", "save"],
        replies=[[200, settings(commit_floor_bytes=5 * GIB // 2)]],
    )
    assert [(c["path"], c["body"]) for c in result["calls"]] == [
        ("settings/advanced", {"commit_floor_bytes": 5 * GIB // 2})
    ]
    before, after = (text(page["areas"][AREA]) for page in result["seen"][-2:])
    assert "Save 1 change" in before
    assert "Back to 1 GiB" in after
    assert "Not saved" not in after


@with_node
def test_an_order_is_chosen_from_the_list_and_can_be_taken_back(tmp_path: Path) -> None:
    result = opened(
        tmp_path,
        ["adjust", ["queue_policy", "fifo"]],
        ["adjust", ["queue_policy", "first_fit"]],
        ["adjust", ["queue_policy", "deadline"]],
        ["adjusted", "save"],
        replies=[[200, settings(queue_policy="deadline")]],
    )
    assert [call["body"] for call in result["calls"]] == [{"queue_policy": "deadline"}]
    pages = [text(page["areas"][AREA]) for page in result["seen"]]
    assert ["Not saved" in page for page in pages[-5:]] == [False, True, False, True, False]
    assert "Back to first_fit" in pages[-1]


@with_node
@pytest.mark.parametrize("value", ["", "-1", "1025", "x"])
def test_a_value_that_is_not_allowed_cannot_be_saved(tmp_path: Path, value: str) -> None:
    steps = (["adjust", ["commit_floor_bytes", value]], ["adjusted", "save"])
    result = opened(tmp_path, *steps)
    page = result["seen"][2]
    assert "Use a number from 0 to 1024 GiB." in text(page["areas"][AREA])
    assert "disabled" in keyed(page, "save", AREA)[0]["attrs"]
    assert result["calls"] == []


@with_node
def test_every_number_of_bytes_can_be_changed_to_a_near_one(tmp_path: Path) -> None:
    steps = (["adjust", ["commit_floor_bytes", "0"]], ["adjusted", "save"])
    given, reply = settings(commit_floor_bytes=1), [[200, settings(commit_floor_bytes=0)]]
    result = opened(tmp_path, *steps, advanced=given, replies=reply)
    assert "Not saved" not in text(result["seen"][1]["areas"][AREA])
    assert [call["body"] for call in result["calls"]] == [{"commit_floor_bytes": 0}]


@with_node
def test_a_read_token_sees_the_limit_but_changes_nothing(tmp_path: Path) -> None:
    commit = {
        "limit_bytes": 100 * GIB,
        "available_bytes": 40 * GIB,
        "debt_bytes": 0,
        "reservation_debt_bytes": 0,
        "headroom_bytes": 40 * GIB,
        "floor_bytes": GIB,
        "admissible_bytes": 39 * GIB,
        "enforced": True,
    }
    result = opened(tmp_path, ["adjusted", "save"], access="read", status={"commit": commit})
    page = result["seen"][1]
    assert "In use 60.00 GiB" in text(page["areas"][AREA])
    fills = [e["attrs"]["data-fill"] for e in elements(page, AREA) if "data-fill" in e["attrs"]]
    assert [float(each) for each in fills] == [60, 1]
    for element in elements(page, AREA):
        if element["tag"] in ("INPUT", "SELECT", "BUTTON"):
            assert "disabled" in element["attrs"]
    assert result["calls"] == []
    other = opened(tmp_path)["seen"][-1]
    assert "Only Windows has a commit limit" in text(other["areas"][AREA])


def test_the_name_of_the_builder_is_in_the_about_panel_only() -> None:
    page = web_text("index.html")
    start, name = page.index('aria-labelledby="about-title"'), "Built by Patrick Bamber"
    end = page.index("</section>", start)
    assert page.count(name) == 1
    assert start < page.index(name) < end
    package = files("ballastd")
    sources = [*package.joinpath("web").iterdir(), *package.joinpath("tray").iterdir()]
    sources += [package.joinpath("cli.py")]
    for source in sources:
        if source.name.endswith((".js", ".css", ".py")):
            assert "Patrick Bamber" not in source.read_text("utf-8"), source.name
