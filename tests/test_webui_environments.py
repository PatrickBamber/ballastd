"""Several machines in one dashboard: tabs, the overview, and where a launch goes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.test_api import GIB
from tests.test_webui import NODE
from tests.test_webui_dashboard import controls, elements, keyed, profile, show, text, workload

pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

MAC = "a" * 64
PC = "b" * 64
HOSTILE = "<img src=x onerror=alert(1)>"


def machines(*, access: str = "control", mac_access: str = "control") -> list[dict[str, str]]:
    return [
        {"id": "local", "name": "Spark", "access": access},
        {"id": MAC, "name": "Mac", "access": mac_access},
    ]


def status(name: str, **more: Any) -> dict[str, Any]:
    pool = {
        "pool": "unified",
        "kind": "unified",
        "domains": ["host"],
        "capacity_bytes": 32 * GIB,
        "floor_bytes": 4 * GIB,
        "observed_available_bytes": 24 * GIB,
        "release_credit_bytes": 0,
        "debt_bytes": 0,
        "observed_headroom_bytes": 24 * GIB,
        "headroom_bytes": 24 * GIB,
        "admissible_bytes": 20 * GIB,
        "reserved_bytes": 0,
        "reservation_debt_bytes": 0,
    }
    return {
        "version": "0",
        "driver": "process",
        "host_os": "Test",
        "display_name": name,
        "pools": [pool],
        "workloads": [workload("db")],
        "leases": [],
        "reservations": [],
        "endings": [],
        "unverified": {},
        "inconsistent": None,
        "psi": {"thrashing": None},
        "last_sweep_age_s": 0,
        "last_sweep_error": None,
        "sweep_stale": False,
        **more,
    }


def fleet(*steps: Any, access: str = "control", **more: Any) -> dict[str, Any]:
    return {
        "environments": machines(access=access, mac_access=access),
        "peers": {MAC: {"status": status("Mac")}},
        "profiles": [{**profile("chat"), "placement_group": "chat"}],
        "steps": list(steps),
        **more,
    }


def candidate(environment: str, **more: Any) -> dict[str, Any]:
    return {
        "environment": environment,
        "workload": "chat",
        "placement_group": "chat",
        "reuse": False,
        "reuse_id": None,
        "limiting_pool": "unified",
        "headroom_bytes": 16 * GIB,
        "victims": [],
        "dependants": [],
        **more,
    }


def test_one_machine_shows_neither_tabs_nor_an_overview(tmp_path: Path) -> None:
    (page,) = show(tmp_path)["seen"]
    assert text(page["areas"]["environments"]) == ""
    assert text(page["areas"]["fleet"]) == ""
    assert "Memory" in text(page["areas"]["summary"])


def test_linked_machines_start_with_an_overview_and_a_tab_each(tmp_path: Path) -> None:
    (page,) = show(tmp_path, **fleet())["seen"]
    tabs = [text(tab) for tab in page["areas"]["environments"]["children"]]
    assert tabs == ["All", "Spark", "Mac"]
    rows = page["areas"]["fleet"]["children"]
    assert [row["attrs"]["data-health"] for row in rows] == ["live", "live"]
    assert "20.00 GiB" in text(rows[1])
    assert "db" in text(rows[1])
    assert text(page["areas"]["cards"]) == ""


def test_machines_with_the_same_name_can_be_told_apart(tmp_path: Path) -> None:
    same = [*machines(), {"id": PC, "name": "Mac", "access": "read"}]
    (page,) = show(tmp_path, **fleet(environments=same))["seen"]
    tabs = [text(tab) for tab in page["areas"]["environments"]["children"]]
    assert tabs == ["All", "Spark", "Mac \u00b7 aaaaaaaa", "Mac \u00b7 bbbbbbbb"]


def test_names_from_other_machines_are_text(tmp_path: Path) -> None:
    hostile = [machines()[0], {"id": MAC, "name": HOSTILE, "access": "read"}]
    (page,) = show(tmp_path, **fleet(environments=hostile))["seen"]
    assert not [e for e in elements(page, "environments", "fleet") if e["tag"] == "IMG"]
    assert HOSTILE in text(page["areas"]["fleet"])


def test_a_lost_machine_keeps_its_last_figures_and_says_so(tmp_path: Path) -> None:
    lost = ["peerBecomes", [MAC, {"offline": True}]]
    before, after = show(tmp_path, **fleet(lost))["seen"]
    spark, mac = after["areas"]["fleet"]["children"]
    assert spark["attrs"]["data-health"] == "live"
    assert mac["attrs"]["data-health"] == "warning"
    assert "Offline" in text(mac)
    assert "20.00 GiB" in text(mac)
    assert "Last seen" in text(mac)
    assert "Full control" not in text(mac)
    tab = after["areas"]["environments"]["children"][2]
    assert tab["attrs"]["data-health"] == "warning"
    assert before["areas"]["environments"]["children"][2]["attrs"]["data-health"] == "live"


def test_a_machine_that_never_answered_has_no_figures(tmp_path: Path) -> None:
    (page,) = show(tmp_path, **fleet(peers={MAC: {"offline": True}}))["seen"]
    mac = text(page["areas"]["fleet"]["children"][1])
    assert "Mac does not answer" in mac
    assert "GiB" not in mac


def test_a_tab_shows_and_changes_only_its_own_machine(tmp_path: Path) -> None:
    steps = [["select", MAC], ["press", "stop:db-1"], ["click", "confirm-ok"]]
    lease = {
        "lease_id": "lease-db-1",
        "workload_id": "db-1",
        "owner": "db-owner",
        "ttl_s": None,
        "idle_ttl_s": None,
        "expires_in_s": None,
    }
    peers = {MAC: {"status": status("Mac", leases=[lease])}}
    result = show(tmp_path, **fleet(*steps, peers=peers))
    _, opened, asked, _ = result["seen"]
    assert opened["machine"].startswith("Mac")
    assert text(keyed(opened, "machine", "cards")[0]) == "Mac"
    assert asked["dialog"]["title"].startswith("Mac \u00b7 ")
    (call,) = result["calls"]
    assert call["path"] == f"environments/{MAC}/leases/lease-db-1"


def test_controls_of_a_machine_that_stopped_answering_are_off(tmp_path: Path) -> None:
    steps = [["select", MAC], ["peerBecomes", [MAC, {"offline": True}]], ["press", "start:chat"]]
    result = show(tmp_path, **fleet(*steps))
    for page in result["seen"][2:]:
        assert controls(page)
        assert all("disabled" in e["attrs"] for e in controls(page))
        assert page["drain"]["disabled"]
        assert page["optimise"]["disabled"]
    assert result["calls"] == []


def test_a_read_only_link_says_where_control_comes_from(tmp_path: Path) -> None:
    peers = {MAC: {"status": status("Mac"), "about": {"access": "read", "driver": "process"}}}
    seen = show(tmp_path, **fleet(["select", MAC], peers=peers))["seen"]
    page = seen[-1]
    assert all("disabled" in e["attrs"] for e in controls(page))
    assert "approval on the target" in page["banner"]["text"]


PLACES = {
    "candidates": [
        candidate(MAC),
        candidate("local", victims=["db-1"], dependants=["app-1"], headroom_bytes=4 * GIB),
    ]
}
STARTED = {"workload_id": "chat-1", "evicted": []}


def test_a_launch_offers_places_and_starts_only_the_confirmed_one(tmp_path: Path) -> None:
    steps = [["select", "local"], ["press", "start:chat"], ["choose", 0], ["click", "confirm-ok"]]
    result = show(tmp_path, **fleet(*steps, replies=[[200, PLACES], [201, STARTED]]))
    _, _, offered, asked, done = result["seen"]
    first, second = offered["areas"]["choices"]["children"]
    assert offered["placing"]
    assert "Mac" in text(first)
    assert "Recommended \u00b7 Stops less" in text(first)
    assert "Nothing has to stop" in text(first)
    assert "50%" in text(first)
    assert "Recommended" not in text(second)
    assert "Stops db-1" in text(second)
    assert asked["dialog"]["title"] == "Mac \u00b7 Start chat?"
    assert "will be left on Mac." in asked["dialog"]["text"]
    assert [call["path"] for call in result["calls"]] == ["placement", f"environments/{MAC}/leases"]
    assert result["calls"][1]["body"] == {
        "workload": "chat",
        "owner": "web-ui",
        "approved_victims": [],
        "placement_group": "chat",
    }
    assert "Started chat-1 on Mac." in text(done["areas"]["notices"])


def test_a_place_that_stops_others_names_them_before_anything_happens(tmp_path: Path) -> None:
    steps = [["select", "local"], ["press", "start:chat"], ["choose", 1]]
    result = show(tmp_path, **fleet(*steps, replies=[[200, PLACES]]))
    dialog = result["seen"][-1]["dialog"]
    assert dialog["title"] == "Spark \u00b7 Start chat?"
    assert [(g["heading"], g["items"]) for g in dialog["groups"]] == [
        ("Will stop (1)", [["db-1"]]),
        ("Keeps running, but may stop working (1)", [["app-1"]]),
    ]
    assert [call["path"] for call in result["calls"]] == ["placement"]


@pytest.mark.parametrize("cancel", ["placement-cancel", "confirm-cancel"])
def test_nothing_starts_without_a_choice_and_a_confirmation(tmp_path: Path, cancel: str) -> None:
    steps: list[Any] = [["select", "local"], ["press", "start:chat"]]
    if cancel == "confirm-cancel":
        steps.append(["choose", 0])
    result = show(tmp_path, **fleet(*steps, ["click", cancel], replies=[[200, PLACES]]))
    assert [call["path"] for call in result["calls"]] == ["placement"]


def test_a_lost_answer_is_unknown_and_never_starts_a_second_copy(tmp_path: Path) -> None:
    steps = [["select", "local"], ["press", "start:chat"], ["choose", 0], ["click", "confirm-ok"]]
    lost = {"error": {"code": "peer_unavailable", "message": "gone", "details": []}}
    result = show(tmp_path, **fleet(*steps, replies=[[200, PLACES], [503, lost]]))
    assert "outcome unknown" in text(result["seen"][-1]["areas"]["notices"])
    assert len(result["calls"]) == 2


def test_a_running_copy_is_opened_instead_of_started(tmp_path: Path) -> None:
    running = {"candidates": [candidate(MAC, reuse=True, reuse_id="chat-9")]}
    steps = [["select", "local"], ["press", "start:chat"], ["choose", 0]]
    result = show(tmp_path, **fleet(*steps, replies=[[200, running]]))
    page = result["seen"][-1]
    assert page["dialog"]["action"] == "Open running workload"
    assert "Already running" in text(page["areas"]["choices"])
    assert [call["path"] for call in result["calls"]] == ["placement"]


def test_an_old_reading_is_not_shown_as_live(tmp_path: Path) -> None:
    old = {MAC: {"status": status("Mac", sweep_stale=True)}}
    (page,) = show(tmp_path, **fleet(peers=old))["seen"]
    mac = page["areas"]["fleet"]["children"][1]
    assert "Stale" in text(mac)
    assert mac["attrs"]["data-health"] == "warning"


@pytest.mark.parametrize(
    "broken",
    [
        None,
        {},
        {"pools": [None], "workloads": [], "reservations": []},
        {"pools": [], "workloads": [None], "reservations": []},
        {"pools": [], "workloads": [], "reservations": {}},
        {"pools": [], "workloads": [], "reservations": []},
    ],
)
def test_a_machine_that_answers_nonsense_stops_no_other_figures(
    tmp_path: Path, broken: Any
) -> None:
    peers = {MAC: {"status": broken}}
    result = show(tmp_path, **fleet(["select", MAC], ["select", "local"], peers=peers))
    overview, opened, back = result["seen"]
    assert result["polls"] == 1
    assert "20.00 GiB" not in text(overview["areas"]["fleet"]["children"][1])
    assert not opened["areas"]["cards"].get("children")
    assert text(keyed(back, "machine", "cards")[0]) == "Spark"
