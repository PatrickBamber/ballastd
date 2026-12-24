"""Several machines in one dashboard: tabs, the overview, and where a launch goes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.test_api import GIB
from tests.test_webui import NODE, SCRIPTS, web_text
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
    assert "Room for new work" in text(page["areas"]["summary"])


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
        "owner": "web-ui.spark",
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


HERE = "c" * 64


def member(identifier: str, name: str, **more: Any) -> dict[str, Any]:
    return {
        "id": identifier,
        "name": name,
        "access": "control",
        "fingerprint": HERE if identifier == "local" else identifier,
        "direction": "self" if identifier == "local" else "both",
        "state": "online",
        "reason": None,
        "last_ok_s": None,
        "routes": [],
        "preference": "normal",
        **more,
    }


def route(kind: str, state: str, ms: float | None = None) -> dict[str, Any]:
    return {"kind": kind, "state": state, "latency_ms": ms, "address": "192.0.2.9:7435"}


def mapped(*steps: Any, mac: dict[str, Any] | None = None, **more: Any) -> dict[str, Any]:
    routes = [route("tailscale", "in_use", 18.4), route("lan", "standby")]
    given: dict[str, Any] = {
        "environments": [
            member("local", "Spark"),
            member(MAC, "Mac", preference="prefer", routes=routes, **(mac or {})),
        ],
        "inbound": [],
        "view": None,
    }
    given.update(more)
    return fleet(*steps, **given)


def hit(area: str, **wanted: str) -> list[Any]:
    return ["hit", [area, {name.replace("_", "-"): value for name, value in wanted.items()}]]


def nodes(page: dict[str, Any]) -> dict[str, str]:
    return {
        e["attrs"]["data-node"]: e["attrs"]["aria-label"]
        for e in elements(page, "fleet-map")
        if "data-node" in e["attrs"]
    }


def having(page: dict[str, Any], area: str, attribute: str) -> list[dict[str, Any]]:
    return [e for e in elements(page, area) if attribute in e["attrs"]]


def calls(result: dict[str, Any]) -> list[tuple[str, str, Any]]:
    return [(c["method"], c["path"], c["body"]) for c in result["calls"]]


@pytest.mark.parametrize(
    "width", [304, 360, 640, 699, 700, 759, 760, 799, 800, 840, 884, 959, 960, 988, 1040, 1360]
)
def test_the_map_places_up_to_twelve_machines_without_overlap(tmp_path: Path, width: int) -> None:
    assert NODE is not None
    (tmp_path / "package.json").write_text('{"type": "module"}', "utf-8")
    for name in SCRIPTS:
        (tmp_path / name).write_text(web_text(name), "utf-8")
    script = (
        f"import {{ layout }} from {json.dumps((tmp_path / 'map.js').as_uri())};"
        "const found = [...Array(13).keys()].map((count) => "
        f"[layout(count, {width}), layout(count, {width})]);"
        "process.stdout.write(JSON.stringify(found));"
    )
    done = subprocess.run(  # noqa: S603
        [NODE, "--input-type=module", "-e", script],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    for count, (found, again) in enumerate(json.loads(done.stdout)):
        assert found == again
        boxes = [found["centre"], *found["nodes"]]
        assert len(boxes) == count + 1
        for number, one in enumerate(boxes):
            assert 0 <= one["x"] <= found["width"] - one["w"], (count, one)
            assert 0 <= one["y"] <= found["height"] - one["h"], (count, one)
            for other in boxes[number + 1 :]:
                assert (
                    one["x"] + one["w"] <= other["x"]
                    or other["x"] + other["w"] <= one["x"]
                    or one["y"] + one["h"] <= other["y"]
                    or other["y"] + other["h"] <= one["y"]
                ), (count, one, other)


def test_the_map_comes_first_and_says_direction_and_state(tmp_path: Path) -> None:
    (page,) = show(tmp_path, **mapped())["seen"]
    said = nodes(page)
    assert said["local"].startswith("Spark, this device. Online")
    assert "Mac. Online. You see it, and it sees you" in said[MAC]
    assert "Tailscale in use 18 ms" in said[MAC]
    assert text(page["areas"]["fleet"]) == ""
    (link,) = having(page, "fleet-map", "data-direction")[-1:]
    assert link["attrs"]["data-direction"] == "both"


def test_the_chosen_view_is_kept_for_the_session_only(tmp_path: Path) -> None:
    before, after = show(tmp_path, **mapped(hit("fleet-bar", data_view="list")))["seen"]
    assert "ballastd.view" not in before["stored"]
    assert after["stored"]["ballastd.view"] == "list"
    assert after["kept"] == ["ballastd.introduced"]
    assert "Mac" in text(after["areas"]["fleet"])
    assert nodes(after) == {}


def test_finding_a_machine_marks_the_map_and_filters_the_list(tmp_path: Path) -> None:
    typed = ["type", ["fleet-bar", {"data-find": ""}, "mac"]]
    _, found, listed = show(tmp_path, **mapped(typed, hit("fleet-bar", data_view="list")))["seen"]
    marks = {
        e["attrs"]["data-key"]: e["attrs"]["data-match"]
        for e in having(found, "fleet-map", "data-match")
        if e["tag"] == "LI"
    }
    assert marks == {"node:local": "no", f"node:{MAC}": "yes"}
    assert "1 of 2" in text(found["areas"]["fleet-bar"])
    assert [row["attrs"]["data-card"] for row in having(listed, "fleet", "data-card")] == [MAC]


def test_a_machine_on_the_map_opens_its_details_and_escape_closes_them(tmp_path: Path) -> None:
    opened = hit("fleet-map", data_node=MAC)
    closed = ["key", ["machine-panel", {"data-name": ""}, "Escape"]]
    _, panel, gone = show(tmp_path, **mapped(opened, closed))["seen"]
    said = text(panel["areas"]["machine-panel"])
    for part in ("Mac", "Tailscale", "in use", "18 ms", "standby", "192.0.2.9:7435", "db"):
        assert part in said
    assert "Unlink" in said
    pressed = {
        e["attrs"]["data-value"]: e["attrs"]["aria-pressed"]
        for e in having(panel, "machine-panel", "data-value")
    }
    assert pressed == {"prefer": "true", "normal": "false", "less": "false", "manual": "false"}
    assert panel["sheet"] is False
    assert text(gone["areas"]["machine-panel"]) == ""
    assert gone["focused"] == MAC


def test_on_a_narrow_screen_the_details_are_a_sheet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PHONE", "1")
    _, panel = show(tmp_path, **mapped(hit("fleet-map", data_node=MAC)))["seen"]
    assert panel["sheet"] is True
    assert "Tailscale" in text(panel["areas"]["sheet-body"])
    assert text(panel["areas"]["machine-panel"]) == ""


def test_arrow_keys_move_between_machines(tmp_path: Path) -> None:
    right = ["key", ["fleet-map", {"data-node": "local"}, "ArrowRight"]]
    result = show(tmp_path, **mapped(right))["seen"][-1]
    if result["focused"] is None:
        down = ["key", ["fleet-map", {"data-node": "local"}, "ArrowDown"]]
        result = show(tmp_path, **mapped(down))["seen"][-1]
    assert result["focused"] == MAC


def test_a_preference_is_sent_to_this_machine(tmp_path: Path) -> None:
    result = show(
        tmp_path,
        **mapped(
            hit("fleet-map", data_node=MAC),
            hit("machine-panel", data_machine="prefer", data_value="manual"),
            links={"enabled": True, "name": "Spark", "targets": [], "dashboards": []},
        ),
    )
    assert calls(result) == [
        ("POST", "links/preferences", {"machine": MAC, "preference": "manual"})
    ]


def test_one_that_only_sees_this_machine_is_shown_and_can_be_seen_too(tmp_path: Path) -> None:
    watcher = {"fingerprint": "d" * 64, "name": "Laptop", "access": "read", "seen_s": 4}
    given = mapped(
        hit("fleet-map", data_node="d" * 64),
        hit("fleet-map", data_machine="see-too"),
        inbound=[watcher],
        links={"enabled": True, "name": "Spark", "targets": [], "dashboards": []},
    )
    result = show(tmp_path, **given)
    first, panel, asked = result["seen"]
    assert "It sees this device. You do not see it" in nodes(first)["d" * 64]
    assert "Watching now" in nodes(first)["d" * 64]
    assert "Revoke its access" in text(panel["areas"]["machine-panel"])
    assert "View only" in text(panel["areas"]["machine-panel"])
    assert asked["pairing"] == {"open": True, "title": "See Laptop too"}
    assert calls(result) == []


def test_a_machine_that_does_not_answer_has_a_broken_link(tmp_path: Path) -> None:
    lost = {"state": "offline", "reason": "not_running"}
    (page,) = show(tmp_path, **mapped(mac=lost, peers={MAC: {"reason": "not_running"}}))["seen"]
    assert "Mac. Not running" in nodes(page)[MAC]
    states = [
        e["attrs"]["data-state"]
        for e in having(page, "fleet-map", "data-direction")
        if e["tag"] != "LI"
    ]
    assert states == ["offline"]


def test_an_older_daemon_still_gets_a_map(tmp_path: Path) -> None:
    (page,) = show(tmp_path, **fleet(view=None))["seen"]
    said = nodes(page)[MAC]
    assert "Mac. Online. You see it. It does not see you" in said
    assert "in use" not in said


def test_names_on_the_map_are_text(tmp_path: Path) -> None:
    watcher = {"fingerprint": "d" * 64, "name": HOSTILE, "access": "read", "seen_s": None}
    given = mapped(hit("fleet-map", data_node=MAC), inbound=[watcher])
    given["environments"][1]["name"] = HOSTILE
    _, page = show(tmp_path, **given)["seen"]
    areas = ("fleet-map", "machine-panel", "environments")
    assert not [e for e in elements(page, *areas) if e["tag"] == "IMG"]
    assert HOSTILE in text(page["areas"]["fleet-map"])
    assert HOSTILE in text(page["areas"]["machine-panel"])


def test_a_click_anywhere_on_a_card_opens_the_machine(tmp_path: Path) -> None:
    card = hit("fleet", data_card=MAC)
    result = show(tmp_path, **fleet(["selectText", "db"], card, ["selectText", ""], card))["seen"]
    selected = [text(page["areas"]["fleet"]) != "" for page in result]
    assert selected == [True, True, True, True, False]


def test_the_selected_machine_is_scrolled_into_the_tab_bar(tmp_path: Path) -> None:
    seen = show(tmp_path, **fleet(hit("fleet", data_card=MAC)))["seen"]
    assert seen[0]["scrolled"] == 0
    assert seen[-1]["scrolled"] == 200


def test_every_card_has_one_button_with_the_name(tmp_path: Path) -> None:
    (page,) = show(tmp_path, **fleet())["seen"]
    opens = having(page, "fleet", "data-environment")
    assert [e["attrs"]["aria-label"] for e in opens] == ["Open Spark", "Open Mac"]
    assert {e["tag"] for e in opens} == {"BUTTON"}


def suggestion(kind: str, **more: Any) -> dict[str, Any]:
    return {
        "id": f"s-{kind}",
        "kind": kind,
        "environment": MAC,
        "environment_name": "Mac",
        "workload_id": None,
        "spec_name": None,
        "target": None,
        "target_name": None,
        "bytes": None,
        "reason": "",
        "trouble": None,
        **more,
    }


MOVE = suggestion(
    "move",
    workload_id="chat-1",
    spec_name="chat",
    target="local",
    target_name="Spark",
    bytes=22 * GIB,
    reason="Mac is short of memory.",
)


def ideas(page: dict[str, Any], area: str = "suggestions") -> list[str]:
    return [e["attrs"]["data-kind"] for e in having(page, area, "data-kind")]


def test_suggestions_are_cards_that_can_be_put_away(tmp_path: Path) -> None:
    offered = [MOVE, suggestion("resize", reason="db on Mac uses less memory.", bytes=GIB)]
    put_away = hit("suggestions", data_idea="s-move", data_do="dismiss")
    result = show(tmp_path, **fleet(put_away, suggestions=offered))
    before, after = result["seen"]
    assert ideas(before) == ["move", "resize"]
    assert "22 GiB" in text(before["areas"]["suggestions"])
    assert "db on Mac uses less memory." in text(before["areas"]["suggestions"])
    assert ideas(after) == ["resize"]
    assert json.loads(after["stored"]["ballastd.dismissed"]) == ["s-move"]
    assert after["kept"] == ["ballastd.introduced"]
    assert calls(result) == []


def test_without_suggestions_there_is_no_row(tmp_path: Path) -> None:
    (page,) = show(tmp_path, **fleet())["seen"]
    assert text(page["areas"]["suggestions"]) == ""


def test_who_may_only_view_gets_no_buttons_on_a_suggestion(tmp_path: Path) -> None:
    (page,) = show(tmp_path, **fleet(access="read", suggestions=[MOVE]))["seen"]
    assert ideas(page) == ["move"]
    assert not [e for e in elements(page, "suggestions") if e["tag"] == "BUTTON"]


def test_words_of_a_suggestion_are_text(tmp_path: Path) -> None:
    hostile = suggestion("resize", environment_name=HOSTILE, spec_name=HOSTILE, reason=HOSTILE)
    (page,) = show(tmp_path, **fleet(suggestions=[hostile]))["seen"]
    assert not [e for e in elements(page, "suggestions") if e["tag"] == "IMG"]
    assert HOSTILE in text(page["areas"]["suggestions"])


PLAN: dict[str, Any] = {
    "plan_id": None,
    "expires_in_s": None,
    "reclaim": [],
    "frees": {},
    "kept": [],
}


def in_dialog(page: dict[str, Any]) -> list[str]:
    return [e["attrs"]["data-key"] for e in having(page, "fleet-suggestions", "data-kind")]


def test_optimise_gets_only_the_moves_of_the_machine_that_is_open(tmp_path: Path) -> None:
    offered = [
        MOVE,
        {**MOVE, "id": "s-other", "environment": "local", "target": MAC},
        suggestion("free_idle", bytes=GIB),
    ]
    steps = [["select", MAC], ["click", "optimise"]]
    given = fleet(*steps, suggestions=offered, replies=[[200, PLAN]])
    page = show(tmp_path, **given)["seen"][-1]
    assert page["wide"] is True
    assert in_dialog(page) == ["s-move"]
    assert page["suggestions"]["hidden"] is False


def test_a_move_never_shows_in_the_dialog_that_drains(tmp_path: Path) -> None:
    steps = [["select", MAC], ["click", "drain"], ["click", "refresh"]]
    page = show(tmp_path, **fleet(*steps, suggestions=[MOVE]))["seen"][-1]
    assert page["dialog"]["open"] is True
    assert page["wide"] is False
    assert in_dialog(page) == []
    assert page["suggestions"] == {"hidden": True, "children": 0}


def test_optimise_without_a_move_hides_the_place_for_them(tmp_path: Path) -> None:
    steps = [["select", MAC], ["click", "optimise"]]
    given = fleet(*steps, suggestions=[suggestion("free_idle")], replies=[[200, PLAN]])
    page = show(tmp_path, **given)["seen"][-1]
    assert page["wide"] is True
    assert page["suggestions"] == {"hidden": True, "children": 0}


def test_a_move_starts_the_copy_and_only_offers_to_stop_the_old_one(tmp_path: Path) -> None:
    old = workload("chat")
    given = fleet(
        hit("suggestions", data_idea="s-move", data_do="act"),
        ["choose", 0],
        ["click", "confirm-ok"],
        ["detailsBecome", {"chat-2": {"workload": workload("chat", workload_id="chat-2")}}],
        ["elapse", 4],
        hit("suggestions", data_do="stop-old"),
        ["click", "confirm-ok"],
        suggestions=[MOVE],
        replies=[
            [200, {"candidates": [candidate("local")]}],
            [201, {"workload_id": "chat-2", "evicted": []}],
            [200, {}],
        ],
        details={"chat-2": {"workload": workload("chat", "starting", workload_id="chat-2")}},
    )
    given["peers"][MAC]["workloads/chat-1"] = {"workload": old}
    result = show(tmp_path, **given)
    started, followed = result["seen"][3], result["seen"][5]
    sent = calls(result)
    assert sent[0] == ("POST", "placement", {"environment": MAC, "workload": "chat"})
    assert sent[1][:2] == ("POST", "leases")
    assert sent[1][2]["approved_victims"] == []
    assert "Stop old copy" not in text(started["areas"]["suggestions"])
    assert "Stop old copy" in text(followed["areas"]["suggestions"])
    asked = result["seen"][6]["dialog"]
    assert asked["title"] == "Mac \u00b7 Stop the old chat?"
    assert "chat-owner loses its lease" in asked["text"]
    assert sent[2:] == [("POST", f"environments/{MAC}/workloads/chat-1/stop", {"wait": True})]


def test_a_suggestion_to_share_back_asks_first(tmp_path: Path) -> None:
    links = {
        "enabled": True,
        "name": "Spark",
        "listener": {"host": "192.0.2.5", "port": 7435, "fingerprint": HERE, "open": True},
        "dashboards": [],
        "targets": [{"fingerprint": MAC, "name": "Mac", "access": "control", "two_way": False}],
        "addresses": ["192.0.2.5"],
        "port": 7435,
    }
    given = fleet(
        hit("suggestions", data_idea="s-share_back", data_do="act"),
        suggestions=[suggestion("share_back")],
        links=links,
    )
    result = show(tmp_path, **given)
    assert result["seen"][-1]["pairing"] == {"open": True, "title": "Make it two-way"}
    assert calls(result) == []


def moved_to_this_one(*after: Any) -> dict[str, Any]:
    running = {"chat-2": {"workload": workload("chat", workload_id="chat-2")}}
    given = fleet(
        hit("suggestions", data_idea="s-move", data_do="act"),
        ["choose", 0],
        ["click", "confirm-ok"],
        ["elapse", 4],
        *after,
        suggestions=[MOVE],
        replies=[
            [200, {"candidates": [candidate("local")]}],
            [201, {"workload_id": "chat-2", "evicted": []}],
            [200, {}],
        ],
        details=running,
    )
    given["peers"][MAC]["workloads/chat-1"] = {"workload": workload("chat")}
    return given


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (["peerBecomes", [MAC, {"offline": True}]], "Mac did not say whether chat-1 still runs"),
        (["detailsBecome", {}], "is not running any more, so the old one was kept"),
        (
            [
                "detailsBecome",
                {"chat-2": {"workload": workload("chat", "failed", workload_id="chat-2")}},
            ],
            "is not running any more, so the old one was kept",
        ),
    ],
)
def test_the_old_copy_stays_if_either_copy_is_not_as_shown(
    tmp_path: Path, change: list[Any], said: str
) -> None:
    result = show(tmp_path, **moved_to_this_one(change, hit("suggestions", data_do="stop-old")))
    page = result["seen"][-1]
    assert said in text(page["areas"]["notices"])
    assert page["dialog"]["open"] is False
    assert ideas(page) == ["moved"]
    assert not [call for call in calls(result) if call[1].endswith("/stop")]


@pytest.mark.parametrize(
    ("machine", "said"),
    [(None, "Not known"), ("e" * 64, "No access")],
)
def test_a_link_made_by_hand_is_not_said_to_give_no_access(
    tmp_path: Path, machine: str | None, said: str
) -> None:
    links = {
        "enabled": True,
        "name": "Spark",
        "listener": None,
        "dashboards": [
            {"fingerprint": "d" * 64, "name": "x", "access": "control", "machine": machine}
        ],
        "targets": [{"fingerprint": MAC, "name": "Mac", "access": "control", "two_way": False}],
        "addresses": [],
        "port": 7435,
    }
    given = mapped(hit("fleet-map", data_node=MAC), mac={"direction": "out"}, links=links)
    page = show(tmp_path, **given)["seen"][-1]
    panel = text(page["areas"]["machine-panel"])
    assert said in panel
    assert ("Whether it sees you is not known" in nodes(page)[MAC]) is (machine is None)


def test_a_pool_below_its_floor_has_no_negative_room(tmp_path: Path) -> None:
    given = mapped(hit("fleet-map", data_node=MAC))
    pool = given["peers"][MAC]["status"]["pools"][0]
    pool.update(admissible_bytes=-3 * GIB, headroom_bytes=3 * GIB)
    page = show(tmp_path, **given)["seen"][-1]
    assert "0 GiB for new work" in text(page["areas"]["fleet-map"])
    for shown in (text(page["areas"]["machine-panel"]), *nodes(page).values()):
        assert "-3" not in shown
        assert "\u22123" not in shown
        assert " free" not in shown


@pytest.mark.parametrize(("offer", "asked"), [("pending", True), ("done", False)])
def test_a_way_back_that_waits_keeps_that_machine_asked(
    tmp_path: Path, offer: str, asked: bool
) -> None:
    target = {"fingerprint": MAC, "name": "Mac", "access": "control", "offer": offer}
    links = {"enabled": True, "name": "Spark", "targets": [target], "dashboards": []}
    steps = [["select", "local"], ["click", "refresh"], ["click", "refresh"]]
    result = show(tmp_path, **fleet(*steps, links=links))
    once = show(tmp_path, **fleet(*steps[:1], links=links))
    path = f"environments/{MAC}/status"
    assert (result["gets"].count(path) > once["gets"].count(path)) is asked


def test_the_list_and_the_map_call_the_room_the_same(tmp_path: Path) -> None:
    (page,) = show(tmp_path, **fleet())["seen"]
    listed = text(page["areas"]["fleet"])
    assert "20.00 GiBfor new work" in listed
    assert "free to admit" not in listed
