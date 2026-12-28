"""What the shipped GUI script shows for a scripted daemon.

Assertions use ids, ``data-*`` attributes, visible texts, ``disabled``/``title`` and the
requests sent, never classes or positions, so that they survive a change of looks.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.auth import browser_refusal
from ballastd.autosettings import SETTINGS, AutoSettings
from ballastd.ownership import OwnershipSettings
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


def test_the_dashboard_script_never_names_the_token_file() -> None:
    script = files("ballastd").joinpath("web", "app.js").read_text("utf-8")
    assert "ballastd.env" not in script
    assert '$("unlock-help").textContent = `${CONTROL_HELP} ' in script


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
    assert "tray" in explanation
    assert "Open dashboard" in explanation
    assert "6-digit number" in explanation
    assert "ballastd.env" not in explanation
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
            "items": [["app-1", "held by App owner"], ["gone-1"]],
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
        {"tone": "stop", "heading": "Will stop (1)", "items": [["db-1", "held by Db owner"]]},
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
        profiles=[profile(HOSTILE, depends_on=[needed], description=f"What {HOSTILE}")],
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
    assert f"What {HOSTILE}" in cards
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
    for shown in ("Held by App owner", "app-1", "Running", "1.00 GiB of", "Depends on db-1"):
        assert shown in text(app)
    assert "Depends on model (not running)" in text(app)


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


def test_a_card_says_what_the_workload_is_only_if_that_is_known(tmp_path: Path) -> None:
    (page,) = show(
        tmp_path, profiles=[profile("known", description="Turns speech into text."), profile("new")]
    )["seen"]
    (known,), (new,) = (keyed(page, f"card:{name}", "cards") for name in ("known", "new"))
    assert "Turns speech into text." in text(known)
    assert not [e for e in walk(new) if e["attrs"].get("data-key") == "what"]


@pytest.mark.parametrize(
    ("headroom", "shown", "limit_at", "line_at"),
    [(11, "13.00 GiB", 11.7, 46.2), (-4, "28.00 GiB", 23.7, 4.0)],
)
def test_the_chart_of_a_pool_shows_what_is_taken_against_the_limit(
    tmp_path: Path, headroom: int, shown: str, limit_at: float, line_at: float
) -> None:
    pool = {"capacity_bytes": 24 * GIB, "headroom_bytes": headroom * GIB, "floor_bytes": 2 * GIB}
    seen = show(tmp_path, pool=pool, steps=[["wait"], ["wait"]])["seen"]
    (chart,) = (e for e in elements(seen[-1], "pools") if e["attrs"].get("class") == "hero-chart")
    assert f"In use or promised {shown}" in text(chart)
    assert "Limit 22.00 GiB" in text(chart)
    (mark,) = (e for e in walk(chart) if e["attrs"].get("class") == "spark-mark")
    (line,) = (e for e in walk(chart) if e["attrs"].get("class") == "spark-line")
    assert float(mark["attrs"]["d"].split()[2]) == pytest.approx(limit_at)
    assert float(line["attrs"]["d"].split()[2]) == pytest.approx(line_at)


def test_a_pool_of_unknown_size_has_no_percentage(tmp_path: Path) -> None:
    (page,) = show(
        tmp_path,
        profiles=[profile("db")],
        pool={"capacity_bytes": None},
        status={"workloads": [workload("db")]},
    )["seen"]
    (card,) = keyed(page, "card:db")
    (ring,) = (e for e in walk(card) if e["attrs"].get("class") == "ring")
    assert "%" not in text(ring) + ring["attrs"]["title"]
    assert "not measured" in ring["attrs"]["title"]


IDLE = {"state": "idle", "last_used_s": 1920.0, "reclaimable": True, "reason": None}
BUSY = {"state": "in_use", "last_used_s": 2.0, "reclaimable": False, "reason": None}
UNKNOWN = {
    "state": "unknown",
    "last_used_s": None,
    "reclaimable": False,
    "reason": "it reports no figures",
}
OPTIMISE_PLAN = {
    "plan_id": "opt-1",
    "expires_in_s": 300.0,
    "reclaim": [
        {
            "workload_id": "db-1",
            "owner": "db-owner",
            "idle_s": 1920.0,
            "frees": {"unified": 20 * GIB},
            "dependants": ["app-1"],
        }
    ],
    "frees": {"unified": 20 * GIB},
    "kept": [{"workload_id": "app-1", "reason": "in use"}],
}
APPLIED: dict[str, Any] = {"stopped": ["db-1"], "skipped": [], "failed": []}


def optimising(tmp_path: Path, access: str, plan: Any, *steps: Any, reply: Any = None) -> Any:
    return show(
        tmp_path,
        about={"access": access},
        profiles=[profile("db"), profile("app"), profile("other")],
        status={
            "workloads": [
                workload("db", use=IDLE),
                workload("app", use=BUSY),
                workload("other", use=UNKNOWN),
            ]
        },
        replies=[[200, plan], [200, reply or APPLIED]],
        steps=[["click", "optimise"], *steps],
    )


def test_each_card_says_whether_it_is_used(tmp_path: Path) -> None:
    page = optimising(tmp_path, "control", OPTIMISE_PLAN)["seen"][0]
    uses = {e["attrs"]["data-use"]: e for e in elements(page, "cards") if "data-use" in e["attrs"]}
    assert text(uses["idle"]) == "Idlelast used 32 min 0 s agoOptimise can free its memory"
    assert text(uses["in_use"]) == "In uselast used 2 s ago"
    assert text(uses["unknown"]) == "Use not knownit reports no figures"
    assert page["optimise"]["text"] == "Optimise (1 idle)"


@pytest.mark.parametrize("answer", ["confirm-ok", "confirm-cancel"])
def test_optimise_shows_the_plan_and_applies_only_what_was_approved(
    tmp_path: Path, answer: str
) -> None:
    result = optimising(tmp_path, "control", OPTIMISE_PLAN, ["click", answer])
    _, asked, done = result["seen"]
    assert asked["dialog"]["title"] == "Your memory is healthy"
    assert asked["dialog"]["groups"] == [
        {
            "tone": "stop",
            "heading": "Can be freed now: 20.00 GiB of unified (1)",
            "items": [
                ["db-1", "idle for 32 min 0 s, held by Db owner", "frees 20.00 GiB of unified"]
            ],
        },
        {
            "tone": "keep",
            "heading": "Keeps running, but may stop working (1)",
            "items": [["app-1", "held by App owner"]],
        },
    ]
    assert "Why the rest stays (1)" in text(asked["areas"]["confirm-more"])
    assert "app: in use" in text(asked["areas"]["confirm-more"])
    sent = [(call["path"], call["body"]) for call in result["calls"]]
    order = ("optimise/apply", {"plan_id": "opt-1"})
    assert sent == [("optimise/plan", None), *([order] if answer == "confirm-ok" else [])]
    assert ("Evicted db-1." in text(done["areas"]["notices"])) == (answer == "confirm-ok")


@pytest.mark.parametrize(
    ("access", "plan", "shown"),
    [
        ("read", OPTIMISE_PLAN, "Nothing stops."),
        (
            "control",
            {**OPTIMISE_PLAN, "plan_id": None, "reclaim": [], "frees": {}},
            "Nothing to do",
        ),
    ],
)
def test_a_plan_that_cannot_be_applied_is_only_shown(
    tmp_path: Path, access: str, plan: Any, shown: str
) -> None:
    result = optimising(tmp_path, access, plan, ["click", "confirm-cancel"])
    before, asked, _ = result["seen"]
    assert before["optimise"]["disabled"] is False
    assert (asked["dialog"]["title"], asked["dialog"]["action"]) == (
        "Your memory is healthy",
        None,
    )
    assert shown in asked["dialog"]["text"] + text(asked["areas"]["confirm-more"])
    assert [call["path"] for call in result["calls"]] == ["optimise/plan"]


def test_a_partly_failed_optimise_says_everything(tmp_path: Path) -> None:
    reply = {
        "stopped": ["db-1"],
        "skipped": [{"workload_id": "app-1", "reason": "in use"}],
        "failed": [{"workload_id": "other-1", "reason": "unproven"}],
    }
    result = optimising(tmp_path, "control", OPTIMISE_PLAN, ["click", "confirm-ok"], reply=reply)
    shown = text(result["seen"][-1]["areas"]["notices"])
    for expected in ("Evicted db-1.", "app-1: in use", "other-1: unproven"):
        assert expected in shown


@pytest.mark.parametrize("outcome", ["skipped", "failed"])
def test_optimise_says_what_it_did_not_free(tmp_path: Path, outcome: str) -> None:
    kept: dict[str, Any] = {"stopped": [], "skipped": [], "failed": []}
    kept[outcome] = [{"workload_id": "db-1", "reason": "because"}]
    result = optimising(tmp_path, "control", OPTIMISE_PLAN, ["click", "confirm-ok"], reply=kept)
    shown = text(result["seen"][-1]["areas"]["notices"])
    assert "db-1: because" in shown
    assert "Evicted" not in shown


ENDED = [200, {"state": "stopped", "workload_id": "db-1"}]
DRAINED = [200, {"ok": True, "stopped_workloads": ["db-1"], "released_reservations": []}]
CONFIRMED = {
    "drain": (["click", "drain"], DRAINED, [("POST", "drain")]),
    "lease": (["press", "release:lease-db-1"], ENDED, [("DELETE", "leases/lease-db-1")]),
    "reservation": (
        ["press", "release-reservation:rsv-1"],
        [200, {}],
        [("DELETE", "reservations/rsv-1")],
    ),
    "reserve": (
        ["reserve", {"gib": 1, "evict": True}],
        [200, {"reservation": {"reservation_id": "rsv-2", "bytes": GIB}, "evicted": []}],
        [("POST", "reservations")],
    ),
}


@pytest.mark.parametrize("what", CONFIRMED)
@pytest.mark.parametrize("answer", ["confirm-ok", "confirm-cancel"])
def test_nothing_is_sent_before_the_dialog_is_approved(
    tmp_path: Path, what: str, answer: str
) -> None:
    step, reply, calls = CONFIRMED[what]
    given = {**busy_daemon("control"), "replies": [reply]}
    asked_only = show(tmp_path, **given, steps=[step])
    assert asked_only["seen"][-1]["dialog"]["open"]
    assert asked_only["calls"] == []
    result = show(tmp_path, **given, steps=[step, ["click", answer]])
    sent = [(call["method"], call["path"]) for call in result["calls"]]
    assert sent == (calls if answer == "confirm-ok" else [])


def test_the_drain_dialog_lists_what_is_held_now(tmp_path: Path) -> None:
    given = busy_daemon("control")
    lease = {**given["status"]["leases"][0], "lease_id": "lease-new", "workload_id": "new-1"}
    steps = [["statusBecomes", {"leases": [lease]}], ["click", "drain"]]
    page = show(tmp_path, **given, steps=steps)["seen"][-1]
    assert [group["items"] for group in page["dialog"]["groups"]] == [
        [["new-1", "held by Db owner"]],
        [["rsv-1", "1.00 GiB, held by Me"]],
    ]


def test_a_drain_sends_what_was_approved_and_says_if_there_is_more(tmp_path: Path) -> None:
    error = {"code": "drain_not_approved", "message": "x", "details": []}
    steps = [["click", "drain"], ["statusBecomes", {"leases": []}], ["click", "confirm-ok"]]
    result = show(
        tmp_path, **busy_daemon("control"), replies=[[409, {"error": error}]], steps=steps
    )
    (call,) = result["calls"]
    assert call["body"] == {"close": False, "approved": ["lease-db-1", "rsv-1"]}
    assert "Nothing was drained" in text(result["seen"][-1]["areas"]["notices"])


def test_a_lost_connection_says_why_in_words_that_do_not_change(tmp_path: Path) -> None:
    steps = [["offline", ""], ["wait", 60], ["click", "refresh"], ["autoRefresh", False]]
    _, lost, _, later, paused = show(tmp_path, steps=steps)["seen"]
    assert lost["unreachable"]["hidden"] is False
    assert "did not answer" in lost["unreachable"]["text"]
    assert "keeps trying" in lost["unreachable"]["text"]
    assert later["unreachable"] == lost["unreachable"]
    assert "keeps trying" not in paused["unreachable"]["text"]


def lines(page: dict[str, Any]) -> list[str]:
    found = [e for e in elements(page, "pools") if e["attrs"].get("class") == "spark-line"]
    return [str(e["attrs"]["d"]) for e in found]


@pytest.mark.parametrize("old", [{"sweep_stale": True}, {"last_sweep_error": "no answer"}])
def test_figures_that_were_not_measured_again_make_no_history(
    tmp_path: Path, old: dict[str, Any]
) -> None:
    given = {"steps": [["wait", 3], ["click", "refresh"]]}
    (fresh,) = lines(show(tmp_path, **given)["seen"][-1])
    assert fresh.count("L") >= 2
    before, *_, after = show(tmp_path, steps=[["statusBecomes", old], *given["steps"]])["seen"]
    assert lines(before)[0].count("L") == lines(after)[0].count("L")


def test_a_gap_in_the_history_is_not_drawn_as_a_line(tmp_path: Path) -> None:
    steps = [["wait", 60], ["click", "refresh"], ["click", "refresh"]]
    before, *_, after = show(tmp_path, steps=steps)["seen"]
    assert lines(before)[0].count("M") == 1
    assert lines(after)[0].count("M") == 2


def test_the_history_ends_with_the_session(tmp_path: Path) -> None:
    before, after = show(tmp_path, steps=[["click", "clear-token"]])["seen"]
    assert lines(before)
    assert lines(after) == []


def test_the_summary_adds_up_what_is_known(tmp_path: Path) -> None:
    activity = {
        "host": NO_HOST,
        "workloads": [
            figures(generated_tokens_per_s=40.0, requests_running=2, requests_waiting=1),
            figures(workload_id="app-1", generated_tokens_per_s=8.5, requests_running=1),
        ],
    }
    (page,) = show(
        tmp_path,
        profiles=[profile("db"), profile("app"), profile("other")],
        pool={"headroom_bytes": 16 * GIB},
        status={"workloads": [workload("db"), workload("app", "starting")]},
        activity=activity,
    )["seen"]
    shown = {name: text(keyed(page, name, "summary")[0]) for name in SUMMARY}
    assert "Room for new work" in shown["headroom"]
    assert "60.00GiB" in shown["headroom"]
    assert "93% of memory" in shown["headroom"]
    assert "64.00 GiB free now, of 64.00 GiB" in shown["headroom"]
    assert shown["loaded"].endswith("1running1 starting · 1 not running")
    assert "Healthy" in shown["health"]
    assert "48.5" in shown["throughput"]
    assert "3 requests running" in shown["throughput"]


SUMMARY = ("headroom", "loaded", "health", "throughput")


def test_the_summary_leaves_out_what_is_not_measured(tmp_path: Path) -> None:
    unmeasured = dict.fromkeys(("admissible_bytes", "headroom_bytes", "capacity_bytes"))
    (page,) = show(tmp_path, pool=unmeasured)["seen"]
    assert keyed(page, "throughput", "summary") == []
    (headroom,) = keyed(page, "headroom", "summary")
    assert "not measured" in text(headroom)
    assert "%" not in text(headroom)
    (health,) = keyed(page, "health", "summary")
    assert text(health).endswith("Unknown room: unified")


HEALTH_SCRIPT = """
const { pathToFileURL } = await import("node:url");
const { readFileSync } = await import("node:fs");
const [script, name] = process.argv.slice(2);
const given = readFileSync(0, "utf-8");
const element = () => ({
  attributes: new Map(),
  children: [],
  setAttribute(name, value) { this.attributes.set(name, value); },
  append(...added) { this.children.push(...added); },
});
globalThis.document = { createElement: element, createElementNS: element };
const { summary } = await import(new URL(name, pathToFileURL(script)).href);
const { pools, alerts } = JSON.parse(given);
const status = { pools, workloads: [], endings: [], reservations: [], leases: [] };
const cards = summary(status, [], null, "amber", alerts);
const card = cards.find((each) => each.attributes.get("data-key") === "health");
const line = card.children.find((each) => each.attributes?.get("class") === "summary-text");
console.log(JSON.stringify({ text: line.children.join("") }));
"""


@pytest.fixture
def health_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """The text of the health card for several pools, which the scripted daemon does not have."""
    harness = tmp_path / "health.mjs"
    harness.write_text(HEALTH_SCRIPT, "utf-8")
    monkeypatch.setattr("tests.test_webui.HARNESS", harness)

    def read(pools: dict[str, dict[str, Any]], alerts: Sequence[str] = ()) -> str:
        shown = [{"pool": name, **pool} for name, pool in pools.items()]
        given = json.dumps({"pools": shown, "alerts": alerts})
        return str(run_script(tmp_path, "visual.js", given)["text"])

    return read


LOW_POOL = {"headroom_bytes": 5 * GIB // 4, "capacity_bytes": 16 * GIB}
UNKNOWN_POOL: dict[str, Any] = {"headroom_bytes": None, "capacity_bytes": 16 * GIB}
ROOMY_POOL = {"headroom_bytes": 8 * GIB, "capacity_bytes": 16 * GIB}


@pytest.mark.parametrize(
    ("pools", "words"),
    [
        ({"vram": LOW_POOL}, "Low room: vram (1.2 GiB, 7.8%)"),
        ({"vram": UNKNOWN_POOL}, "Unknown room: vram"),
        ({"vram": UNKNOWN_POOL, "ram": UNKNOWN_POOL}, "Unknown room: vram, ram"),
        (
            {"vram": LOW_POOL, "ram": {"headroom_bytes": 0, "capacity_bytes": GIB}},
            "Low room: vram (1.2 GiB, 7.8%), ram (0.0 GiB, 0.0%)",
        ),
        (
            {"vram": UNKNOWN_POOL, "ram": LOW_POOL, "other": ROOMY_POOL},
            "Low room: ram (1.2 GiB, 7.8%) \u00b7 Unknown room: vram",
        ),
        (
            {"vram": {"headroom_bytes": -GIB, "capacity_bytes": 10 * GIB}},
            "Low room: vram (\u22121.0 GiB, \u221210.0%)",
        ),
        (
            {"vram": {"headroom_bytes": 999 * GIB // 100, "capacity_bytes": 100 * GIB}},
            "Low room: vram (9.9 GiB, 9.9%)",
        ),
        ({"vram": {"headroom_bytes": 0, "capacity_bytes": 0}}, "Every pool has room"),
        ({"vram": ROOMY_POOL}, "Every pool has room"),
    ],
)
def test_the_summary_tells_low_room_from_unknown_room(
    health_text: Callable[..., str], pools: dict[str, dict[str, Any]], words: str
) -> None:
    assert health_text(pools) == words


@pytest.mark.parametrize(
    "pools", [{"vram": LOW_POOL}, {"vram": UNKNOWN_POOL}, {"vram": LOW_POOL, "ram": UNKNOWN_POOL}]
)
def test_alerts_and_settling_come_before_the_room(
    health_text: Callable[..., str], pools: dict[str, dict[str, Any]]
) -> None:
    assert health_text(pools, alerts=["Pool vram is overcommitted."]) == (
        "Pool vram is overcommitted."
    )
    settling = {name: {**pool, "level": "settling"} for name, pool in pools.items()}
    assert health_text(settling) == (
        "The last reading was incomplete. The figures settle with the next one."
    )


def test_the_summary_counts_the_alerts(tmp_path: Path) -> None:
    (page,) = show(tmp_path, ready=NOT_READY)["seen"]
    (health,) = keyed(page, "health", "summary")
    assert "1 alert" in text(health)
    assert "recovering" in text(health)


def test_no_name_in_the_graph_is_cut(tmp_path: Path) -> None:
    long = "a-model-with-a-very-long-name-that-no-node-could-hold-in-one-line-x"
    (page,) = show(
        tmp_path,
        profiles=[profile(long)],
        status={"workloads": [workload(long, owner="o" * 63)]},
    )["seen"]
    holder = ("holder:" + "o" * 63, "O" + "o" * 62)
    for key, name in ((f"workload:{long}-1", f"{long}-1"), holder):
        (node,) = keyed(page, key, "graph")
        lines = [text(e) for e in walk(node) if e["tag"].upper() == "TEXT"]
        assert "".join(lines[:-1]) == name
        assert max(map(len, lines)) <= 25
    assert "\u2026" not in text(page["areas"]["graph"])


def test_header_and_verified_unlock(tmp_path: Path) -> None:
    pages = show(
        tmp_path,
        unlock=True,
        about={"access": "read"},
        status={"display_name": "Test host"},
        pool={"capacity_bytes": 12 * GIB},
        steps=[["unlock", mode] for mode in ("read", "list", "race", "close", "control")],
    )["seen"]
    assert pages[0]["machine"] == "Test host · 12.00 GiB total"
    for page in pages[:-1]:
        assert page["access"].startswith("Read only")
        assert page["drain"]["disabled"]
        assert not page["replaced"]
    for page in pages[1:4]:
        assert "BALLASTD_MUTATE_TOKEN" in page["unlockError"]
    assert pages[-1]["access"] == "Full control"
    assert pages[-1]["replaced"]
    assert not pages[-1]["drain"]["disabled"]


def test_unknown_usage_explains_metrics(tmp_path: Path) -> None:
    plan = {
        **OPTIMISE_PLAN,
        "reclaim": [],
        "frees": {},
        "kept": [
            {"workload_id": "db-1", "reason": "not known to be idle: no signal"},
            {"workload_id": "app-1", "reason": "in use"},
        ],
    }
    result = optimising(tmp_path, "read", plan, ["click", "confirm-cancel"])
    dialog = result["seen"][1]["dialog"]
    assert dialog["title"] == "Your memory is healthy"
    assert "Use not known for 1" in dialog["text"]
    assert "[workloads.metrics]" in dialog["text"]
    assert dialog["action"] is None


@pytest.mark.parametrize("answer", ["confirm-ok", "confirm-cancel"])
def test_auto_optimise_requires_confirmation(tmp_path: Path, answer: str) -> None:
    result = show(
        tmp_path,
        about={"access": "control"},
        status={"auto_optimise": "off"},
        steps=[["autoMode", "balanced"], ["click", answer]],
    )
    assert "10%" in result["seen"][1]["dialog"]["text"]
    sent = [(call["path"], call["body"]) for call in result["calls"]]
    assert sent == ([("optimise/auto", {"mode": "balanced"})] if answer == "confirm-ok" else [])


def test_auto_optimise_names_what_it_would_stop_now(tmp_path: Path) -> None:
    idle = {"state": "idle", "reclaimable": True, "last_used_s": 900.0, "reason": None}
    result = show(
        tmp_path,
        about={"access": "control"},
        pool={"admissible_bytes": 2 * GIB},
        status={"auto_optimise": "off", "workloads": [workload("qwen-1", use=idle)]},
        steps=[["autoMode", "balanced"], ["click", "confirm-cancel"]],
    )
    asked = result["seen"][1]["dialog"]["text"]
    assert "can stop soon: qwen" in asked
    assert "does not start a stopped workload again" in asked


@pytest.mark.parametrize(("state", "shown"), [("starting", False), ("running", True)])
def test_a_server_that_is_still_loading_does_not_look_broken(
    tmp_path: Path, state: str, shown: bool
) -> None:
    raw = "readiness probe http://127.0.0.1:8000/health: ConnectionResetError: [Errno 104]"
    result = show(tmp_path, status={"workloads": [workload("qwen-1", state=state, readiness=raw)]})
    cards = text(result["seen"][0]["areas"]["cards"])
    assert ("ConnectionResetError" in cards) is shown
    assert ("normal while it loads" in cards) is not shown


def tuning(**values: Any) -> dict[str, Any]:
    current = {**AutoSettings().model_dump(), **values}
    rows = [
        {
            "name": name,
            "label": each.label,
            "help": each.help,
            "unit": each.unit,
            "value": current[name],
            "source": "saved" if name in values else "default",
            "fallback": each.default,
            "default": each.default,
            "minimum": each.low,
            "maximum": each.high,
        }
        for name, each in SETTINGS.items()
    ]
    return {"mode": "off", "problem": None, "settings": rows}


def advanced(tmp_path: Path, *steps: Any, access: str = "control", **more: Any) -> Any:
    return show(
        tmp_path,
        about={"access": access},
        status={"auto_optimise": "off", "auto_settings": AutoSettings().model_dump()},
        tuning=tuning(),
        steps=[["advanced"], *steps],
        **more,
    )


def test_every_setting_is_under_advanced_with_its_range(tmp_path: Path) -> None:
    closed, opened = advanced(tmp_path)["seen"]
    assert "Act below" not in text(closed["areas"]["auto-tuning"])
    inputs = {
        e["attrs"]["data-tune"]: e["attrs"]
        for e in elements(opened, "auto-tuning")
        if "data-tune" in e["attrs"]
    }
    assert set(inputs) == set(SETTINGS)
    for name, each in SETTINGS.items():
        assert (float(inputs[name]["min"]), float(inputs[name]["max"])) == (each.low, each.high)
        assert each.help in text(opened["areas"]["auto-tuning"])
    (save,) = keyed(opened, "save", "auto-tuning")
    assert "disabled" in save["attrs"]


def test_a_changed_setting_is_saved_and_only_that_one(tmp_path: Path) -> None:
    result = advanced(
        tmp_path,
        ["tune", ["tune", "cooldown_s", "60"]],
        ["tune", ["slide", "stops_per_pass", "200"]],
        ["tuned", "save"],
        replies=[[200, tuning(cooldown_s=60, stops_per_pass=10)]],
    )
    _, _, _, changed, saved = result["seen"]
    assert "Save 2 changes" in text(changed["areas"]["auto-tuning"])
    assert [(c["path"], c["body"]) for c in result["calls"]] == [
        ("optimise/settings", {"cooldown_s": 60, "stops_per_pass": 10})
    ]
    assert "Back to 120 s" in text(saved["areas"]["auto-tuning"])
    assert "Not saved" not in text(saved["areas"]["auto-tuning"])


@pytest.mark.parametrize("value", ["", "5", "86401", "soon"])
def test_a_value_that_is_not_allowed_cannot_be_saved(tmp_path: Path, value: str) -> None:
    result = advanced(tmp_path, ["tune", ["tune", "cooldown_s", value]], ["tuned", "save"])
    page = result["seen"][2]
    assert "Use a number from 10 to 86400 seconds." in text(page["areas"]["auto-tuning"])
    assert "disabled" in keyed(page, "save", "auto-tuning")[0]["attrs"]
    assert result["calls"] == []


def test_a_draft_outlasts_a_refresh_and_undo_drops_it(tmp_path: Path) -> None:
    result = advanced(
        tmp_path, ["tune", ["tune", "cooldown_s", "60"]], ["click", "refresh"], ["tuned", "undo"]
    )
    assert "Not saved" in text(result["seen"][3]["areas"]["auto-tuning"])
    assert "Not saved" not in text(result["seen"][4]["areas"]["auto-tuning"])
    assert result["calls"] == []


def test_a_read_token_sees_the_settings_but_changes_nothing(tmp_path: Path) -> None:
    result = advanced(tmp_path, ["tuned", "save"], access="read")
    page = result["seen"][1]
    for element in elements(page, "auto-tuning"):
        if element["tag"] in ("INPUT", "BUTTON"):
            assert "disabled" in element["attrs"]
    assert result["calls"] == []


def test_the_warning_names_the_changed_figures(tmp_path: Path) -> None:
    settings = AutoSettings(balanced_room_percent=12.5, cooldown_s=600, stops_per_pass=3)
    result = show(
        tmp_path,
        about={"access": "control"},
        status={"auto_optimise": "off", "auto_settings": settings.model_dump()},
        steps=[["autoMode", "balanced"]],
    )
    asked = result["seen"][1]["dialog"]["text"]
    assert "below 12.5% for 45 s" in asked
    assert "up to 3 idle workloads" in asked
    assert "at least 10 min" in asked


def test_an_answer_for_an_ended_session_does_not_touch_the_next_one(tmp_path: Path) -> None:
    result = advanced(
        tmp_path,
        ["tune", ["tune", "cooldown_s", "60"]],
        ["heldBack", True],
        ["tuned", "save"],
        ["click", "clear-token"],
        ["login", "a" * 24],
        ["advanced"],
        ["tune", ["tune", "stops_per_pass", "4"]],
        ["heldBack", False],
        replies=[[200, tuning(cooldown_s=60)]],
    )
    shown = text(result["seen"][-1]["areas"]["auto-tuning"])
    assert "Save 1 change" in shown
    assert "Back to 120 s" not in shown


def test_a_value_put_back_by_hand_is_no_draft_and_new_figures_are_read(tmp_path: Path) -> None:
    result = advanced(
        tmp_path,
        ["tune", ["tune", "cooldown_s", "60"]],
        ["tune", ["tune", "cooldown_s", "120"]],
        ["tuningBecomes", tuning(cooldown_s=77)],
        ["advanced"],
    )
    assert "Back to 120 s" in text(result["seen"][-1]["areas"]["auto-tuning"])


@pytest.mark.parametrize(("button", "names"), [("reset", ["cooldown_s"]), ("all", list(SETTINGS))])
def test_a_reset_asks_for_the_file_or_the_default(
    tmp_path: Path, button: str, names: list[str]
) -> None:
    result = advanced(
        tmp_path,
        ["tuningBecomes", tuning(cooldown_s=60)],
        ["advanced"],
        ["tuned", button],
        replies=[[200, tuning()]],
    )
    assert [c["body"] for c in result["calls"]] == [dict.fromkeys(names)]
    assert "Back to" not in text(result["seen"][-1]["areas"]["auto-tuning"])


def test_an_older_daemon_has_no_advanced_settings_but_still_a_warning(tmp_path: Path) -> None:
    result = show(
        tmp_path,
        about={"access": "control"},
        status={"auto_optimise": "off"},
        steps=[["autoMode", "balanced"]],
    )
    assert not result["seen"][0]["areas"]["auto-tuning"]["children"]
    assert "below 10% for 45 s" in result["seen"][1]["dialog"]["text"]


def ownership(**changed: Any) -> dict[str, Any]:
    settings = OwnershipSettings().model_dump(mode="json")
    sources = {name: "saved" if name in changed else "default" for name in settings}
    return {"settings": {**settings, **changed}, "sources": sources, "problem": None}


COVERAGE = {
    "active": 1,
    "identified": 1,
    "attributed": 0,
    "measured": 0,
    "created_since_start": 1,
    "identified_since_start": 1,
    "attributed_since_start": 0,
}


def owning(tmp_path: Path, *steps: Any, access: str = "control", **more: Any) -> Any:
    given = busy_daemon(access)
    (held,) = given["status"]["reservations"]
    who = {"thread_id": "t" * 60, "run_id": None, "job_id": "job-7", "command": "pytest"}
    given["status"]["reservations"] = [{**held, "identity": who, "identified": True}]
    given["status"]["reservation_coverage"] = COVERAGE
    return show(tmp_path, **given, ownership=ownership(), steps=[["owners"], *steps], **more)


def test_a_reservation_shows_who_it_is_for(tmp_path: Path) -> None:
    page = owning(tmp_path)["seen"][0]
    row = text(page["areas"]["reservations"])
    assert "Job job-7" in row
    assert "Program pytest" in row
    assert any(
        e["attrs"].get("title") == "Thread: " + "t" * 60 for e in elements(page, "reservations")
    )
    assert "1 of 1 say who they are for" in text(page["areas"]["reservations-coverage"])
    given = busy_daemon("control")
    given["status"]["reservations"][0]["identity"] = {"pid": 7}
    unsaid = show(tmp_path, **given)["seen"][0]
    assert "Did not say" in text(unsaid["areas"]["reservations"])
    older = show(tmp_path, **busy_daemon("control"))["seen"][0]
    assert "Did not say" not in text(older["areas"]["reservations"])
    assert text(older["areas"]["reservations-coverage"]) == ""


def test_owner_settings_are_changed_in_the_dashboard(tmp_path: Path) -> None:
    result = owning(
        tmp_path,
        ["own", ["required", True]],
        ["own", ["thread_env", "T3CODE_THREAD_ID, MINE"]],
        ["owned", "save"],
        ["owned", "all"],
        replies=[
            [200, ownership(required=True, thread_env=["T3CODE_THREAD_ID", "MINE"])],
            [200, ownership()],
        ],
    )
    assert "Save 2 changes" in text(result["seen"][3]["areas"]["owner-settings"])
    assert [(c["path"], c["body"]) for c in result["calls"]] == [
        ("ownership", {"required": True, "thread_env": ["T3CODE_THREAD_ID", "MINE"]}),
        ("ownership", dict.fromkeys(OwnershipSettings.model_fields)),
    ]
    assert "Changed" in text(result["seen"][4]["areas"]["owner-settings"])


def test_owner_settings_refuse_wrong_names_and_read_tokens(tmp_path: Path) -> None:
    wrong = owning(tmp_path, ["own", ["run_env", "MY-RUN"]], ["owned", "save"])
    assert "cannot be the name of a variable" in text(wrong["seen"][2]["areas"]["owner-settings"])
    assert wrong["calls"] == []
    page = owning(tmp_path, access="read")["seen"][1]
    for element in elements(page, "owner-settings"):
        if element["tag"] in ("INPUT", "BUTTON"):
            assert "disabled" in element["attrs"]
