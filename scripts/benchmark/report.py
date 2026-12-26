"""Everything computed from the raw files: ``summary.json``, ``results.md`` and the verdicts."""

from __future__ import annotations

import hashlib
import json
import operator
from collections import defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path
from statistics import median
from typing import Any

from benchmark import adaptive_report, protect_report, trial_report
from benchmark.common import GIB, MIB, REPO, percentile, read_csv, write_json

Json = dict[str, Any]
Rows = list[dict[str, str]]
START = "<!-- results: written by `python -m benchmark report`, do not edit -->"
END = "<!-- end of results -->"
REPORTS = REPO / "docs" / "benchmarks"
STOPS_SHOWN = 40
OPERATORS = {"<=": operator.le, ">=": operator.ge}


def spread(values: Iterable[float], digits: int = 1) -> Json:
    found = list(values)
    return {
        "n": len(found),
        "p50": round(percentile(found, 50), digits),
        "p95": round(percentile(found, 95), digits),
        "max": round(max(found), digits),
    }


def grouped(rows: Rows, *keys: str) -> dict[tuple[str, ...], Rows]:
    groups: dict[tuple[str, ...], Rows] = defaultdict(list)
    for row in rows:
        groups[tuple(row[key] for key in keys)].append(row)
    return dict(groups)


def known(rows: Rows) -> Json:
    bare = {
        (row["round"], row["cuda_context"]): row
        for row in rows
        if row["scenario"] in ("nothing", "cuda-nothing")
    }
    errors: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for row in rows:
        base = bare[row["round"], row["cuda_context"]]
        host = int(row["ballastd_host_bytes"]) - int(base["ballastd_host_bytes"])
        gpu = int(row["ballastd_gpu_bytes"]) - int(base["ballastd_gpu_bytes"])
        real, file, cuda = (
            int(row["private_bytes"]) + int(row["shared_bytes"]),
            int(row["file_bytes"]),
            int(row["cuda_bytes"]),
        )
        if real:
            errors["host"].append((row["scenario"], (host - real) / real * 100))
        if cuda:
            errors["gpu"].append((row["scenario"], (gpu - cuda) / cuda * 100))
        if file and int(row["file_cache_bytes"]) < 0.95 * file:
            raise ValueError("the file was not cached by its reader: this proves nothing")
        if file:
            errors["file"].append((row["scenario"], host / file * 100))
    scenarios: dict[str, Json] = defaultdict(dict)
    for kind, found in errors.items():
        for name in sorted({name for name, _ in found}):
            values = [value for label, value in found if label == name]
            scenarios[name][f"{kind}_pct"] = {
                "n": len(values),
                "min": round(min(values), 2),
                "max": round(max(values), 2),
            }
    contexts = [
        int(row["ballastd_gpu_bytes"]) / MIB for row in rows if row["scenario"] == "cuda-nothing"
    ]
    return {
        "host_error_pct_max": round(max(abs(value) for _, value in errors["host"]), 2),
        "gpu_error_pct_max": round(max(abs(value) for _, value in errors["gpu"]), 2),
        "file_cache_counted_pct_max": round(max(value for _, value in errors["file"]), 2),
        "cuda_context_mib": round(median(contexts), 1),
        "scenarios": dict(scenarios),
    }


def live(rows: Rows) -> Json:
    loads: Json = {}
    errors: list[float] = []
    for (name,), group in grouped(rows, "workload").items():
        used = [int(row["ballastd_gpu_bytes"]) + int(row["ballastd_host_bytes"]) for row in group]
        other = [int(row["separate_gpu_bytes"]) + int(row["separate_host_bytes"]) for row in group]
        off = [abs(a - b) / b * 100 for a, b in zip(used, other, strict=True)]
        errors += off
        charge = int(group[0]["charge_bytes"])
        loads[name] = {
            "samples": len(group),
            "charge_gib": round(charge / GIB, 2),
            "median_gib": round(median(used) / GIB, 2),
            "peak_gib": round(max(used) / GIB, 2),
            "gpu_median_gib": round(
                median(int(row["ballastd_gpu_bytes"]) for row in group) / GIB, 2
            ),
            "host_median_gib": round(
                median(int(row["ballastd_host_bytes"]) for row in group) / GIB, 2
            ),
            "peak_pct_of_charge": round(max(used) / charge * 100, 1),
            "samples_over_charge": sum(value > charge for value in used),
            "agreement_error_pct_p95": round(percentile(off, 95), 2),
        }
    return {
        "agreement_error_pct_p95": round(percentile(errors, 95), 2),
        "workloads_over_charge": sum(load["samples_over_charge"] > 0 for load in loads.values()),
        "workloads": loads,
    }


def overhead(rows: Rows) -> Json:
    return {
        phase: {
            "rounds": len(group),
            "cpu_pct_median": round(
                median(float(row["cpu_s"]) / float(row["wall_s"]) * 100 for row in group), 2
            ),
            "cpu_pct_max": round(
                max(float(row["cpu_s"]) / float(row["wall_s"]) * 100 for row in group), 2
            ),
            "pss_mib_max": round(max(int(row["pss_bytes"]) for row in group) / MIB, 1),
            "rss_mib_max": round(max(int(row["rss_bytes"]) for row in group) / MIB, 1),
        }
        for (phase,), group in grouped(rows, "phase").items()
    }


def api(rows: Rows) -> Json:
    found: Json = {}
    for (endpoint,), group in sorted(grouped(rows, "endpoint").items()):
        times = [float(row["ms"]) for row in group]
        found[endpoint] = {
            "n": len(group),
            "p50_ms": round(percentile(times, 50), 2),
            "p95_ms": round(percentile(times, 95), 2),
            "p99_ms": round(percentile(times, 99), 2),
            "max_ms": round(max(times), 2),
            "errors": sum(row["status"] != "200" for row in group),
        }
    return found


def lifecycle(rows: Rows) -> Json:
    steps = {
        step.replace("-", "_") + "_ms": spread(float(row["ms"]) for row in group)
        for (step,), group in grouped(rows, "step").items()
    }
    starts = [row for row in rows if row["step"] == "start"]
    return {
        **steps,
        "start_overhead_ms": spread(float(row["ms"]) - float(row["program_ms"]) for row in starts),
        "violations": sum(int(row["violation"]) for row in rows),
    }


def recovery(rows: Rows) -> Json:
    return {
        "kill_to_ready_ms": spread(float(row["kill_to_ready_ms"]) for row in rows),
        "lost": sum(int(row["lost"]) for row in rows),
    }


def journal(rows: Rows) -> Json:
    found: Json = {}
    for (name, step), group in sorted(grouped(rows, "workload", "step").items()):
        times = [float(row["seconds"]) for row in group]
        found.setdefault(name, {})[step] = {
            "n": len(times),
            "min_s": round(min(times), 1),
            "median_s": round(median(times), 1),
            "max_s": round(max(times), 1),
        }
    return found


def speed(rows: Rows, usage: Rows) -> Json:
    found: Json = {}
    for (kind,), group in grouped(rows, "kind").items():
        found[kind.replace("-", "_")] = {
            "n": len(group),
            "prompt_tokens_median": int(median(int(row["prompt_tokens"]) for row in group)),
            "ttft_ms_median": round(median(float(row["ttft_ms"]) for row in group), 1),
            "ttft_ms_max": round(max(float(row["ttft_ms"]) for row in group), 1),
            "tps_min": round(min(float(row["decode_tps"]) for row in group), 1),
            "tps_median": round(median(float(row["decode_tps"]) for row in group), 1),
            "tps_max": round(max(float(row["decode_tps"]) for row in group), 1),
        }
    totals = [(int(row["gpu_bytes"]) + int(row["host_bytes"])) / GIB for row in usage]
    found["memory"] = {
        "charge_gib": round(int(usage[0]["charge_bytes"]) / GIB, 2),
        "before_gib": round(totals[0], 2),
        "after_gib": round(totals[-1], 2),
        "max_gib": round(max(totals), 2),
    }
    return found


def spikes(rows: Rows) -> Json:
    found: Json = {}
    for (kind, ms), group in grouped(rows, "kind", "spike_ms").items():

        def caught(column: str) -> int:
            hits = [int(row[column]) >= 0.9 * int(row["spike_bytes"]) for row in group]  # noqa: B023
            return round(sum(hits) / len(hits) * 100)

        found.setdefault(kind, {})[ms] = {
            "n": len(group),
            "sweep_caught_pct": caught("sweep_peak_bytes"),
            "kernel_caught_pct": caught("kernel_peak_bytes"),
            "trace_caught_pct": caught("trace_peak_bytes"),
            "kernel_read_us_p95": percentile([float(row["kernel_read_us"]) for row in group], 95),
        }
    return found


def chance(trace: Sequence[tuple[float, float]], period: float) -> float:
    """How often a reader with this period, begun at any moment, sees 90% of the peak."""
    peak = max(value for _, value in trace)
    end = trace[-1][0]
    hits = tries = 0
    for step in range(200):
        at, seen = period * step / 200, 0.0
        while at <= end:
            seen = max(seen, next(value for time, value in trace if time >= at))
            at += period
        tries += 1
        hits += seen >= 0.9 * peak
    return hits / tries * 100


def kv_spikes(rows: Rows) -> Json:
    traces = [
        [(float(row["t_ms"]), float(row["kv_share"])) for row in group]
        for group in grouped(rows, "round").values()
    ]
    widths = []
    for trace in traces:
        high = [at for at, value in trace if value >= 0.9 * max(share for _, share in trace)]
        widths.append(high[-1] - high[0])
    return {
        "rounds": len(traces),
        "peak_share_median": round(median(max(v for _, v in trace) for trace in traces), 4),
        "spike_ms_median": round(median(widths)),
        "read_ms_p95": round(percentile([float(row["read_ms"]) for row in rows], 95), 1),
        "caught_pct": {
            f"every {period} ms": {
                "caught_pct": round(sum(chance(trace, period) for trace in traces) / len(traces))
            }
            for period in (100, 250, 500, 1000, 2000, 5000)
        },
    }


def together(rows: Rows) -> Json:
    refused = [row for row in rows if row["answer"] != "started"]
    return {
        "rounds": len({row["round"] for row in rows}),
        "starts": len(rows),
        "failed": len(refused),
        "rounds_with_a_failure": len({row["round"] for row in refused}),
        "answers": ", ".join(sorted({row["answer"] for row in rows})),
    }


def stops(rows: Rows) -> Json:
    times = [float(row["seconds"]) for row in rows]
    return {
        "seconds": spread(times, 2),
        "over_2_s": sum(value > 2 for value in times),
        "over_20_s": sum(value > 20 for value in times),
    }


def dashboard(rows: Rows) -> Json:
    keys = ("dialog_shown", "dialog_warns", "swap_or_pressure_named")
    return {row["case"]: {key: int(row[key]) for key in keys} for row in rows}


def gate(rows: Rows) -> Json:
    return {
        case: {
            "n": len(group),
            "as_expected_pct": round(
                sum(int(row["as_expected"]) for row in group) / len(group) * 100
            ),
            "answers": ", ".join(sorted({row["answer"] for row in group})),
        }
        for (case,), group in grouped(rows, "case").items()
    }


def undeclared(rows: Rows) -> Json:
    row = rows[0]
    return {
        "charge_gib": round(int(row["charge_bytes"]) / GIB, 2),
        "usage_gib": round(int(row["usage_bytes"]) / GIB, 2),
        "room_lost_gib": round(int(row["room_lost_bytes"]) / GIB, 2),
        "state": row["state"],
        "advice": row["advice"],
        "noticed": int("undersized" in row["advice"].split()),
    }


def swap(rows: Rows) -> Json:
    last = rows[-1]
    before = median(int(row["ballastd_usage_bytes"]) for row in rows if row["capped"] == "0")
    capped = [row for row in rows if row["capped"] == "1"]
    stalled = int(last["scope_some_us"]) - int(capped[0]["scope_some_us"])
    return {
        "usage_before_mib": round(before / MIB),
        "usage_after_mib": round(int(last["ballastd_usage_bytes"]) / MIB),
        "swapped_mib": round(int(last["swapped_bytes"]) / MIB),
        "usage_covers_swapped_pct": round(int(last["ballastd_usage_bytes"]) / before * 100),
        "debt_after_mib": round(int(last["ballastd_debt_bytes"]) / MIB),
        "scope_stalled_ms": round(stalled / 1000),
        "scope_some_avg10_max": max(float(row["scope_some_avg10"]) for row in rows),
        "host_some_avg10_max": max(float(row["host_some_avg10"]) for row in rows),
        "thrashing_reported": max(int(row["ballastd_thrashing"]) for row in rows),
        "swap_shown": max(int(row["swap_named_in_status"]) for row in rows),
    }


def warning(rows: Rows) -> Json:
    return {
        row["case"]: {key: int(value) for key, value in row.items() if key != "case"}
        for row in rows
    }


def recovered(raw: Path) -> Json:
    """The measurement of 24 December 2026, made before this harness existed."""
    console = json.loads((raw / "console.json").read_text())
    arms: Json = {}
    for arm in console["arms"]:
        data = json.loads((raw / f"{arm['file']}.json").read_text())
        arms[arm["file"]] = {
            "configuration": arm["configuration"],
            "gpu_gib": arm["gpu_gib"],
            "host_gib": arm["host_gib"],
            "total_gib": round(arm["gpu_gib"] + arm["host_gib"], 2),
            "short_tps_median": median(row["tps"] for row in data["short"]),
            "short_ttft_s_median": median(row["ttft"] for row in data["short"]),
            "long_ttft_s_median": round(median(row["ttft"] for row in data["long"]), 2),
            "parallel_tps": arm["parallel_tps"],
        }
    before = arms["base2"]
    return {
        "arms": arms,
        "against_base2": {
            name: {
                "decode_ratio": round(arm["short_tps_median"] / before["short_tps_median"], 3),
                "long_ttft_ratio": round(
                    arm["long_ttft_s_median"] / before["long_ttft_s_median"], 3
                ),
                "saved_gib": round(before["total_gib"] - arm["total_gib"], 2),
            }
            for name, arm in arms.items()
            if arm["configuration"] == "lean"
        },
    }


def summarise(run: Path) -> Json:
    raw = run / "raw"
    found: Json = {}
    if (raw / "console.json").exists():
        return {"recovered": recovered(raw)}
    for name, compute in (
        ("known", known),
        ("live", live),
        ("lifecycle", lifecycle),
        ("recovery", recovery),
        ("journal", journal),
        ("spikes", spikes),
        ("kv_spikes", kv_spikes),
        ("together", together),
        ("stops", stops),
        ("dashboard", dashboard),
        ("gate", gate),
        ("warning", warning),
        ("undeclared", undeclared),
        ("swap", swap),
    ):
        if (raw / f"{name}.csv").exists():
            found[name] = compute(read_csv(raw / f"{name}.csv"))
    for name, compute in (("overhead", overhead), ("api", api)):
        for daemon in ("production", "isolated"):
            if (path := raw / f"{name}_{daemon}.csv").exists():
                found.setdefault(name, {})[daemon] = compute(read_csv(path))
    if (raw / "speed.csv").exists():
        found["speed"] = speed(read_csv(raw / "speed.csv"), read_csv(raw / "speed_memory.csv"))
    if (raw / "adaptive.csv").exists():
        found["adaptive"] = adaptive_report.summarise(raw)
    if (raw / "protect.csv").exists():
        found["protect"] = protect_report.summarise(raw)
    if (raw / "trial_requests.csv").exists():
        found["trial"] = trial_report.summarise(raw)
    if (raw / "standin_requests.csv").exists():
        found["standin"] = trial_report.summarise(raw, "standin")
    if (raw / "shadow.json").exists():
        found["shadow"] = json.loads((raw / "shadow.json").read_text())
    return found


def verdicts(summary: Json, rules: Sequence[Json]) -> list[Json]:
    found = []
    for rule in rules:
        value: Any = summary
        for key in rule["metric"].split("."):
            value = value.get(key) if isinstance(value, dict) else None
        if value is None:
            verdict = "not measured"
        else:
            verdict = "pass" if OPERATORS[rule["op"]](value, rule["limit"]) else "FAIL"
        found.append({"id": rule["id"], "value": value, "verdict": verdict})
    return found


def table(head: Sequence[str], rows: Iterable[Sequence[object]]) -> list[str]:
    lines = [f"| {' | '.join(head)} |", f"| {' | '.join('---' for _ in head)} |"]
    lines += [f"| {' | '.join(str(cell) for cell in row)} |" for row in rows]
    return [*lines, ""]


def _flat(name: str, data: Json) -> list[str]:
    """A table for a group of equal records, or a list for single values."""
    records = {key: value for key, value in data.items() if isinstance(value, dict)}
    lines = [f"- `{key}`: {value}" for key, value in data.items() if key not in records]
    lines = [f"### {name}", "", *lines, ""] if lines else [f"### {name}", ""]
    by_shape: dict[tuple[str, ...], list[tuple[str, Json]]] = defaultdict(list)
    deeper = []
    for key, value in records.items():
        if any(isinstance(inner, dict) for inner in value.values()):
            deeper += _flat(f"{name}: {key}", value)
        else:
            by_shape[tuple(value)].append((key, value))
    for shape, found in by_shape.items():
        lines += table(["", *shape], [[key, *value.values()] for key, value in found])
    return ([] if lines == [f"### {name}", ""] else lines) + deeper


STOP_COLUMNS = {
    "time": "Time (UTC)",
    "workload": "Workload",
    "pool": "Pool",
    "room_gib": "Room GiB",
    "recorded_room_gib": "Recorded room GiB",
    "available_gib": "Available GiB",
    "wanted_gib": "Wanted GiB",
    "frees_gib": "Frees GiB",
    "low_s": "Low for s",
    "idle_min": "Idle min",
    "used_again_min": "Used again after min",
    "used_again_within_5_min": "In 5 min",
    "used_again_within_15_min": "In 15 min",
    "used_again_within_60_min": "In 60 min",
    "watched_after_min": "Watched after min",
}


def _cell(key: str, value: object) -> object:
    if key.startswith("used_again_within"):
        return "not judged" if value is None else "yes" if value else "no"
    return "-" if value is None else value


def _shadow(data: Json) -> list[str]:
    """The arms without their stops, then one table per distinct list of stops."""
    arms = {
        name: {key: value for key, value in arm.items() if key != "stops_made"}
        for name, arm in data["arms"].items()
    }
    lines = _flat("shadow", {**data, "arms": arms})
    alike: dict[str, list[str]] = defaultdict(list)
    for name, arm in data["arms"].items():
        alike[json.dumps(arm.get("stops_made", []))].append(name)
    for key, names in alike.items():
        stops = json.loads(key)
        if not stops:
            lines += [f"No stops: {'; '.join(names)}.", ""]
            continue
        lines += [f"### shadow: stops of {'; '.join(names)}", ""]
        lines += table(
            list(STOP_COLUMNS.values()),
            [
                [_cell(column, stop[column]) for column in STOP_COLUMNS]
                for stop in stops[:STOPS_SHOWN]
            ],
        )
        if len(stops) > STOPS_SHOWN:
            lines += [f"{len(stops) - STOPS_SHOWN} more stops are not shown.", ""]
    return lines


def digest(run: Path) -> str:
    """Changes with any raw file, and says nothing about their content."""
    total = hashlib.sha256()
    for path in sorted((run / "raw").iterdir()):
        total.update(f"{path.name} {hashlib.sha256(path.read_bytes()).hexdigest()}\n".encode())
    return total.hexdigest()


def render(run: Path, summary: Json, rules: Sequence[Json]) -> str:
    """The public part: verdicts of the rules that were measured, and aggregates."""
    lines = [START, "", f"SHA-256 of the private raw data: `{digest(run)}`", ""]
    judged = list(zip(rules, verdicts(summary, rules), strict=True))
    measured = [(rule, found) for rule, found in judged if found["value"] is not None]
    if measured:
        lines += ["## Rules", ""]
        lines += table(
            ["Rule", "Claim", "Limit", "Measured", "Verdict"],
            [
                [
                    rule["id"],
                    rule["claim"],
                    f"{rule['op']} {rule['limit']}",
                    found["value"],
                    found["verdict"],
                ]
                for rule, found in measured
            ],
        )
        missing = [rule["id"] for rule, found in judged if found["value"] is None]
        if missing:
            lines += [f"Not measured in this run: {', '.join(missing)}.", ""]
    lines += ["## Figures", ""]
    for name, data in summary.items():
        lines += _shadow(data) if name == "shadow" else _flat(name, data)
    return "\n".join([*lines, END])


def results(run: Path) -> tuple[Json, str]:
    rules = json.loads(Path(__file__).with_name("rules.json").read_text())["rules"]
    summary = summarise(run)
    return summary, render(run, summary, rules)


def main(run: Path) -> None:
    """Write the summary next to the raw data, and the results into the public report."""
    summary, text = results(run)
    write_json(run / "summary.json", summary)
    public = REPORTS / f"{run.name}.md"
    old = public.read_text(encoding="utf-8") if public.exists() else f"# {run.name}\n\n"
    before, _, rest = old.partition(START)
    after = rest.partition(END)[2]
    public.write_text(f"{before.rstrip()}\n\n{text}\n{after.lstrip(chr(10))}", encoding="utf-8")
    print(f"wrote {public.name}")
