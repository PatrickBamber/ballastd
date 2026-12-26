# Benchmark log

Every benchmark of ballastd, including the rules that failed. How they are made, and what they
can't show: [METHODOLOGY.md](METHODOLOGY.md). The pass/fail rules:
[rules.json](../../scripts/benchmark/rules.json). Raw data is kept privately under the run ID,
which is the name of the report.

| Date | ballastd | Hardware | Models | Workload | Headline | Report |
| --- | --- | --- | --- | --- | --- | --- |
| 2026-12-26 | Shadow mode, replayed on a record of `GET /status` | DGX Spark 128 GB | Qwen4-35B-A3B, Qwen3 TTS, speech-to-text | 24 hours of real use: what Auto Optimise would have stopped | Balanced and Aggressive one stop each, not needed again in the two hours left. Tuned settings none. Too few to give a rate | [2026-12-26-spark-shadow-24h](2026-12-26-spark-shadow-24h.md) |
| 2026-12-26 | 0.6.2 with shadow mode, 3a8e613 | Made-up machine, 122 GiB | None: a stand-in server | Auto Optimise in the real daemon: defaults, tuned, and with protection after use | It does what its settings say. The tuned ones made 2 wrongful stops instead of 10; protection made none, but memory stayed short for longer | [2026-12-26-standin](2026-12-26-standin.md) |
| 2026-12-25 | 0.6.2 with settings under Advanced | Simulated machine, 120 GiB | Five made-up ones | Auto Optimise: which settings stop the fewest models that are wanted back within an hour | Acting later helps: 0.7 instead of 2.7 a day. Protecting recent use causes more kills. One rule of three failed | [2026-12-25-wrongful-stops](2026-12-25-wrongful-stops.md) |
| 2026-12-25 | 0.6.2 with settings under Advanced | Simulated machine, 120 GiB | Five made-up ones; Qwen4-35B-A3B as an advisor | The same with a corrected simulator, on 300 new days, and adaptive arms that start from the tuned settings | Tuned fixed settings win again. From the same start the controller is 5.8% worse and the learner level | [2026-12-25-adaptive-trial-2](2026-12-25-adaptive-trial-2.md) |
| 2026-12-25 | 0.6.2 with settings under Advanced | Simulated machine, 120 GiB | Five made-up ones; Qwen4-35B-A3B as an advisor | Auto Optimise: fixed, self-adapting, or advised by a model, on 300 simulated days | Tuned fixed settings win. Controller 9.7% worse, learner 22.8% worse, no proposal of the model adopted | [2026-12-25-adaptive-trial](2026-12-25-adaptive-trial.md) |
| 2026-12-25 | 0.6.0 with the fixes | DGX Spark 128 GB | None large: small programs | The findings of the first benchmark, measured again | Swap, warnings, simultaneous starts and idle use fixed. Spikes of 200 ms are still missed at times | [2026-12-25-ballastd-0.6.0-fixes](2026-12-25-ballastd-0.6.0-fixes.md) |
| 2026-12-25 | 0.6.0, 39f804d | DGX Spark 128 GB | None large: small programs, one prompt to Qwen4 | Short spikes, swap, vLLM's demand for memory | Spikes under 2 s are mostly missed, swap is not shown, `plan` and the dashboard do warn. Two faults found | [2026-12-25-spikes-and-swap](2026-12-25-spikes-and-swap.md) |
| 2026-12-25 | 0.6.0, 39f804d | DGX Spark 128 GB | Qwen4-35B-A3B, Qwen3 TTS, speech-to-text | Accuracy, overhead, latency, lifecycle, crash | 15 of 17 rules passed. Memory within 0.46%; all three models above their charge | [2026-12-25-ballastd-0.6.0-first](2026-12-25-ballastd-0.6.0-first.md) |
| 2026-12-24 | 0.5.3, commit not recorded | DGX Spark 128 GB | Qwen4-35B-A3B (NVFP4, vLLM) | Original against lean vLLM settings | 62.1 to 33.7 GiB. Same writing speed, long prompts about a fifth slower to start | [2026-12-24-qwen4-lean-recovered](2026-12-24-qwen4-lean-recovered.md) |

## Adding a run

1. Commit any new rule first. Never change a rule that has been scored.
2. Follow [Running it](METHODOLOGY.md#running-it). The raw data goes to a private place outside
   this repository; the harness refuses to write it here.
3. Write what was found, what failed and what the data can't show above the computed results of
   `docs/benchmarks/<run-id>.md`. Add a line to the table above.
4. Run `python scripts/check_benchmarks.py --this-machine --data <private folder>`. CI has
   neither the data nor the names of your machine, so do this before you push.
