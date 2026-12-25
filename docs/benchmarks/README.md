# Benchmark log

Every benchmark of ballastd, including the rules that failed. How they are made, and what they
can't show: [METHODOLOGY.md](METHODOLOGY.md). The pass/fail rules:
[rules.json](../../scripts/benchmark/rules.json). Raw data is kept privately under the run ID,
which is the name of the report.

| Date | ballastd | Hardware | Models | Workload | Headline | Report |
| --- | --- | --- | --- | --- | --- | --- |
| 2026-12-24 | 0.5.3, commit not recorded | DGX Spark, 121.6 GiB unified | Qwen4-35B-A3B (NVFP4, vLLM) | Original against lean vLLM settings | 62.1 to 33.7 GiB. Same writing speed, long prompts about a fifth slower to start | [2026-12-24-qwen4-lean-recovered](2026-12-24-qwen4-lean-recovered.md) |

## Adding a run

1. Commit any new rule first. Never change a rule that has been scored.
2. Follow [Running it](METHODOLOGY.md#running-it). The raw data goes to a private place outside
   this repository; the harness refuses to write it here.
3. Write what was found, what failed and what the data can't show above the computed results of
   `docs/benchmarks/<run-id>.md`. Add a line to the table above.
4. Run `python scripts/check_benchmarks.py --this-machine --data <private folder>`. CI has
   neither the data nor the names of your machine, so do this before you push.
