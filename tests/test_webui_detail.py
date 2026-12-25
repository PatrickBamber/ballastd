"""The drawer with the details of one workload, for a scripted daemon."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.test_webui import NODE
from tests.test_webui_dashboard import (
    GIB,
    HOSTILE,
    busy_daemon,
    elements,
    keyed,
    profile,
    show,
    text,
    workload,
)

pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js to run the GUI script")

BODY = "detail-body"
OPEN = ["open", ["cards", "card:db"]]


def detail(name: str = "db", **fields: Any) -> dict[str, Any]:
    return {
        "workload": workload(name),
        "running_for_s": 3700.0,
        "peak": {"host": 3 * GIB},
        "memory": [{"age_s": age, "usage": {"host": 2 * GIB}} for age in (90.0, 50.0, 1.0)],
        "rates": [],
        "events": [
            {"age_s": 3710.0, "event": "starting", "reason": None},
            {"age_s": 3700.0, "event": "ready", "reason": None},
        ],
        **fields,
    }


def activity(**fields: Any) -> dict[str, Any]:
    return {
        "host": {},
        "workloads": [{"workload_id": "db-1", "source": "vllm", "models": None, **fields}],
    }


def daemon(**given: Any) -> dict[str, Any]:
    running = workload("db", usage={"host": 2 * GIB}, charges={"host": 4 * GIB})
    return {
        "profiles": [
            profile("db", argv=["serve", "--port", "1"], priority=5, depends_on=["disk"]),
            profile("disk"),
        ],
        "status": {"workloads": [running]},
        "details": {"db-1": detail()},
        **given,
    }


def parts(page: dict[str, Any]) -> dict[str, str]:
    names = ("state", "about", "memory", "model", "leases", "relations", "events", "profile")
    return {name: text(found[0]) for name in names if (found := keyed(page, name, BODY))}


def test_a_card_opens_what_is_known_of_its_workload(tmp_path: Path) -> None:
    lease = {
        "lease_id": "lease-db-1",
        "workload_id": "db-1",
        "owner": "db-owner",
        "expires_in_s": None,
        "ttl_s": None,
        "idle_ttl_s": None,
    }
    given = daemon()
    given["status"]["leases"] = [lease, {**lease, "workload_id": "x-1", "owner": "stranger"}]
    before, after = show(tmp_path, steps=[OPEN], **given)["seen"]
    assert before["detail"]["open"] is False
    assert after["detail"] == {"open": True, "title": "db"}
    shown = parts(after)
    assert "running for 1 h 1 min" in shown["about"]
    for figure in ("Reserved4.00 GiB", "In use now2.00 GiB", "Peak3.00 GiB"):
        assert figure in shown["memory"]
    assert "starts again when ballastd restarts" in shown["memory"]
    assert "Db owner" in shown["leases"]
    assert "stranger" not in shown["leases"]
    assert "Depends ondisk" in shown["relations"]
    assert shown["events"].index("Ready") < shown["events"].index("Starting")
    assert "serve --port 1" in shown["profile"]


def test_without_figures_of_a_server_there_is_no_such_section(tmp_path: Path) -> None:
    (_, page) = show(tmp_path, steps=[OPEN], **daemon())["seen"]
    assert "model" not in parts(page)
    (_, page) = show(tmp_path, steps=[OPEN], **daemon(activity=activity()))["seen"]
    assert "model" not in parts(page)


def test_a_server_shows_only_the_figures_that_it_reports(tmp_path: Path) -> None:
    given = activity(generated_tokens_per_s=42.5, requests_running=2.0, generated_tokens=12345.0)
    rates = [{"age_s": age, "tokens_per_s": 40.0} for age in (30.0, 15.0)]
    seen = daemon(activity=given, details={"db-1": detail(rates=rates)})
    (_, page) = show(tmp_path, steps=[OPEN], **seen)["seen"]
    shown = parts(page)["model"]
    for figure in ("42.5tokens/s now", "Requests running2", "Tokens generated12,345"):
        assert figure in shown
    for absent in ("Prompt", "waiting", "KV cache"):
        assert absent not in shown
    assert keyed(page, "spark:detail:tokens", BODY)


def test_nothing_measured_is_said_and_not_drawn(tmp_path: Path) -> None:
    given = daemon(details={"db-1": detail(memory=[], peak={}, events=[])})
    given["status"]["workloads"][0]["usage"] = {}
    (_, page) = show(tmp_path, steps=[OPEN], **given)["seen"]
    shown = parts(page)
    assert "not measured" in shown["memory"]
    assert "In use now" not in shown["memory"]
    assert "Peak" not in shown["memory"]
    assert "Nothing since ballastd started" in shown["events"]
    assert not keyed(page, "spark:detail:memory:host", BODY)


def test_a_failed_request_leaves_what_the_page_knows(tmp_path: Path) -> None:
    (_, page) = show(tmp_path, steps=[OPEN], **daemon(details={}))["seen"]
    shown = parts(page)
    assert "Reserved4.00 GiB" in shown["memory"]
    assert "Peak" not in shown["memory"]
    assert "not measured" not in shown["memory"]
    assert "could not be read" in shown["memory"]
    assert "Nothing since" not in shown["events"]


@pytest.mark.parametrize("how", ["click", "keydown"])
def test_a_node_of_the_graph_opens_it_too(tmp_path: Path, how: str) -> None:
    steps = [["open", ["graph", "workload:db-1", how]]]
    (before, page) = show(tmp_path, steps=steps, **daemon())["seen"]
    assert page["detail"] == {"open": True, "title": "db"}
    (node,) = keyed(before, "workload:db-1", "graph")
    assert (node["attrs"]["role"], node["attrs"]["tabindex"]) == ("button", "0")
    (pool,) = keyed(before, "pool:unified", "graph")
    assert "tabindex" not in pool["attrs"]


@pytest.mark.parametrize("step", [["click", "detail-close"], ["backdrop", "detail"]])
def test_it_closes(tmp_path: Path, step: list[str]) -> None:
    seen = show(tmp_path, steps=[OPEN, step], **daemon())["seen"]
    assert [page["detail"]["open"] for page in seen] == [False, True, False]


def test_a_button_on_a_card_does_not_open_it(tmp_path: Path) -> None:
    steps = [["press", "evict:db-1"]]
    page = show(tmp_path, steps=steps, **daemon())["seen"][-1]
    assert page["detail"]["open"] is False
    assert page["dialog"]["title"] == "Evict db?"


def test_its_buttons_ask_first_like_everywhere(tmp_path: Path) -> None:
    steps = [OPEN, ["pressIn", [BODY, "evict:db-1"]], ["click", "confirm-ok"]]
    result = show(tmp_path, steps=steps, replies=[[200, {"state": "stopped"}]], **daemon())
    assert result["seen"][2]["dialog"]["title"] == "Evict db?"
    assert [call["path"] for call in result["calls"]] == ["workloads/db-1/stop"]


def test_a_read_token_opens_it_with_locked_buttons(tmp_path: Path) -> None:
    given = {**busy_daemon("read"), "details": {"db-1": detail()}}
    page = show(tmp_path, steps=[OPEN], **given)["seen"][-1]
    assert page["detail"]["open"] is True
    found = [e for e in elements(page, BODY) if "data-action" in e["attrs"]]
    assert {e["attrs"]["data-action"] for e in found} == {"stop", "evict"}
    assert all("disabled" in e["attrs"] for e in found)
    (hint,) = keyed(page, "hint", BODY)
    assert text(hint) == page["banner"]["text"]


def test_it_shows_the_end_of_its_workload(tmp_path: Path) -> None:
    ending = {
        "spec_name": "db",
        "workload_id": "db-1",
        "outcome": "evicted",
        "reason": "idle_reclaimed",
        "age_s": 4.0,
    }
    over = detail(running_for_s=None, memory=[], peak={})
    over["workload"]["state"] = "stopped"
    steps = [OPEN, ["statusBecomes", {"workloads": [], "endings": [ending]}], ["click", "refresh"]]
    page = show(tmp_path, steps=steps, **daemon(details={"db-1": over}))["seen"][-1]
    shown = parts(page)
    assert "it was idle, freed by Optimise" in shown["about"]
    assert "leases" not in shown
    found = [e for e in elements(page, BODY) if "data-action" in e["attrs"]]
    assert [e["attrs"]["data-action"] for e in found] == ["start"]


@pytest.mark.parametrize(
    ("cause", "shown"),
    [
        ({"kind": "workload", "id": "big-7", "spec_name": "big"}, "to make room for big-7"),
        ({"kind": "reservation", "id": "rsv-7"}, "to make room for reservation rsv-7"),
        ({"kind": "workload", "id": HOSTILE}, f"to make room for {HOSTILE}"),
        (None, "to make room for another workload"),
    ],
)
def test_an_evicted_one_says_for_whom(tmp_path: Path, cause: object, shown: str) -> None:
    ending = {
        "spec_name": "db",
        "workload_id": "db-1",
        "outcome": "evicted",
        "reason": "evicted",
        "evicted_for": cause,
        "age_s": 4.0,
    }
    over = detail(running_for_s=None, memory=[], peak={})
    over["workload"]["state"] = "stopped"
    steps = [OPEN, ["statusBecomes", {"workloads": [], "endings": [ending]}], ["click", "refresh"]]
    page = show(tmp_path, steps=steps, **daemon(details={"db-1": over}))["seen"][-1]
    assert shown in parts(page)["about"]
    assert not [e for e in elements(page, BODY) if e["tag"] == "IMG"]


def test_the_drawer_ends_with_the_session(tmp_path: Path) -> None:
    page = show(tmp_path, steps=[OPEN, ["click", "clear-token"]], **daemon())["seen"][-1]
    assert page["detail"]["open"] is False


def test_names_and_reasons_are_text(tmp_path: Path) -> None:
    given = daemon(
        details={"db-1": detail(events=[{"age_s": 1.0, "event": HOSTILE, "reason": HOSTILE}])}
    )
    given["profiles"][0]["argv"] = [HOSTILE]
    page = show(tmp_path, steps=[OPEN], **given)["seen"][-1]
    assert not [e for e in elements(page, BODY) if e["tag"] == "IMG"]
    assert parts(page)["profile"].endswith(HOSTILE)


def test_it_stays_with_its_workload_when_another_one_starts(tmp_path: Path) -> None:
    successor = {**workload("db"), "workload_id": "db-2", "owner": "someone-else"}
    given = daemon()
    given["details"]["db-2"] = {**detail(), "workload": successor}
    steps = [
        OPEN,
        ["statusBecomes", {"workloads": [successor]}],
        ["click", "refresh"],
        ["open", [BODY, "other-open"]],
    ]
    seen = show(tmp_path, steps=steps, **given)["seen"]
    page = seen[3]
    assert "ended" in text(keyed(page, "other", BODY)[0])
    assert not [e for e in elements(page, BODY) if "data-action" in e["attrs"]]
    assert "leases" not in parts(page)
    assert "db-2" in parts(seen[4])["about"]
    assert keyed(seen[4], "evict:db-2", BODY)


def test_opened_on_an_ended_workload_it_does_not_move_to_the_next(tmp_path: Path) -> None:
    ending = {
        "spec_name": "db",
        "workload_id": "db-1",
        "outcome": "evicted",
        "reason": "idle_reclaimed",
        "age_s": 4.0,
    }
    successor = {**workload("db"), "workload_id": "db-2"}
    given = daemon()
    given["status"] = {"workloads": [], "endings": [ending]}
    steps = [
        OPEN,
        ["statusBecomes", {"workloads": [successor], "endings": [ending]}],
        ["click", "refresh"],
    ]
    page = show(tmp_path, steps=steps, **given)["seen"][-1]
    assert "db-2" not in parts(page)["about"]
    assert keyed(page, "other-open", BODY)
    assert not [e for e in elements(page, BODY) if "data-action" in e["attrs"]]


def test_a_lost_connection_is_said_in_the_drawer(tmp_path: Path) -> None:
    steps = [OPEN, ["offline", None], ["wait", 600]]
    page = show(tmp_path, steps=steps, **daemon())["seen"][-1]
    assert "last known state" in text(keyed(page, "lost", BODY)[0])
    assert "running for 1 h 1 min" in parts(page)["about"]


def test_what_became_of_an_action_is_said_in_the_drawer(tmp_path: Path) -> None:
    refused = {"error": {"code": "busy", "message": "busy right now", "details": []}}
    steps = [
        OPEN,
        ["pressIn", [BODY, "evict:db-1"]],
        ["click", "confirm-ok"],
        ["click", "detail-close"],
    ]
    seen = show(tmp_path, steps=steps, replies=[[409, refused]], **daemon())["seen"]
    assert "busy right now" in text(seen[3]["areas"]["detail-notices"])
    assert "busy right now" not in text(seen[3]["areas"]["notices"])
    assert "busy right now" in text(seen[4]["areas"]["notices"])


@pytest.mark.parametrize(
    ("policy", "setting"),
    [({}, None), ({"reclaim_idle": False}, "reclaim_idle"), ({"evictable": False}, "evictable")],
)
def test_a_pinned_workload_has_a_badge(
    tmp_path: Path, policy: dict[str, bool], setting: str | None
) -> None:
    given = daemon()
    given["profiles"][0].update(policy)
    page = show(tmp_path, steps=[OPEN], **given)["seen"][-1]
    badges = keyed(page, "pinned", BODY)
    assert [text(b) for b in badges] == ([] if setting is None else ["Pinned"])
    assert all(f"({setting} = false)" in b["attrs"]["title"] for b in badges)
    assert ("Never stops it" in parts(page)["profile"]) == (setting is not None)
