"""``ballast bench`` and ``ballast tune``: settings, raw data, proposals and every surface."""

from __future__ import annotations

import asyncio
import getpass
import hashlib
import json
import logging
import re
import subprocess
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from hypothesis import given
from hypothesis import strategies as st

from ballastd import hostos
from ballastd.advancedsettings import (
    SETTINGS,
    AdvancedBook,
    AdvancedSettings,
    AdvancedSettingsChange,
)
from ballastd.api import service as service_module
from ballastd.api.auth import AuthConfig
from ballastd.api.bench import Benchmarks, _output
from ballastd.api.runtime import ServerSettings
from ballastd.api.server import create_app
from ballastd.bench import measure
from ballastd.bench.measure import BenchJob, run_bench
from ballastd.bench.private import module_command
from ballastd.bench.result import (
    RAW_NAME,
    RESULT_NAME,
    BenchResult,
    Machine,
    PoolSpan,
    Span,
    figure,
    latest_run,
    load_run,
    machine_class,
    output_folder,
    read_result,
    user_output_folder,
)
from ballastd.bench.tune import PoolNow, TunePlan, configured_pools, propose
from ballastd.cli import main
from ballastd.client import ApiError, ApiResponse, BallastClient
from ballastd.config import DaemonConfig
from ballastd.errors import BenchFailed, BenchOutputRefused, BenchResultMissing, BenchResultUnusable
from ballastd.link_scope import operation
from ballastd.orchestrator.optimise import Optimiser
from ballastd.probes.host_memory import native_total_memory
from ballastd.topology import PoolKind, Topology
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import GIB, parse, workload
from tests.test_optimise import MUTATE, READ

REPO = Path(__file__).resolve().parent.parent
HERE = Machine(system="Linux", architecture="x86_64", cpus=8, memory_gib=64)
NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
RUN_ID = "bench-20260101T000000Z-00000000"
MIB = 2**20
SETTINGS_PATH = "/settings/advanced"
REAL_HOME = str(Path.home())
SLEEPER = [sys.executable, "-c", "import time; time.sleep(60)"]


@pytest.fixture(autouse=True)
def _no_user_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOME", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "user"))


def result(
    *,
    run_id: str = RUN_ID,
    at: datetime = NOW,
    machine: Machine = HERE,
    sweep_ms: float | None = 100.0,
    samples: int = 30,
    pools: tuple[PoolSpan, ...] = (),
    commit: Span | None = None,
) -> BenchResult:
    figures = () if sweep_ms is None else (figure("sweep", [sweep_ms] * samples),)
    return BenchResult(
        run_id=run_id,
        started_at=at,
        duration_s=1.0,
        complete=True,
        version="1",
        machine=machine,
        figures=figures,
        pools=pools,
        commit=commit,
        raw_sha256="0" * 64,
    )


def span(swing: int, samples: int = 30, capacity: int = 64 * GIB) -> Span:
    return Span(
        capacity_bytes=capacity,
        samples=samples,
        lowest_bytes=GIB,
        highest_bytes=GIB + swing,
    )


def pool_span(swing: int, samples: int = 30) -> PoolSpan:
    return PoolSpan(pool="unified", kind=PoolKind.UNIFIED, **span(swing, samples).model_dump())


def keep(folder: Path, found: BenchResult) -> Path:
    file = folder / found.run_id / RESULT_NAME
    file.parent.mkdir(parents=True)
    file.write_text(found.model_dump_json(), encoding="utf-8")
    return file


def here_and_now(**fields: Any) -> BenchResult:
    return result(at=datetime.now(UTC), machine=machine_class(), **fields)


@pytest.mark.parametrize(
    ("name", "configured", "changed", "refused"),
    [
        ("bench_time_limit_s", 60.0, 90.0, 4.0),
        ("tune_sweep_percent", 3.0, 7.5, 50.1),
        ("bench_samples", 7, 9, 3),
        ("bench_output_dir", "~/configured", "~/changed", "relative"),
    ],
)
def test_a_setting_of_each_unit_is_saved_and_null_goes_back(
    tmp_path: Path, name: str, configured: Any, changed: Any, refused: Any
) -> None:
    config = parse(tmp_path, advanced={name: configured}).advanced
    book = AdvancedBook(config, tmp_path)
    assert book.source(name) == "config"
    book.change(AdvancedSettingsChange.model_validate({name: changed}))
    again = AdvancedBook(config, tmp_path)
    assert (getattr(again.current, name), again.source(name)) == (changed, "saved")
    again.change(AdvancedSettingsChange.model_validate({name: None}))
    assert (getattr(again.current, name), again.source(name)) == (configured, "config")
    with pytest.raises(ValueError, match=name):
        AdvancedSettingsChange.model_validate({name: refused})


@pytest.mark.parametrize(
    "folder",
    ["rel/x", "//host/share", "\\\\host\\share", "\\/host/share", "~other/x", "/a\nb", "/a\x00b"],
)
def test_a_folder_that_is_not_a_full_local_path_is_refused(folder: str) -> None:
    with pytest.raises(ValueError, match="full path of a folder on this machine"):
        AdvancedSettings(bench_output_dir=folder)


def test_a_full_path_a_home_path_and_the_default_are_folders(tmp_path: Path) -> None:
    for folder in ("", "~/x", str(tmp_path)):
        assert AdvancedSettings(bench_output_dir=folder).bench_output_dir == folder


def test_the_two_sections_cannot_name_different_intervals(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"differs in \[daemon\] and \[advanced\]"):
        parse(tmp_path, advanced={"sweep_interval_s": 3.0})


@pytest.mark.parametrize("section", ["daemon", "advanced"])
def test_a_copy_of_a_configuration_keeps_its_interval(tmp_path: Path, section: str) -> None:
    data = parse(tmp_path).model_dump(mode="json", exclude={"daemon", "advanced"})
    config = DaemonConfig.model_validate_json(
        json.dumps({**data, section: {"sweep_interval_s": 3.0}})
    )
    for copy in (config.model_dump(), config.model_dump(exclude_unset=True)):
        again = DaemonConfig.model_validate(copy)
        assert again == config
        assert again.daemon.sweep_interval_s == again.advanced.sweep_interval_s == 3.0


def serve_app(
    tmp_path: Path,
    scenario: Callable[[AsgiClient], Awaitable[None]],
    *,
    auth: AuthConfig | None = None,
    advanced: dict[str, Any] | None = None,
) -> None:
    config = parse(
        tmp_path,
        workload("one", 4),
        advanced={"bench_output_dir": str(tmp_path / "bench"), **(advanced or {})},
    )

    async def run() -> None:
        settings = ServerSettings(config=config, driver="fake", auth=auth or AuthConfig())
        async with running(create_app(settings)) as client:
            await scenario(client)

    asyncio.run(run())


async def setting(c: AsgiClient, name: str) -> dict[str, Any]:
    rows = (await c.request("GET", SETTINGS_PATH)).data["settings"]
    found: dict[str, Any] = next(row for row in rows if row["name"] == name)
    return found


def test_a_changed_interval_counts_at_once_and_after_a_restart(tmp_path: Path) -> None:
    async def change(c: AsgiClient) -> None:
        found = await setting(c, "sweep_interval_s")
        assert (found["value"], found["source"]) == (0.05, "config")
        assert c.app.state.runtime.sweep_max_age_s == pytest.approx(5.15)
        done = await c.request("POST", SETTINGS_PATH, {"sweep_interval_s": 1.0})
        assert done.status == 200
        assert c.app.state.runtime.sweep_max_age_s == 8.0

    async def restarted(c: AsgiClient) -> None:
        assert (await setting(c, "sweep_interval_s"))["source"] == "saved"
        assert c.app.state.runtime.sweep_max_age_s == 8.0

    serve_app(tmp_path, change)
    serve_app(tmp_path, restarted)


def test_a_folder_in_the_home_is_shown_short_and_never_audited(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = str(Path.home() / "private-results")

    async def scenario(c: AsgiClient) -> None:
        done = await c.request("POST", SETTINGS_PATH, {"bench_output_dir": folder})
        assert done.status == 200
        shown = (await setting(c, "bench_output_dir"))["value"]
        assert shown.replace("\\", "/") == "~/private-results"

    with caplog.at_level(logging.INFO, logger="ballastd.audit"):
        serve_app(tmp_path, scenario)
    assert "bench_output_dir=changed" in caplog.text
    assert "private-results" not in "".join(
        r.getMessage() for r in caplog.records if r.name == "ballastd.audit"
    )


def test_a_folder_outside_the_home_is_shown_as_it_is(tmp_path: Path) -> None:
    folder = str(Path.home().parent / "somebody-else" / "results")

    async def scenario(c: AsgiClient) -> None:
        done = await c.request("POST", SETTINGS_PATH, {"bench_output_dir": folder})
        assert done.status == 200
        assert (await setting(c, "bench_output_dir"))["value"] == folder

    serve_app(tmp_path, scenario)


def test_the_home_itself_is_shown_as_something_the_setting_takes(tmp_path: Path) -> None:
    async def scenario(c: AsgiClient) -> None:
        for sent in (str(Path.home()), "~/"):
            done = await c.request("POST", SETTINGS_PATH, {"bench_output_dir": sent})
            assert done.status == 200
            assert (await setting(c, "bench_output_dir"))["value"] == "~/"

    serve_app(tmp_path, scenario)


def test_auto_optimise_does_not_wait_out_the_old_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    passes = asyncio.Event()

    async def automatic(_: Optimiser) -> None:
        passes.set()

    monkeypatch.setattr(Optimiser, "automatic", automatic)

    async def scenario(c: AsgiClient) -> None:
        await c.request("POST", SETTINGS_PATH, {"sweep_interval_s": 3600.0})
        await asyncio.sleep(0.2)
        passes.clear()
        await c.request("POST", SETTINGS_PATH, {"sweep_interval_s": 1.0})
        await asyncio.wait_for(passes.wait(), 30)

    serve_app(tmp_path, scenario)


def test_results_are_never_written_into_a_checkout(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / "src" / "ballastd").mkdir(parents=True)
    (checkout / "src" / "ballastd" / "__init__.py").write_text("")
    (checkout / ".git").write_text("gitdir: elsewhere")
    for inside in (checkout, checkout / "results", REPO, REPO / "raw"):
        with pytest.raises(BenchOutputRefused, match="outside the repository"):
            output_folder(str(inside))
    assert output_folder(str(tmp_path / "out")) == (tmp_path / "out").resolve()
    link = tmp_path / "link"
    try:
        link.symlink_to(checkout, target_is_directory=True)
    except OSError:
        return
    with pytest.raises(BenchOutputRefused, match="outside the repository"):
        output_folder(str(link / "results"))


@pytest.mark.parametrize(
    ("windows", "macos", "variable", "fallback"),
    [
        (True, False, "LOCALAPPDATA", "AppData/Local"),
        (False, True, None, "Library/Application Support"),
        (False, False, "XDG_DATA_HOME", ".local/share"),
    ],
)
def test_the_default_folder_is_the_data_folder_of_the_user(
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    windows: bool,
    macos: bool,
    variable: str | None,
    fallback: str,
) -> None:
    monkeypatch.setattr(hostos, "is_windows", lambda: windows)
    monkeypatch.setattr(hostos, "is_macos", lambda: macos)
    home, data = tmp_path / "home", tmp_path / "data"
    usual = home / fallback / "ballastd" / "bench"
    assert user_output_folder({}, home) == usual
    if variable is not None:
        assert user_output_folder({variable: str(data)}, home) == data / "ballastd" / "bench"
        assert user_output_folder({variable: "relative"}, home) == usual
    assert not usual.is_relative_to(REPO)


def real_job(folder: Path, **changes: Any) -> BenchJob:
    capacity = native_total_memory()
    topology = Topology.model_validate(
        {
            "pools": [{"id": "ram", "kind": "ram", "capacity_bytes": capacity, "floor_bytes": 0}],
            "domains": [{"id": "host", "kind": "host", "pool": "ram"}],
        }
    )
    settings = AdvancedSettings(
        bench_output_dir=str(folder),
        bench_samples=5,
        bench_sample_pause_s=0.0,
        bench_requests=5,
        bench_cycles=1,
        bench_starts=1,
        bench_time_limit_s=300.0,
        bench_min_free_bytes=0,
    )
    return BenchJob(settings=settings.model_copy(update=changes), topology=topology)


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> tuple[BenchResult, Path]:
    return run_bench(real_job(tmp_path_factory.mktemp("bench")))


def test_a_run_measures_a_private_daemon_and_keeps_every_value(
    measured: tuple[BenchResult, Path],
) -> None:
    found, folder = measured
    assert (found.complete, found.problems) == (True, ())
    assert not folder.is_relative_to(REPO)
    raw = (folder / RAW_NAME).read_bytes()
    assert found.raw_sha256 == hashlib.sha256(raw).hexdigest()
    assert read_result(folder) == found
    kept = [row for row in map(json.loads, raw.splitlines()) if not row["warmup"]]
    counts = {f.name: f.count for f in found.figures}
    assert counts == {name: sum(row["figure"] == name for row in kept) for name in counts}
    assert {row["figure"] for row in kept} == set(counts)
    once = dict.fromkeys(("daemon_start", "admit", "release", "reserve", "release_reservation"), 1)
    five = dict.fromkeys(
        ("memory_read", "sweep", "get_health", "get_ready", "get_status", "get_profiles"), 5
    )
    assert counts == {**once, **five, "post_plan": 5}


def test_a_run_holds_no_home_user_or_token(measured: tuple[BenchResult, Path]) -> None:
    _, folder = measured
    home = REAL_HOME
    user = getpass.getuser()
    for file in folder.rglob("*"):
        if not file.is_file():
            continue
        text = file.read_text(encoding="utf-8", errors="replace")
        for form in (home, home.replace("\\", "/"), json.dumps(home)[1:-1]):
            assert form not in text, file.name
        if len(user) > 4:
            assert re.search(rf"\b{re.escape(user)}\b", text) is None, file.name
        assert re.search(r"(?<![0-9a-f])[0-9a-f]{48}(?![0-9a-f])", text) is None, file.name


def test_a_second_run_never_overwrites_the_first(measured: tuple[BenchResult, Path]) -> None:
    found, folder = measured
    before = {f.name: f.read_bytes() for f in folder.iterdir()}
    second, other = run_bench(real_job(folder.parent, bench_daemon=False))
    assert other != folder
    assert second.run_id != found.run_id
    assert {f.name: f.read_bytes() for f in folder.iterdir()} == before


def test_the_time_limit_cuts_a_run_short_and_keeps_what_it_has(tmp_path: Path) -> None:
    job = real_job(
        tmp_path / "out",
        bench_daemon=False,
        bench_samples=1000,
        bench_sample_pause_s=0.1,
        bench_time_limit_s=5.0,
    )
    found, folder = run_bench(job)
    assert not found.complete
    assert found.problems == ("probes: cut short by bench_time_limit_s",)
    sweep = found.figure("sweep")
    assert sweep is not None
    assert 0 < sweep.count < 1000
    assert found.raw_sha256 == hashlib.sha256((folder / RAW_NAME).read_bytes()).hexdigest()


def refused_by_the_daemon() -> ApiError:
    body = {"error": {"code": "refused", "message": "no"}}
    return ApiError(ApiResponse(status=409, data=body))


@pytest.mark.parametrize(
    ("failure", "said"),
    [
        (OSError("no"), "daemon: OSError"),
        (refused_by_the_daemon(), "daemon: the private daemon answered refused"),
    ],
)
def test_a_part_that_fails_does_not_lose_the_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception, said: str
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise failure

    monkeypatch.setattr(measure, "_daemon", fail)
    found, folder = run_bench(real_job(tmp_path / "out"))
    assert found.problems == (said,)
    assert found.figure("sweep") is not None
    assert read_result(folder) == found


def test_a_start_that_the_time_limit_ends_is_named_as_cut_short(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def ended(run: Any, *_: object) -> None:
        run.until = 0.0
        raise BenchFailed("the private daemon did not start")

    monkeypatch.setattr(measure, "_daemon", ended)
    found, _ = run_bench(real_job(tmp_path / "out", bench_probes=False))
    assert found.problems == ("daemon: cut short by bench_time_limit_s",)


def test_the_private_daemon_reserves_where_its_workload_is(tmp_path: Path) -> None:
    job = real_job(tmp_path / "out", bench_probes=False)
    full = {
        "id": "card",
        "kind": "vram",
        "capacity_bytes": GIB,
        "floor_bytes": GIB - 1,
        "device": "gpu0",
    }
    topology = job.topology.model_dump(mode="json")
    topology["pools"].insert(0, full)
    topology["domains"].append({"id": "gpu0", "kind": "device", "pool": "card"})
    found, _ = run_bench(job.model_copy(update={"topology": Topology.model_validate(topology)}))
    assert found.problems == ()


def test_the_worker_ends_when_its_daemon_is_gone(tmp_path: Path) -> None:
    job = real_job(
        tmp_path / "out", bench_daemon=False, bench_samples=1000, bench_sample_pause_s=10.0
    )
    with subprocess.Popen(  # noqa: S603
        module_command("ballastd.bench.worker"), stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as worker:
        assert worker.stdin is not None
        try:
            worker.stdin.write(job.model_dump_json().encode() + b"\n")
            worker.stdin.close()
            assert worker.wait(100) == 0
        finally:
            worker.kill()
    assert not list((tmp_path / "out").glob(f"*/{RESULT_NAME}"))


def test_the_worker_process_returns_the_result_it_kept(tmp_path: Path) -> None:
    job = real_job(tmp_path / "out", bench_daemon=False)
    found = asyncio.run(Benchmarks().run(job.settings, job.topology))
    assert found == latest_run(tmp_path / "out")


def test_a_worker_that_prints_no_result_is_a_failed_benchmark() -> None:
    benchmarks = Benchmarks(command=[sys.executable, "-c", "print('garbage')"])
    job = real_job(Path.home())
    with pytest.raises(BenchFailed, match="without a result"):
        asyncio.run(benchmarks.run(job.settings, job.topology))


def test_a_worker_that_ends_before_it_reads_its_job_is_a_failed_benchmark() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", ""], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    child.wait(60)
    with pytest.raises(BenchFailed, match="ended at once"), child:
        _output(child, b"{}", 60.0)


def test_the_interval_follows_the_median_up_to_the_cap() -> None:
    uneven = result().model_copy(update={"figures": (figure("sweep", [63.0] * 16 + [900.0] * 14),)})
    plan = propose(uneven, AdvancedSettings(), {}, here=HERE, at=NOW)
    assert [(c.name, c.current, c.proposed) for c in plan.changes] == [
        ("sweep_interval_s", 2.0, 3.2)
    ]
    slow = propose(result(sweep_ms=1000.0), AdvancedSettings(), {}, here=HERE, at=NOW)
    assert slow.changes[0].proposed == AdvancedSettings().tune_sweep_max_s


def test_a_time_too_large_to_count_with_is_only_the_cap() -> None:
    settings = AdvancedSettings(tune_sweep_percent=0.1)
    plan = propose(result(sweep_ms=1e308), settings, {}, here=HERE, at=NOW)
    assert plan.changes[0].proposed == settings.tune_sweep_max_s


@pytest.mark.parametrize(
    ("found", "settings", "name"),
    [
        (result(sweep_ms=63.0), AdvancedSettings(sweep_interval_s=3.0), "sweep_interval_s"),
        (result(sweep_ms=1000.0, samples=9), AdvancedSettings(), "sweep_interval_s"),
        (result(commit=span(GIB, samples=9)), AdvancedSettings(), "commit_floor_bytes"),
        (result(commit=span(4 * GIB)), AdvancedSettings(commit_guard=False), "commit_floor_bytes"),
    ],
)
def test_what_is_not_proposed_is_named_as_kept(
    found: BenchResult, settings: AdvancedSettings, name: str
) -> None:
    plan = propose(found, settings, {}, here=HERE, at=NOW)
    assert name in [k.name for k in plan.kept]
    assert name not in [c.name for c in plan.changes]


def test_a_safety_floor_is_advice_and_never_a_change() -> None:
    plan = propose(
        result(sweep_ms=None, pools=(pool_span(4 * GIB),)),
        AdvancedSettings(),
        {"unified": PoolNow(floor=GIB, largest=0)},
        here=HERE,
        at=NOW,
    )
    assert plan.changes == ()
    (advice,) = plan.advice
    assert advice.proposed == 8 * GIB + 256 * MIB
    assert advice.line == f"floor_bytes = {advice.proposed}"
    assert plan.change().model_dump(exclude_unset=True) == {}


@given(
    sweep_ms=st.floats(0, 1e7),
    interval=st.floats(0.001, 3600),
    floor=st.integers(0, 2**40),
    swing=st.integers(0, 2**41),
    capacity=st.integers(1, 2**45),
    smallest=st.floats(0, 100),
    cap=st.floats(1, 60),
)
def test_a_proposal_only_ever_grows_and_can_be_applied(
    *,
    sweep_ms: float,
    interval: float,
    floor: int,
    swing: int,
    capacity: int,
    smallest: float,
    cap: float,
) -> None:
    settings = AdvancedSettings(
        sweep_interval_s=interval,
        commit_floor_bytes=floor,
        tune_min_change_percent=smallest,
        tune_sweep_max_s=cap,
    )
    found = result(sweep_ms=sweep_ms, commit=span(swing, capacity=capacity))
    plan = propose(found, settings, {}, here=HERE, at=NOW)
    assert all(c.proposed > c.current for c in plan.changes)
    plan.change()


@pytest.mark.parametrize(
    ("found", "message"),
    [
        (result(at=NOW - timedelta(days=31)), "older than 30 days"),
        (result(machine=HERE.model_copy(update={"cpus": 9})), "another kind of machine"),
        (result(at=NOW + timedelta(hours=1)), "in the future"),
    ],
)
def test_a_result_that_does_not_fit_is_refused(found: BenchResult, message: str) -> None:
    with pytest.raises(BenchResultUnusable, match=message):
        propose(found, AdvancedSettings(), {}, here=HERE, at=NOW)


def test_no_advice_for_a_pool_that_is_not_configured() -> None:
    found = result(sweep_ms=None, pools=(pool_span(4 * GIB),))
    pools = {"other": PoolNow(floor=GIB, largest=0)}
    plan = propose(found, AdvancedSettings(), pools, here=HERE, at=NOW)
    assert plan.advice == ()
    assert plan.kept[-1].why == "no such pool is configured"


@pytest.mark.parametrize(("charge", "advised"), [(60, 4 * GIB), (63, None), (4, 8 * GIB)])
def test_a_daemon_starts_with_the_advised_floor(
    tmp_path: Path, charge: int, advised: int | None
) -> None:
    unified = {"id": "ram", "kind": "ram", "capacity_bytes": "64GiB", "floor_bytes": "1GiB"}
    topology = {"pools": [unified], "domains": [{"id": "host", "kind": "host", "pool": "ram"}]}
    config = parse(tmp_path, workload("big", charge), topology=topology)
    pool = config.topology.pools[0]
    seen = PoolSpan(pool=pool.id, kind=pool.kind, **span(4 * GIB).model_dump())
    plan = propose(
        result(sweep_ms=None, pools=(seen,)),
        AdvancedSettings(tune_spare_bytes=0),
        configured_pools(config),
        here=HERE,
        at=NOW,
    )
    assert [a.proposed for a in plan.advice] == ([] if advised is None else [advised])
    for advice in plan.advice:
        data = config.model_dump(mode="json", exclude_unset=True)
        data["topology"]["pools"][0]["floor_bytes"] = advice.proposed
        DaemonConfig.model_validate_json(json.dumps(data))


def test_a_plan_made_under_other_settings_has_another_id() -> None:
    first, second = (
        propose(result(), AdvancedSettings(sweep_interval_s=s), {}, here=HERE, at=NOW)
        for s in (1.0, 2.0)
    )
    assert first.plan_id != second.plan_id


def test_the_newest_finished_run_is_used(tmp_path: Path) -> None:
    with pytest.raises(BenchResultMissing):
        latest_run(tmp_path / "none")
    keep(tmp_path, result())
    newer = result(run_id="bench-20260102T000000Z-00000000")
    keep(tmp_path, newer)
    (tmp_path / "bench-20260103T000000Z-00000000").mkdir()
    damaged = tmp_path / "bench-20260104T000000Z-00000000" / RESULT_NAME
    damaged.parent.mkdir()
    damaged.write_text("{", encoding="utf-8")
    assert latest_run(tmp_path) == newer
    for bad in ("../x", "bench", f"{RUN_ID}/.."):
        with pytest.raises(BenchResultMissing):
            load_run(tmp_path, bad)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (json.dumps({**result().model_dump(mode="json"), "x": 1}), r"not valid \(x\)"),
        (
            json.dumps({**result().model_dump(mode="json"), "schema_version": 2}),
            r"not valid \(schema_version\)",
        ),
        (result().model_dump_json() + " " * MIB, "too large"),
    ],
)
def test_a_damaged_result_is_refused(tmp_path: Path, text: str, message: str) -> None:
    file = tmp_path / RESULT_NAME
    file.write_text(text, encoding="utf-8")
    with pytest.raises(BenchResultUnusable, match=message):
        read_result(file)


def test_planning_changes_nothing_and_applying_does_exactly_the_plan(tmp_path: Path) -> None:
    keep(tmp_path / "bench", here_and_now())

    async def scenario(c: AsgiClient) -> None:
        before = (await c.request("GET", SETTINGS_PATH)).data
        plan = (await c.request("POST", "/tune/plan", {})).data
        assert (await c.request("GET", SETTINGS_PATH)).data == before
        assert [(c_["name"], c_["proposed"]) for c_ in plan["changes"]] == [
            ("sweep_interval_s", 5.0)
        ]
        chosen = {"run_id": plan["run_id"], "plan_id": plan["plan_id"]}
        done = await c.request("POST", "/tune/apply", chosen)
        assert done.data["applied"] == plan["changes"]
        after = (await c.request("GET", SETTINGS_PATH)).data["settings"]
        changed = [now for now, was in zip(after, before["settings"], strict=True) if now != was]
        assert [(s["name"], s["value"], s["source"]) for s in changed] == [
            ("sweep_interval_s", 5.0, "saved")
        ]

    serve_app(tmp_path, scenario)


def test_a_stale_plan_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    keep(tmp_path / "bench", here_and_now())

    async def scenario(c: AsgiClient) -> None:
        plan = (await c.request("POST", "/tune/plan", {})).data
        await c.request("POST", SETTINGS_PATH, {"sweep_interval_s": 1.0})
        before = (await c.request("GET", SETTINGS_PATH)).data
        chosen = {"run_id": plan["run_id"], "plan_id": plan["plan_id"]}
        refused = await c.request("POST", "/tune/apply", chosen)
        assert (refused.status, refused.data["error"]["code"]) == (409, "tuning_changed")
        assert (await c.request("GET", SETTINGS_PATH)).data == before

    serve_app(tmp_path, scenario)


def test_a_read_token_may_plan_but_neither_measure_nor_apply(tmp_path: Path) -> None:
    keep(tmp_path / "bench", here_and_now())
    apply = {"run_id": RUN_ID, "plan_id": "tune-0000000000000000"}

    async def scenario(c: AsgiClient) -> None:
        assert (await c.request("POST", "/bench", {}, token=READ)).status == 403
        assert (await c.request("POST", "/tune/apply", apply, token=READ)).status == 403
        assert (await c.request("POST", "/tune/plan", {}, token=READ)).status == 200

    auth = AuthConfig(read_tokens=(READ.encode(),), mutate_tokens=(MUTATE.encode(),))
    serve_app(tmp_path, scenario, auth=auth)


def test_a_link_carries_none_of_the_three_routes() -> None:
    for path in ("/bench", "/tune/plan", "/tune/apply"):
        assert operation("POST", path) is None


def test_one_benchmark_at_a_time_and_closing_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[Benchmarks] = []

    def sleeping() -> Benchmarks:
        made.append(Benchmarks(command=SLEEPER))
        return made[-1]

    monkeypatch.setattr(service_module, "Benchmarks", sleeping)

    async def scenario(c: AsgiClient) -> None:
        first = asyncio.create_task(c.request("POST", "/bench", {}))
        async with asyncio.timeout(30):
            while not made or made[0]._child is None:
                await asyncio.sleep(0.01)
        child = made[0]._child
        second = await c.request("POST", "/bench", {})
        assert (second.status, second.data["error"]["code"]) == (409, "bench_running")
        made[0].close()
        ended = await asyncio.wait_for(first, 30)
        assert ended.data["error"]["code"] == "bench_failed"
        assert child.poll() is not None
        late = await c.request("POST", "/bench", {})
        assert late.data["error"]["code"] == "bench_failed"

    serve_app(tmp_path, scenario)


def test_agents_plan_and_then_apply(tmp_path: Path) -> None:
    keep(tmp_path / "bench", here_and_now())

    async def rpc(c: AsgiClient, method: str, params: dict[str, Any]) -> dict[str, Any]:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        found: dict[str, Any] = (await c.request("POST", "/mcp", body)).data["result"]
        return found

    async def call(c: AsgiClient, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await rpc(c, "tools/call", {"name": name, "arguments": arguments})

    async def scenario(c: AsgiClient) -> None:
        tools = {t["name"]: t for t in (await rpc(c, "tools/list", {}))["tools"]}
        read_only = {
            name: tools[name]["annotations"]["readOnlyHint"]
            for name in ("run_benchmark", "plan_tuning", "apply_tuning")
        }
        assert read_only == {"run_benchmark": False, "plan_tuning": True, "apply_tuning": False}
        for name in read_only:
            assert (await call(c, name, {"colour": 1}))["isError"]
        plan = (await call(c, "plan_tuning", {}))["structuredContent"]
        chosen = {"run_id": plan["run_id"], "plan_id": plan["plan_id"]}
        done = (await call(c, "apply_tuning", chosen))["structuredContent"]
        assert done["applied"] == plan["changes"] != []
        assert (await setting(c, "sweep_interval_s"))["source"] == "saved"

    serve_app(tmp_path, scenario)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Any]]:
    calls: list[tuple[str, str, Any]] = []
    settings = AdvancedSettings()
    found = here_and_now()
    plan: TunePlan = propose(found, settings, {}, here=found.machine, at=found.started_at)

    def call(
        _: BallastClient, method: str, path: str, body: Any = None, *, timeout: float | None = None
    ) -> Any:
        calls.append((method, path, body))
        if path == SETTINGS_PATH:
            return {"settings": [{"name": n, "value": getattr(settings, n)} for n in SETTINGS]}
        if path == "/status":
            return {"pools": []}
        if path == "/profiles":
            return []
        return plan.model_dump(mode="json") if path == "/tune/plan" else {}

    monkeypatch.setattr(BallastClient, "call", call)
    return calls


def ballast(*args: str) -> tuple[int, str]:
    done = CliRunner().invoke(main, [*args, "--url", "http://127.0.0.1:1"])
    return done.exit_code, done.output


def test_bench_shows_no_home_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    folder = Path.home() / "bench" / RUN_ID
    monkeypatch.setattr("ballastd.cli._run_bench", lambda *_: (result(), folder))
    code, said = ballast("bench", "--json")
    assert code == 0
    assert json.loads(said)["folder"] == str(Path("~") / "bench" / RUN_ID)
    code, said = ballast("bench")
    assert f"kept in {Path('~') / 'bench' / RUN_ID}" in said
    assert str(Path.home()) not in said


@pytest.mark.parametrize(
    "folder", [Path.home().parent / "another" / "bench" / RUN_ID, Path("/srv/bench") / RUN_ID]
)
def test_bench_names_a_folder_of_nobody_or_of_others_in_full(
    monkeypatch: pytest.MonkeyPatch, folder: Path
) -> None:
    monkeypatch.setattr("ballastd.cli._run_bench", lambda *_: (result(), folder))
    assert json.loads(ballast("bench", "--json")[1])["folder"] == str(folder)


def test_tune_takes_the_folder_that_bench_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    kept = keep(tmp_path / "bench", result()).parent
    monkeypatch.setattr("ballastd.cli._run_bench", lambda *_: (result(), kept))
    named = json.loads(ballast("bench", "--json")[1])["folder"]
    assert named.startswith("~")
    said = ballast("tune", "--result", named, "--json")[1]
    assert "another kind of machine" in said, "the result was not found"


def test_tune_without_apply_sends_nothing_that_changes(
    tmp_path: Path, sent: list[tuple[str, str, Any]]
) -> None:
    file = keep(tmp_path, here_and_now())
    code, output = ballast("tune", "--result", str(file))
    assert code == 0, output
    assert "change sweep_interval_s: 2 s -> 5 s" in output
    assert "nothing was changed" in output
    assert {method for method, _, _ in sent} == {"GET"}


def test_the_interval_of_an_older_daemon_is_not_guessed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def call(*_: object, **__: object) -> Any:
        return {"settings": [{"name": "commit_guard", "value": True}]}

    monkeypatch.setattr(BallastClient, "call", call)
    code, output = ballast("tune", "--result", str(keep(tmp_path, here_and_now())))
    assert code == 0, output
    assert "did not tell its settings: using the defaults" in output


def test_tune_apply_sends_the_ids_of_the_plan_it_got(sent: list[tuple[str, str, Any]]) -> None:
    code, output = ballast("tune", "--apply")
    assert code == 0, output
    assert [(method, path) for method, path, _ in sent] == [
        ("POST", "/tune/plan"),
        ("POST", "/tune/apply"),
    ]
    assert sent[1][2]["run_id"] == RUN_ID
    assert re.fullmatch(r"tune-[0-9a-f]{16}", sent[1][2]["plan_id"])
    assert "applied" in output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("tune", "--apply", "--set", "tune_min_samples=5"), "--apply uses the settings"),
        (("tune", "--apply", "--result", "x"), "--apply uses the settings"),
        (("tune", "--apply", "--config", "x"), "--apply uses the settings"),
        (("bench", "--set", "commit_guard=off"), "bench_* and tune_* only"),
        (("bench", "--set", "bench_samples=3"), "from 5 to 1000"),
    ],
)
def test_arguments_that_cannot_be_used_are_refused(
    sent: list[tuple[str, str, Any]], args: tuple[str, ...], message: str
) -> None:
    code, output = ballast(*args)
    assert code == 2, output
    assert message in output
    assert all(method == "GET" for method, _, _ in sent)


def test_the_settings_reference_names_every_setting_and_its_help() -> None:
    text = (REPO / "docs" / "reference" / "advanced-settings.md").read_text(encoding="utf-8")
    for each in list(SETTINGS.values())[2:]:
        assert re.search(rf"^\| `{each.name}` .*{re.escape(each.help)} \|$", text, re.MULTILINE)
