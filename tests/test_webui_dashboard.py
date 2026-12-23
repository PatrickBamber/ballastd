"""What the shipped GUI script shows for a scripted daemon.

Assertions use ids, ``data-*`` attributes, visible texts, ``disabled``/``title`` and the
requests sent, never classes or positions, so that they survive a change of looks.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.auth import browser_refusal
from ballastd.tray.desktop import _COLOURS
from ballastd.tray.model import Readiness, Snapshot
from tests.test_tray import status as tray_status
from tests.test_webui import NODE, run_script

pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js to run the GUI script")

GIB = 2**30
HOSTILE = "<img src=x onerror=a()>"
METRIC_LABELS = (
    "Tokens/s",
    "Prompt tokens/s",
    "Requests running",
    "Queued",
    "KV cache",
    "CPU",
    "Network in",
    "Network out",
)


def profile(name: str, **fields: Any) -> dict[str, Any]:
    return {
        "name": name,
        "driver": "process",
        "charges": {"host": GIB},
        "evictable": True,
        "active": [],
        "depends_on": [],
        **fields,
    }


def workload(name: str, state: str = "running", **fields: Any) -> dict[str, Any]:
    return {
        "workload_id": f"{name}-1",
        "spec_name": name,
        "state": state,
        "owner": f"{name}-owner",
        "lease_id": f"lease-{name}-1",
        "charges": {"host": GIB},
        "usage": {},
        "readiness": None,
        "dependants": [],
        **fields,
    }


def show(tmp_path: Path, **given: Any) -> dict[str, Any]:
    return run_script(tmp_path, "scripted", json.dumps(given))


def walk(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for child in node["children"]:
            yield from walk(child)


def text(node: Any) -> str:
    return node if isinstance(node, str) else "".join(map(text, node["children"]))


def elements(page: dict[str, Any], *areas: str) -> Iterator[dict[str, Any]]:
    for name in areas or page["areas"]:
        yield from walk(page["areas"][name])


def keyed(page: dict[str, Any], key: str, *areas: str) -> list[dict[str, Any]]:
    return [e for e in elements(page, *areas) if e["attrs"].get("data-key") == key]


def controls(page: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in elements(page) if "data-action" in e["attrs"]]


def busy_daemon(access: str) -> dict[str, Any]:
    lease = {
        "lease_id": "lease-db-1",
        "workload_id": "db-1",
        "owner": "db-owner",
        "ttl_s": None,
        "idle_ttl_s": None,
        "expires_in_s": None,
    }
    reservation = {
        "reservation_id": "rsv-1",
        "pool": "unified",
        "owner": "me",
        "label": None,
        "bytes": GIB,
        "debt_bytes": GIB,
        "usage_bytes": None,
        "attribution": "unattributed",
        "expires_in_s": None,
    }
    return {
        "about": {"access": access},
        "profiles": [profile("db"), profile("idle")],
        "status": {
            "workloads": [workload("db")],
            "leases": [lease],
            "reservations": [reservation],
        },
    }


ACTIONS = {"start", "stop", "evict", "renew", "release", "release-reservation"}


def test_a_read_only_token_disables_every_control_and_says_why(tmp_path: Path) -> None:
    (page,) = show(tmp_path, **busy_daemon("read"))["seen"]
    assert page["banner"]["hidden"] is False
    explanation = page["banner"]["text"]
    assert "read-only" in explanation
    assert "control token" in explanation
    found = controls(page)
    assert {e["attrs"]["data-action"] for e in found} == ACTIONS
    for element in found:
        assert "disabled" in element["attrs"], element["attrs"]
        assert element["attrs"]["title"] == explanation
    for button in (page["drain"], page["reserve"]):
        assert button == {"disabled": True, "title": explanation}


@pytest.mark.parametrize("access", ["control", "open"])
def test_a_control_token_disables_nothing(tmp_path: Path, access: str) -> None:
    (page,) = show(tmp_path, **busy_daemon(access))["seen"]
    assert page["banner"]["hidden"] is True
    found = controls(page)
    assert {e["attrs"]["data-action"] for e in found} == ACTIONS
    assert not [e for e in found if "disabled" in e["attrs"]]
    assert page["drain"]["disabled"] is False
    assert page["reserve"]["disabled"] is False


def test_a_refused_origin_shows_the_reason_and_the_pages_origin(tmp_path: Path) -> None:
    reason = browser_refusal(
        "http://ballast.example", "127.0.0.1", auth_enabled=True, over_tcp=True
    )
    assert reason is not None
    error: dict[str, Any] = {"error": {"code": "forbidden", "message": reason, "details": []}}
    result = show(tmp_path, replies=[[403, error]], steps=[["press", "start:big"]])
    shown = text(result["seen"][-1]["areas"]["notices"])
    assert f"Not allowed: {reason}" in shown
    assert "The origin of this page is http://127.0.0.1:7433" in shown
    assert [call["path"] for call in result["calls"]] == ["plan"]


def test_cards_show_the_state_of_each_workload_and_of_the_last_one(tmp_path: Path) -> None:
    active = {
        "reserved": "Starting",
        "starting": "Starting",
        "running": "Running",
        "stopping": "Stopping",
    }
    ended = {"evicted": "Evicted", "failed": "Failed", "stopped": "Stopped"}
    endings = [
        {"spec_name": n, "workload_id": f"{n}-0", "outcome": n, "reason": None, "age_s": 5}
        for n in ended
    ]
    (page,) = show(
        tmp_path,
        profiles=[profile(name) for name in (*active, *ended, "never")],
        status={"workloads": [workload(s, s) for s in active], "endings": endings},
    )["seen"]
    states = {**{s: (s, label) for s, label in active.items()}}
    states |= {s: (s, label) for s, label in ended.items()}
    states["never"] = ("idle", "Not running")
    for name, (state, label) in states.items():
        (card,) = keyed(page, f"card:{name}", "cards")
        badges = [e for e in walk(card) if e is not card and e["attrs"].get("data-state") == state]
        assert [text(badge) for badge in badges] == [label], name


@pytest.mark.parametrize(
    ("action", "path", "method"),
    [("evict", "workloads/db-1/stop", "POST"), ("stop", "leases/lease-db-1", "DELETE")],
)
@pytest.mark.parametrize("answer", ["confirm-ok", "confirm-cancel"])
def test_stopping_warns_about_the_dependants(
    tmp_path: Path, action: str, path: str, method: str, answer: str
) -> None:
    result = show(
        tmp_path,
        profiles=[profile("db"), profile("app", depends_on=["db"])],
        status={"workloads": [workload("db", dependants=["app-1", "gone-1"]), workload("app")]},
        replies=[[200, {"state": "stopped"}]],
        steps=[["press", f"{action}:db-1"], ["click", answer]],
    )
    _, asked, done = result["seen"]
    assert asked["dialog"]["open"]
    assert asked["dialog"]["groups"] == [
        {
            "tone": "keep",
            "heading": "Keeps running, but may stop working (2)",
            "items": [["app-1", "held by app-owner"], ["gone-1"]],
        }
    ]
    assert done["dialog"]["open"] is False
    sent = [(call["method"], call["path"]) for call in result["calls"]]
    assert sent == ([(method, path)] if answer == "confirm-ok" else [])


@pytest.mark.parametrize("action", ["evict", "stop"])
def test_stopping_what_nothing_uses_has_no_warning(tmp_path: Path, action: str) -> None:
    result = show(
        tmp_path,
        profiles=[profile("db")],
        status={"workloads": [workload("db")]},
        steps=[["press", f"{action}:db-1"]],
    )
    asked = result["seen"][-1]["dialog"]
    assert asked["open"]
    assert asked["groups"] == []


def test_a_start_that_evicts_says_who_uses_the_victim(tmp_path: Path) -> None:
    plan = {"feasible": True, "victims": ["db-1"], "dependants": ["app-1"], "summary": ""}
    result = show(
        tmp_path,
        profiles=[profile("db"), profile("big")],
        status={"workloads": [workload("db", dependants=["app-1"])]},
        replies=[[200, plan]],
        steps=[["press", "start:big"]],
    )
    assert result["seen"][-1]["dialog"]["groups"] == [
        {"tone": "stop", "heading": "Will stop (1)", "items": [["db-1", "held by db-owner"]]},
        {
            "tone": "keep",
            "heading": "Keeps running, but may stop working (1)",
            "items": [["app-1"]],
        },
    ]


def figures(**fields: Any) -> dict[str, Any]:
    empty = dict.fromkeys(
        (
            "generated_tokens_per_s",
            "prompt_tokens_per_s",
            "requests_running",
            "requests_waiting",
            "kv_cache_percent",
            "models",
        )
    )
    return {"workload_id": "db-1", "source": "vllm", **empty, **fields}


NO_HOST = dict.fromkeys(("cpu_percent", "net_received_bytes_per_s", "net_sent_bytes_per_s"))


def with_activity(tmp_path: Path, activity: dict[str, Any], *steps: list[str]) -> Any:
    return show(
        tmp_path,
        profiles=[profile("db")],
        status={"workloads": [workload("db")]},
        activity=activity,
        steps=list(steps),
    )["seen"]


def assert_no_metrics(page: dict[str, Any]) -> None:
    shown = "".join(text(page["areas"][name]) for name in ("activity", "cards"))
    for label in METRIC_LABELS:
        assert label not in shown


@pytest.mark.parametrize(
    "activity",
    [
        {"host": NO_HOST, "workloads": [figures()]},
        {"host": NO_HOST, "workloads": []},
    ],
    ids=["null", "none"],
)
def test_unknown_figures_are_not_shown(tmp_path: Path, activity: dict[str, Any]) -> None:
    (page,) = with_activity(tmp_path, activity)
    assert_no_metrics(page)


def test_a_real_zero_is_shown(tmp_path: Path) -> None:
    host = {"cpu_percent": 0, "net_received_bytes_per_s": 0, "net_sent_bytes_per_s": 2_500_000}
    zeros = figures(
        generated_tokens_per_s=0,
        prompt_tokens_per_s=0,
        requests_running=0,
        requests_waiting=0,
        kv_cache_percent=0,
    )
    (page,) = with_activity(tmp_path, {"host": host, "workloads": [zeros]})
    expected = {
        "Tokens/s": "0.0",
        "Prompt tokens/s": "0.0",
        "Requests running": "0",
        "Queued": "0",
        "KV cache": "0.0%",
        "CPU": "0%",
        "Network in": "0 kB/s",
        "Network out": "2.5 MB/s",
    }
    for label, value in expected.items():
        (fact,) = keyed(page, label, "activity", "cards")
        assert text(fact) == label + value


def test_loaded_models_are_listed_and_no_model_is_said(tmp_path: Path) -> None:
    models = [{"name": "llama3.2", "bytes": 2 * GIB, "vram_bytes": GIB}]
    (page,) = with_activity(
        tmp_path, {"host": NO_HOST, "workloads": [figures(source="ollama", models=models)]}
    )
    (fact,) = keyed(page, "llama3.2", "cards")
    assert text(fact) == "llama3.22.00 GiB, 1.00 GiB on the GPU"
    (page,) = with_activity(
        tmp_path, {"host": NO_HOST, "workloads": [figures(source="ollama", models=[])]}
    )
    (card,) = keyed(page, "card:db", "cards")
    assert "none loaded" in text(card)


def test_figures_disappear_when_activity_fails(tmp_path: Path) -> None:
    activity = {
        "host": {**NO_HOST, "cpu_percent": 12},
        "workloads": [figures(requests_running=3)],
    }
    before, after = with_activity(tmp_path, activity, ["activityFails", ""])
    assert keyed(before, "CPU", "activity")
    assert keyed(before, "Requests running", "cards")
    assert_no_metrics(after)
    assert keyed(after, "card:db", "cards")


def test_names_with_markup_stay_text(tmp_path: Path) -> None:
    owner, model, needed = "<b>owner</b>", "<script>m</script>", "<iframe>"
    result = show(
        tmp_path,
        profiles=[profile(HOSTILE, depends_on=[needed])],
        status={
            "workloads": [
                workload(
                    HOSTILE,
                    workload_id=HOSTILE,
                    owner=owner,
                    dependants=["<svg onload=a()>"],
                    readiness=HOSTILE,
                )
            ]
        },
        activity={
            "host": NO_HOST,
            "workloads": [
                figures(
                    workload_id=HOSTILE,
                    source="ollama",
                    models=[{"name": model, "bytes": None, "vram_bytes": None}],
                )
            ],
        },
        steps=[["press", f"evict:{HOSTILE}"]],
    )
    _, page = result["seen"]
    cards, graph = (text(page["areas"][name]) for name in ("cards", "graph"))
    for value in (HOSTILE, owner, model, needed):
        assert value in cards
    for value in (HOSTILE, owner, needed):
        assert value in graph
    assert HOSTILE in text(page["areas"]["workloads"])
    assert HOSTILE in page["dialog"]["text"]
    assert page["dialog"]["groups"][0]["items"] == [["<svg onload=a()>"]]
    for element in elements(page):
        assert element["tag"] not in {"IMG", "SCRIPT", "IFRAME", "B"}
        assert not [name for name in element["attrs"] if name.startswith("on")]


def test_about_shows_the_version_and_hides_an_unknown_build(tmp_path: Path) -> None:
    (page,) = show(tmp_path, about={"version": "9.8.7", "commit": None})["seen"]
    (version,) = keyed(page, "Version", "about-facts")
    assert text(version) == "Version9.8.7"
    assert keyed(page, "Build", "about-facts") == []
    assert "Build" not in text(page["areas"]["about-facts"])


def test_about_shows_a_known_build(tmp_path: Path) -> None:
    (page,) = show(tmp_path, about={"commit": "0123456789ab"})["seen"]
    (build,) = keyed(page, "Build", "about-facts")
    assert text(build) == "Build0123456789ab"


NOT_READY = {"ready": False, "checks": {"recovery": {"ok": False, "detail": "recovering"}}}


@pytest.mark.parametrize(
    ("headroom", "capacity", "ready", "colour"),
    [
        (1000, 1000, True, "green"),
        (100, 1000, True, "green"),
        (99, 1000, True, "amber"),
        (-1, 1000, True, "amber"),
        (None, 1000, True, "amber"),
        (500, None, True, "amber"),
        (0, 0, True, "amber"),
        (1000, 1000, False, "red"),
        (1, 1000, False, "red"),
    ],
)
def test_the_logo_follows_the_rules_of_the_tray(
    tmp_path: Path, headroom: int | None, capacity: int | None, ready: bool, colour: str
) -> None:
    pool = {"headroom_bytes": headroom, "capacity_bytes": capacity}
    (page,) = show(tmp_path, pool=pool, ready=None if ready else NOT_READY)["seen"]
    tray = Snapshot.judge(tray_status(headroom, capacity), Readiness(ready=ready))
    assert _COLOURS[tray.health] == colour
    assert page["logo"]["health"] == colour
    assert page["logo"]["label"]
    assert page["favicon"] == f"ui/assets/status-{colour}.png"


def test_the_logo_turns_red_when_the_daemon_stops_answering(tmp_path: Path) -> None:
    before, after = show(tmp_path, steps=[["offline", ""]])["seen"]
    assert before["logo"] == {"health": "green", "label": "Healthy"}
    assert after["logo"] == {"health": "red", "label": "Not healthy"}


def test_the_graph_has_an_edge_per_dependency_and_names_a_missing_one(tmp_path: Path) -> None:
    (page,) = show(
        tmp_path,
        profiles=[profile("app", depends_on=["db", "model"]), profile("db"), profile("model")],
        status={"workloads": [workload("app"), workload("db")]},
    )["seen"]
    edges = {
        e["attrs"]["data-key"]: text(e)
        for e in elements(page, "graph")
        if e["attrs"].get("data-key", "").startswith("depends:")
    }
    assert edges == {
        "depends:workload:app-1>workload:db-1": "app-1 depends on db",
        "depends:workload:app-1>workload:model": "app-1 depends on model",
    }
    (missing,) = keyed(page, "workload:model", "graph")
    assert missing["attrs"]["data-state"] == "idle"
    assert "Not running" in text(missing)
    (running,) = keyed(page, "workload:db-1", "graph")
    assert running["attrs"]["data-state"] == "running"
    assert "Not running" not in text(running)


def test_a_phone_gets_the_relations_of_the_graph_as_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PHONE", "1")
    (page,) = show(
        tmp_path,
        profiles=[profile("app", depends_on=["db", "model"]), profile("db"), profile("model")],
        status={"workloads": [workload("app"), workload("db")]},
    )["seen"]
    assert not [e for e in elements(page, "graph") if e["tag"].upper() == "SVG"]
    assert keyed(page, "workload:model", "graph") == []
    (app,) = keyed(page, "workload:app-1", "graph")
    for shown in ("app-owner", "app-1", "Running", "1.00 GiB of", "Depends on db-1"):
        assert shown in text(app)
    assert "Depends on model" in text(app)


@pytest.mark.parametrize(
    ("usage", "percent", "measured"),
    [
        ({"gpu0": 2 * GIB, "host": 0}, 3, True),
        ({"gpu0": 0, "host": 0}, 0, True),
        ({"gpu0": 2 * GIB}, 50, False),
        ({}, 50, False),
    ],
)
def test_a_ring_shows_use_only_when_all_of_it_is_measured(
    tmp_path: Path, usage: dict[str, int], percent: int, *, measured: bool
) -> None:
    (page,) = show(
        tmp_path,
        profiles=[profile("db")],
        pool={"domains": ["gpu0", "host"], "capacity_bytes": 64 * GIB},
        status={
            "workloads": [workload("db", charges={"gpu0": 24 * GIB, "host": 8 * GIB}, usage=usage)]
        },
    )["seen"]
    (card,) = keyed(page, "card:db")
    (ring,) = (e for e in walk(card) if e["attrs"].get("class") == "ring")
    assert ring["attrs"]["title"].split("%")[0].endswith(f" {percent}")
    assert ("data-measured" in ring["attrs"]) == measured
    assert ring["attrs"]["title"].endswith("measured" if measured else "as declared")
