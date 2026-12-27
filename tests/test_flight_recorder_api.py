from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI

from ballastd import flightlog
from ballastd.api.auth import AuthConfig, Scope
from ballastd.api.flightrecorder import register_flight_recorder
from ballastd.api.guardviews import register_guard_views
from ballastd.api.hostviews import FlightRecorderResponse
from ballastd.api.server import _require, install_error_handlers, install_gates
from ballastd.config import DriverKind
from tests.asgi import AsgiClient, Resp
from tests.flight_fixture import TICKS, guard_line, line, panic_log, write_log

READ = "r" * 24
NOW = 1_800_000_000.0


def app_for(state_dir: Path, boot: str | None = "new-boot") -> FastAPI:
    app = FastAPI()
    auth = AuthConfig(read_tokens=(READ.encode(),))
    app.state.auth = auth
    register_flight_recorder(
        app, lambda: state_dir, lambda: boot, _require(Scope.READ), clock=lambda: NOW
    )
    install_gates(app, auth)
    install_error_handlers(app)
    return app


def get(app: FastAPI, query: str = "", *, anonymous: bool = False) -> Resp:
    path = f"/flight-recorder{query}"
    client = AsgiClient(app)
    return asyncio.run(client.request("GET", path, token=None if anonymous else READ))


def answer(app: FastAPI, query: str = "") -> Any:
    response = get(app, query)
    assert response.status == 200, response.body
    FlightRecorderResponse.model_validate_json(response.body)
    return response.data


def test_a_token_is_needed(tmp_path: Path) -> None:
    assert get(app_for(tmp_path), anonymous=True).status == 401
    assert get(app_for(tmp_path)).status == 200


def test_the_run_that_ended_badly_is_shown_first(tmp_path: Path) -> None:
    panic_log(tmp_path / "telemetry", now=NOW, clean_after="new-boot")
    data = answer(app_for(tmp_path))
    assert data["state"] == "ok"
    assert [run["end"] for run in data["runs"]] == ["clean", "computer"]
    bad = data["runs"][1]
    assert data["run"] == bad["id"]
    assert (bad["samples"], bad["worst"]) == (TICKS, "critical")
    assert bad["alarms"] > 5
    assert data["before_s"] == 200
    assert data["unreadable_lines"] == 1
    assert data["thinned"] is False
    assert len(data["samples"]) == TICKS
    assert data["samples"][-1]["compressor_percent"] == 100
    assert data["events"][-1]["code"] == "run.ended"
    assert 0 < len(data["programs"]) <= 60
    assert data["programs"][-1]["at"] == bad["last_at"] - 10
    clean = answer(app_for(tmp_path), f"?run={data['runs'][0]['id']}")
    assert clean["before_s"] is None
    assert clean["run"] == data["runs"][0]["id"]


def test_limit_since_and_until(tmp_path: Path) -> None:
    panic_log(tmp_path / "telemetry", now=NOW)
    app = app_for(tmp_path)
    whole = answer(app, "?limit=20")
    assert whole["thinned"] is True
    assert len(whole["samples"]) <= 20
    start = whole["runs"][0]["started_at"]
    part = answer(app, f"?since={start + 100}&until={start + 200}")
    for key in ("samples", "programs", "events"):
        assert all(start + 100 <= item["at"] <= start + 200 for item in part[key])
    assert len(part["samples"]) == 21


@pytest.mark.parametrize(
    "query",
    [
        "?limit=9",
        "?limit=1001",
        "?limit=ten",
        "?run=-1",
        "?since=nan",
        "?until=inf",
        "?since=5&until=4",
        "?other=1",
        "?limit=20&limit=30",
    ],
)
def test_a_wrong_query_is_refused(tmp_path: Path, query: str) -> None:
    response = get(app_for(tmp_path), query)
    assert response.status == 422
    assert response.data["error"]["code"] == "validation_error"
    assert response.data["error"]["details"]


@pytest.mark.parametrize("written", [True, False])
def test_an_unknown_run(tmp_path: Path, written: bool) -> None:
    if written:
        panic_log(tmp_path / "telemetry", now=NOW)
    response = get(app_for(tmp_path), "?run=7")
    assert response.status == 404
    assert response.data["error"]["code"] == "unknown_run"


def test_no_log_is_empty_and_an_unreadable_one_has_failed(tmp_path: Path) -> None:
    assert answer(app_for(tmp_path / "none"))["state"] == "empty"
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "telemetry").write_text("x")
    response = get(app_for(plain))
    assert response.status == 200
    assert response.data["state"] in ("failed", "empty")


def test_a_listing_that_fails_is_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_: Path) -> Any:
        raise PermissionError(str(tmp_path))

    monkeypatch.setattr(Path, "iterdir", refuse)
    assert answer(app_for(tmp_path), "?run=7")["state"] == "failed"
    response = get(app_for(tmp_path))
    assert response.data["state"] == "failed"
    assert tmp_path.name not in response.body.decode()


def test_no_crash_is_claimed_while_a_file_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = tmp_path / "telemetry"
    write_log(logs, [line("start", NOW - 900), line("sample", NOW - 890)], "host.1.jsonl")
    write_log(logs, [line("stop", NOW - 880), line("start", NOW - 60, "new-boot")])
    assert [run["end"] for run in answer(app_for(tmp_path))["runs"]] == ["running", "clean"]
    real = flightlog._read_tail

    def refused(path: Path, budget: int) -> Any:
        if path.name == "host.jsonl":
            raise PermissionError
        return real(path, budget)

    monkeypatch.setattr(flightlog, "_read_tail", refused)
    data = answer(app_for(tmp_path))
    assert [run["end"] for run in data["runs"]] == ["unknown"]
    assert "run.ended" not in [event["code"] for event in data["events"]]


def test_the_log_is_parsed_again_only_when_it_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_log(tmp_path / "telemetry", [line("sample", NOW - 10, "new-boot")])
    reads: list[Path] = []
    real = flightlog.read_log

    def counted(directory: Path, *, guard: Path | None = None) -> flightlog.LogRead:
        reads.append(directory)
        return real(directory, guard=guard)

    monkeypatch.setattr(flightlog, "read_log", counted)
    app = app_for(tmp_path)
    assert answer(app)["runs"][0]["end"] == "running"
    answer(app)
    assert len(reads) == 1
    with path.open("ab") as file:
        file.write((line("stop", NOW - 5, "new-boot") + "\n").encode())
    assert answer(app)["runs"][0]["end"] == "clean"
    assert len(reads) == 2


def test_without_a_boot_id_the_end_is_unknown(tmp_path: Path) -> None:
    write_log(tmp_path / "telemetry", [line("sample", NOW - 10, "new-boot")])
    assert answer(app_for(tmp_path, boot=None))["runs"][0]["end"] == "unknown"


def test_nothing_private_leaves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flightlog, "_private_words", lambda: frozenset({"zelda"}))
    blob = "Q7w8e9r0t1y2u3i4o5p6a7s8d9"
    planted = [
        "/srv/zelda/models",
        "C:\\\\data\\\\zelda",
        "--api-key",
        "hunter2value",
        "192.0.2.7",
        "someone@example.org",
        blob,
        "zelda",
        "Zelda",
        "new-boot",
        "old-boot",
    ]
    processes = [
        {"name": name, "count": 1, "rss_bytes": 1, "kind": name, "argv": [name]}
        for name in (
            "/srv/zelda/models/run --api-key=hunter2value",
            "C:\\data\\zelda\\tool.exe --host 192.0.2.7",
            "someone@example.org",
            blob,
            "Zelda",
            "192.0.2.7",
        )
    ]
    hostile: dict[str, Any] = {
        "argv": ["--api-key=hunter2value"],
        "cwd": "/srv/zelda/models",
        "user": "zelda",
    }
    lines = [
        line("start", NOW - 400, version="/srv/zelda/models"),
        line(
            "sample",
            NOW - 390,
            refusing=True,
            pressure="/srv/zelda/models",
            signals_refusing=["zelda", blob, "--api-key=hunter2value"],
            **hostile,
        ),
        line("programs", NOW - 380, processes=processes, **hostile),
        line(
            "decision",
            NOW - 370,
            event="pause",
            reason="stopped for someone@example.org at 192.0.2.7",
            decision="zelda",
            signals=["/srv/zelda/models", "zelda", blob.lower()],
            zelda_bytes=1,
            api_key=2,
            **hostile,
        ),
        line("decision", NOW - 360, event="zelda.failed"),
        line("decision", NOW - 350, event=blob.lower()),
        line(blob, NOW - 340),
        line("sample", NOW - 330).replace('"darwin"', '"zelda"'),
    ]
    write_log(tmp_path / "telemetry", lines)
    free_text = "/srv/zelda/models for someone@example.org"
    tree = {"name": "/srv/zelda/models/run", "kind": blob, "processes": 1, "memory_bytes": 1}
    write_log(
        tmp_path,
        [
            guard_line("decision", NOW - 385, event="pause", program="zelda", reason=free_text),
            guard_line("decision", NOW - 384, event="zelda", reason=blob),
            guard_line("problem", NOW - 383, reason=free_text),
            guard_line("sample", NOW - 382, level="zelda", trees=[tree, tree | {"name": blob}]),
        ],
        "guard-log.jsonl",
    )
    response = get(app_for(tmp_path))
    assert response.status == 200
    text = response.body.decode()
    for secret in [*planted, tmp_path.name]:
        assert secret.lower() not in text.lower(), secret
    data = response.data
    names = {p["name"] for moment in data["programs"] for p in moment["programs"]}
    assert names == {"hidden", "run"}
    assert any("Reason not shown" in event["reasons"] for event in data["events"])
    assert data["unreadable_lines"] >= 3


@pytest.mark.parametrize(
    ("driver", "state"), [("fake", "empty"), ("demo", "empty"), ("process", "ok")]
)
def test_a_made_up_host_does_not_show_the_log_of_the_real_one(
    tmp_path: Path, driver: DriverKind, state: str
) -> None:
    panic_log(tmp_path / "telemetry", now=NOW)
    app = FastAPI()
    auth = AuthConfig(read_tokens=(READ.encode(),))
    app.state.auth = auth
    register_guard_views(
        app,
        driver=driver,
        state_dir=tmp_path,
        boot=lambda: "new-boot",
        reader=_require(Scope.READ),
    )
    install_gates(app, auth)
    install_error_handlers(app)
    data = answer(app)
    assert data["state"] == state
    assert bool(data["runs"]) is (state == "ok")
