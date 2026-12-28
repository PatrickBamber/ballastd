"""The introduction that a new browser sees once."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.test_webui import NODE
from tests.test_webui_dashboard import elements, show, text
from tests.test_webui_machines import OPEN_SETTINGS, links, offered, words

pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

NEXT = ["click", "tour-next"]
BACK = ["click", "tour-back"]
SKIP = ["click", "tour-skip"]
OPEN = ["click", "tour-open"]


def titles(result: dict[str, Any]) -> list[str]:
    return [page["tour"]["title"] for page in result["seen"]]


def test_a_new_browser_is_shown_around_once(tmp_path: Path) -> None:
    result = show(tmp_path, firstVisit=True, links=links(), steps=[NEXT] * 5)
    pages = result["seen"]
    assert [page["tour"]["open"] for page in pages] == [True] * 5 + [False]
    assert [page["tour"]["count"] for page in pages[:5]] == [f"{n} of 5" for n in range(1, 6)]
    assert len(set(titles(result)[:5])) == 5
    told = " ".join(words(page, "tour-body") for page in pages[:5])
    for subject in ("starts something only if it fits", "workload", "reservation", "Optimise",
                    "recommends where to start", "Open dashboard"):  # fmt: skip
        assert subject in told
    for page in pages[:5]:
        (picture,) = [e for e in elements(page, "tour-body") if "data-scene" in e["attrs"]]
        assert picture["attrs"]["aria-label"]
    assert not pages[4]["tour"]["skip"]


def test_it_does_not_come_back_by_itself_but_opens_from_settings(tmp_path: Path) -> None:
    result = show(tmp_path, links=links(), steps=[OPEN_SETTINGS, OPEN, NEXT, BACK, SKIP])
    before, _, opened, _, back, skipped = result["seen"]
    assert not before["tour"]["open"]
    assert opened["tour"]["open"]
    assert opened["tour"]["title"] == back["tour"]["title"]
    assert not skipped["tour"]["open"]


def test_the_first_machine_can_be_added_from_it(tmp_path: Path) -> None:
    steps = [NEXT] * 3 + [["machine", ["tour-body", "add"]]]
    result = show(tmp_path, firstVisit=True, links=links(), steps=steps)
    connect, added = result["seen"][-2:]
    assert [action for action, _ in offered(connect, "tour-body")] == ["add", "share"]
    assert added["pairing"]["open"]
    assert added["pairing"]["title"] == "Add a machine"
    assert added["tour"]["title"] == connect["tour"]["title"]


@pytest.mark.parametrize("given", [{"enabled": False, "reason": "unavailable"}, None])
def test_it_offers_no_link_where_there_can_be_none(tmp_path: Path, given: Any) -> None:
    result = show(tmp_path, firstVisit=True, links=given, steps=[NEXT] * 3)
    page = result["seen"][-1]
    assert offered(page, "tour-body") == []
    assert "not available" in text(page["areas"]["tour-body"])
