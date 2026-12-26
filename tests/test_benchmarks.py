"""The benchmark log: privacy, figures that follow from raw data, and the harness's arithmetic."""

from __future__ import annotations

import json
import shutil
import tomllib
from pathlib import Path

import check_benchmarks
import pytest
from benchmark import isolated, journal, report, trial, trial_report
from benchmark.common import outside, percentile, write_csv

from ballastd.config import load_config

REPO = Path(__file__).resolve().parent.parent
LOG = REPO / "docs" / "benchmarks"


@pytest.fixture
def log(tmp_path: Path) -> Path:
    return Path(shutil.copytree(LOG, tmp_path / "benchmarks"))


def test_the_published_log_is_clean() -> None:
    assert check_benchmarks.check(LOG) == []


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("/" + "home/alice/models", "personal_home_path"),
        (".".join(("192", "168", "1", "25")), "private_or_cgnat_ip"),
        (".".join(("100", "68", "12", "34")), "private_or_cgnat_ip"),
        ("hf" + "_" + "a" * 30, "hf_token"),
        ("latigiD rewsnA"[::-1], "blocked_org_name"),
        ("tnemelbanE IA yb edam"[::-1], "blocked_org_name"),
        ("maet-tnemelbane-ia"[::-1], "blocked_org_name"),
        ("sppaLEIA"[::-1], "blocked_org_name"),
        ("someone" + "@example.org", "email_address"),
        ("fd7a:115c" + ":a1e0::1", "private_ipv6"),
        ("box.tail1234" + ".ts.net", "private_host_name"),
        ("spark-" + "0a1b", "machine_host_name"),
        ("00:11:22" + ":33:44:55", "mac_address"),
        ("0b9f6c1e-1111-2222" + "-3333-444455556666", "machine_or_boot_id"),
        ("/" + "tmp/scratch/x.json", "private_path"),
        ("~" + "/models/x.gguf", "private_path"),
        ("Bearer" + " abcdefgh12345678", "bearer_token"),
        ('"VLLM_PORT' + '_KEY": "abcdefgh1234"', "bearer_token"),
        ("patrick" + "bamber", "user_name"),
        ("Patrick" + " Bamber", "user_name"),
    ],
)
def test_private_text_is_found_in_every_kind_of_file(log: Path, text: str, rule: str) -> None:
    for path in (log / "METHODOLOGY.md", log / "2030-01-01-extra.md"):
        path.write_text(f"a line\nsecond {text} end\n")
        assert any(f"[{rule}]" in finding for finding in check_benchmarks.check(log)), path


def test_private_text_is_found_in_a_file_name(log: Path) -> None:
    (log / ("spark-" + "0a1b.csv")).write_text("a\n")
    assert any("machine_host_name" in finding for finding in check_benchmarks.check(log))


def test_names_of_this_machine_are_found_on_request(log: Path) -> None:
    (log / "METHODOLOGY.md").write_text("measured on Wonderbox\n")
    assert check_benchmarks.check(log) == []
    assert any("this_machine" in finding for finding in check_benchmarks.check(log, ["wonderbox"]))


def test_the_repository_address_is_allowed() -> None:
    text = "https://github.com/PatrickBamber/ballastd/releases"
    assert list(check_benchmarks.privacy(text, "x.md")) == []


@pytest.mark.parametrize("name", ["raw.csv", "run.json", "daemon.log", "chart.png", "raw"])
def test_only_summaries_are_allowed(log: Path, name: str) -> None:
    (log / name).write_text("a\n")
    assert any(f"{name}: [raw_data]" in finding for finding in check_benchmarks.check(log))


def test_raw_data_in_a_folder_is_found(log: Path) -> None:
    (log / "runs" / "x").mkdir(parents=True)
    (log / "runs" / "x" / "a.csv").write_text("a\n")
    assert any("runs/x/a.csv: [raw_data]" in finding for finding in check_benchmarks.check(log))


@pytest.mark.parametrize(
    "line", ["1,start,380.1,127.2,0", '{"round": 1, "ms": 380}', "| 1 | start | 380 |"]
)
def test_raw_data_pasted_into_a_page_is_found(log: Path, line: str) -> None:
    with (log / "METHODOLOGY.md").open("a") as file:
        file.write("\n" + f"{line}\n" * 60)
    assert any("[raw_data]" in finding for finding in check_benchmarks.check(log))


def test_no_raw_file_is_tracked_anywhere() -> None:
    assert list(check_benchmarks.tracked_raw(REPO)) == []


def test_the_harness_refuses_to_write_raw_data_into_the_repository(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="outside this repository"):
        outside(REPO / "docs" / "benchmarks" / "x")
    assert outside(tmp_path) == tmp_path.resolve()


def test_a_page_needs_results_and_a_line_in_the_index(log: Path) -> None:
    (log / "2030-01-01-empty.md").write_text("# Empty\n")
    findings = check_benchmarks.check(log)
    assert any("[incomplete]" in finding for finding in findings)
    assert any("[index]" in finding for finding in findings)


def test_a_page_is_compared_with_the_private_data(log: Path, tmp_path: Path) -> None:
    run = tmp_path / "data" / "2030-01-01-run"
    (run / "raw").mkdir(parents=True)
    (run / "run.json").write_text("{}")
    (run / "raw" / "recovery.csv").write_text("round,kill_to_ready_ms,lost\n1,512.34,0\n")
    page = log / "2030-01-01-run.md"
    page.write_text(f"Ready after 512.3 ms.\n\n{report.results(run)[1]}\n")
    assert list(check_benchmarks.follows(page, run.parent)) == []
    page.write_text(page.read_text().replace("after 512.3", "after 212.3"))
    assert any("[untraced] 212.3" in f for f in check_benchmarks.follows(page, run.parent))
    (run / "raw" / "recovery.csv").write_text("round,kill_to_ready_ms,lost\n1,99.5,0\n")
    assert any("[stale]" in f for f in check_benchmarks.follows(page, run.parent))


def test_figures_are_traced_as_roundings() -> None:
    assert check_benchmarks.untraced("33.7 GiB in ballastd 0.6.0", {33.69}) == []
    assert check_benchmarks.untraced("33.8 GiB", {33.69}) == ["33.8"]
    assert check_benchmarks.untraced("a change of -33.7", {33.69}) == ["-33.7"]


def test_a_file_that_somebody_else_cached_proves_nothing() -> None:
    row = dict.fromkeys(("private_bytes", "shared_bytes", "cuda_bytes", "cuda_context"), "0")
    row |= {"round": "1", "ballastd_host_bytes": "0", "ballastd_gpu_bytes": "0"}
    file = {**row, "scenario": "file", "file_bytes": "1000", "file_cache_bytes": "10"}
    bare = {**row, "scenario": "nothing", "file_bytes": "0", "file_cache_bytes": "0"}
    with pytest.raises(ValueError, match="proves nothing"):
        report.known([bare, file])


def test_the_chance_to_see_a_spike_depends_on_the_period() -> None:
    trace = [(float(at), 1.0 if 1000 <= at < 1500 else 0.0) for at in range(0, 6000, 10)]
    assert report.chance(trace, 250) == 100
    assert 20 <= report.chance(trace, 2000) <= 30


def test_percentiles_are_nearest_rank() -> None:
    assert percentile(range(1, 21), 95) == 19
    assert percentile(range(1, 11), 95) == 10
    assert percentile([3, 1, 2], 50) == 2
    with pytest.raises(ValueError, match="no values"):
        percentile([], 50)


def test_a_rule_without_data_is_not_measured_and_never_passes() -> None:
    rule = {"id": "X", "metric": "a.b", "op": "<=", "limit": 1}
    assert report.verdicts({}, [rule])[0]["verdict"] == "not measured"
    assert report.verdicts({"a": {"b": 1}}, [rule])[0]["verdict"] == "pass"
    assert report.verdicts({"a": {"b": 1.01}}, [rule])[0]["verdict"] == "FAIL"


def test_every_rule_names_a_known_group() -> None:
    rules = json.loads((REPO / "scripts" / "benchmark" / "rules.json").read_text())["rules"]
    assert len({rule["id"] for rule in rules}) == len(rules)
    groups = {
        "spikes",
        "gate",
        "undeclared",
        "swap",
        "warning",
        "known",
        "live",
        "overhead",
        "api",
        "lifecycle",
        "recovery",
        "speed_ab",
        "adaptive",
        "protect",
        "trial",
        "standin",
    }
    assert {rule["metric"].split(".")[0] for rule in rules} <= groups


def test_known_allocations_subtract_the_bare_program_of_the_same_round() -> None:
    def row(scenario: str, host: int, gpu: int = 0, **sizes: int) -> dict[str, str]:
        base = {"private_bytes": 0, "shared_bytes": 0, "file_bytes": 0, "cuda_bytes": 0}
        found = {"round": 1, "scenario": scenario, "cuda_context": int("cuda" in scenario)}
        found |= {"file_cache_bytes": sizes.get("file_bytes", 0)}
        found |= {**base, **sizes, "ballastd_host_bytes": host, "ballastd_gpu_bytes": gpu}
        return {key: str(value) for key, value in found.items()}

    summary = report.known(
        [
            row("nothing", 100),
            row("cuda-nothing", 300, 50),
            row("private", 1090, private_bytes=1000),
            row("cuda-1", 300, 1050, cuda_bytes=1000),
            row("file", 120, file_bytes=1000),
        ]
    )
    assert summary["host_error_pct_max"] == 1.0
    assert summary["gpu_error_pct_max"] == 0.0
    assert summary["file_cache_counted_pct_max"] == 2.0


def test_the_journal_gives_durations_without_ids() -> None:
    at = "INFO ballastd.audit event=workload."
    text = "\n".join(
        [
            "ballastd 0.6.0 listening on http://127.0.0.1:1",
            f"2026-12-24 10:00:00,000 {at}ready workload_id=a-1 spec=a elapsed_s=12.5 readiness=http://127.0.0.1:1/x",
            f"2026-12-24 10:01:00,000 {at}stopping workload_id=a-1 spec=a owner=me",
            f"2026-12-24 10:01:02,500 {at}stopped workload_id=a-1 spec=a release=verified",
            f"2026-12-24 10:01:30,000 {at}ready workload_id=a-2 spec=a elapsed_s=0.0",
            f"2026-12-24 10:02:00,000 {at}ready workload_id=b-1 spec=b elapsed_s=1.0",
        ]
    )
    rows = journal.durations(text, {"a"})
    assert [(row["step"], row["seconds"]) for row in rows] == [("start", 12.5), ("stop", 2.5)]
    assert "a-1" not in json.dumps(rows)
    assert "me" not in {str(value) for row in rows for value in row.values()}


@pytest.mark.linux
def test_the_configuration_of_the_isolated_daemon_is_valid(tmp_path: Path) -> None:
    path = tmp_path / "ballastd.toml"
    path.write_text(isolated.config(tmp_path))
    config = load_config(path)
    assert config.api.host == "127.0.0.1"
    assert len(config.workloads) == len(isolated.SCENARIOS) + len(isolated.SMALL)


def test_a_profile_is_moved_to_a_loopback_port() -> None:
    profile = {
        "name": "m",
        "driver": "docker",
        "idle_ttl_s": 5.0,
        "readiness": {"kind": "http", "url": "http://127.0.0.1:8000/health"},
        "launch": {"docker_args": ["-p", "0.0.0.0:8000:8000"], "argv": ["--port", "8000"]},
    }
    found = trial.moved(profile, 17601)
    assert found["readiness"]["url"] == "http://127.0.0.1:17601/health"
    assert found["launch"] == {
        "docker_args": ["-p", "127.0.0.1:17601:8000"],
        "argv": ["--port", "8000"],
    }
    assert "idle_ttl_s" not in found
    native = {
        **profile,
        "driver": "process",
        "launch": {"argv": ["s", "--host", "0.0.0.0", "--port", "8000"]},
    }
    assert trial.moved(native, 9)["launch"]["argv"] == ["s", "--host", "127.0.0.1", "--port", "9"]
    assert tomllib.loads(f"x = {trial.toml(found)}")["x"] == found


def test_the_plan_of_a_trial_is_the_same_for_every_arm() -> None:
    blocks = trial.plan(trial.SEED)
    assert blocks == trial.plan(trial.SEED)
    assert [each["kind"] for each in blocks] == ["shallow"] * 8 + ["runaway", "deep"]
    assert blocks[0]["arms"] != blocks[1]["arms"]
    for each in blocks:
        assert float(str(each["until_s"])) < float(str(each["again_s"])) < 360


@pytest.mark.parametrize(
    ("stops", "pairs"),
    [([True] * 8, 5), ([False] * 8, 8), ([False, True] * 4, 8)],
)
def test_the_pairs_end_once_enough_of_them_differ(
    monkeypatch: pytest.MonkeyPatch, stops: list[bool], pairs: int
) -> None:
    ran: list[tuple[object, str]] = []

    def one(_: object, block: dict[str, object], arm: str) -> bool:
        ran.append((block["block"], arm))
        shallow = block["kind"] == "shallow"
        return stops[int(str(block["block"])) - 1] and arm == "default" if shallow else True

    monkeypatch.setattr(trial.Trial, "one", one)
    monkeypatch.setattr(trial.Trial, "switch", lambda _: ran.append((0, "switch")))
    trial.Trial.run(object.__new__(trial.Trial), trial.plan(1), lambda: None)
    assert len([arm for _, arm in ran if arm == "switch"]) == 1
    assert len(ran) == 2 * pairs + 1 + 6


def test_the_sign_test() -> None:
    assert trial_report.sign_test(5, 0) == 1 / 32
    assert trial_report.sign_test(4, 1) == 6 / 32
    assert trial_report.sign_test(0, 0) == 1


def test_the_figures_of_a_trial(tmp_path: Path) -> None:
    tables: dict[str, list[dict[str, object]]] = {"requests": [], "stops": [], "samples": []}
    for arm, again in (("default", 25), ("tuned", 200), ("guarded", 500)):
        run = {"repeat": 1, "seed": 1, "arm": arm}
        tables["stops"].append({**run, "at_s": 100, "model": "m"})
        for at, error in ((90, ""), (100 + again, "refused" if again == 500 else "")):
            tables["requests"].append(
                {**run, "at_s": at, "model": "m", "loaded": 1, "waited_s": again, "error": error}
            )
        for short in (3, 3 + (arm == "guarded")):
            tables["samples"].append(
                {**run, "at_s": 1, "room_bytes": 0, "available_bytes": 1 << 30, "short": short}
            )
    for name, rows in tables.items():
        write_csv(tmp_path / f"trial_{name}.csv", rows)
    found = trial_report.summarise(tmp_path)
    missed = {
        name: [arm[f"missed_{window}"] for window in trial_report.WINDOWS]
        for name, arm in found["arms"].items()
    }
    assert missed == {"default": [1, 1, 1], "tuned": [0, 0, 1], "guarded": [0, 0, 0]}
    assert found["tuned"] == {
        "blocks": 1,
        "fewer": 0,
        "more": 0,
        "chance": 1,
        "missed_ratio": 1,
        "waited_ratio": 8,
        "out_of_memory_more": 0,
    }
    assert found["guarded"]["fewer"] == 1
    assert found["guarded"]["out_of_memory_more"] == 1
    assert (found["arms"]["guarded"]["refused"], found["errors"]) == (1, 0)
