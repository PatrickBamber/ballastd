# Benchmark methodology

What ballastd's benchmarks measure, how, and what they can't show. The index of all runs is
in the [README](README.md).

## Order of work

1. The pass/fail rules are in [`rules.json`](rules.json). They were committed before the
   harness ran for the first time, so the git history shows that they came first.
2. A short trial run finds faults in the harness. Its figures are not kept or scored.
3. The scored run writes raw files. Every table and verdict is computed from those files.
4. A rule that turns out to be badly chosen stays, with its result. A better one gets a new ID
   and applies from the next run.

A rule whose data was not collected is **not measured**, never passed.

## What is measured, and why

| Suite | Question | How | Where |
| --- | --- | --- | --- |
| `known` | Does ballastd report the memory a program really uses? | A small program allocates an exact amount: private memory, shared memory, a file that is only read, CUDA memory, and a mix. The usage of the same program with nothing allocated is subtracted | Isolated daemon |
| `live` | Does that hold for real models, and are their declared charges big enough? | The daemon's figures are compared with a separate reading of the cgroup files and `nvidia-smi` | Production daemon, read only |
| `overhead` | What does the daemon itself cost? | PSS, RSS and CPU time from `/proc`, once with no requests from the benchmark and once with one `GET /status` per second, as an open dashboard would cause | Production daemon, read only |
| `api` | How long do requests take? | One client, one request at a time, a new connection each, endpoints in shuffled order | Both |
| `lifecycle` | How long do start, renewal, stop and eviction take, and are they safe? | Small programs write down when they start, are ready and end. This separates the daemon's time from the program's own | Isolated daemon |
| `recovery` | What does a crash cost? | `SIGKILL` to the daemon while a workload runs | Isolated daemon |
| `journal` | How long do real models take to start and stop? | Read from the audit log that the production daemon already wrote | Production history |
| `speed` | How fast is the model that is running now, and what does it use? | Streamed requests to vLLM: three short prompts, two of about 9,000 tokens, then eight requests at once, per round | Production model |
| `speed_ab` | Does the lean Qwen4 configuration save the memory at about the same speed? | See [below](#the-qwen4-comparison) | Needs a model swap |

**ballastd does not predict memory.** The operator declares a charge for each workload, and
ballastd holds that amount until measured use catches up. So "accuracy" means two things here:
whether the measurement is right (`known`, `live` A1) and whether the declared charge was big
enough (`live` A2). A failed A2 is a fault of the configuration on that machine, which ballastd
is meant to show; it is not a measuring error.

The *isolated daemon* is the same code from the same commit, started as a separate systemd user
unit with its own delegated cgroup, state directory and loopback port. It uses the real
`process` driver, real cgroups and the host's real memory counters. The production daemon and
the models it runs are never stopped, restarted or changed for a benchmark. Memory for the
isolated tests is reserved with the production daemon first.

## Definitions

- **Usage**: `max(0, memory.current - inactive_file - active_file)` of the cgroup, plus the GPU
  memory of its processes as NVML reports it.
- **Start overhead**: the duration of `POST /leases` minus the time the program needed from its
  first line to being ready.
- **Percentiles** are nearest rank, without interpolation. With 20 samples p95 is the 19th
  value; with 10 it is the largest.
- **Decode speed**: `(completion tokens - 1) / (end - first token)` for one request.
- **GiB** is 2^30 bytes.

## Warm and cold

- `known` and `lifecycle` start a new process each time. The Python files are in the file cache
  after the first round, which counts like the others.
- `speed` measures a model that has been running for hours. One request that is not recorded
  precedes the first round. Long prompts begin with a unique marker, so that vLLM's prefix
  cache cannot answer them. Short prompts can hit it from the second round on.
- Cold starts of real models come only from `journal`, under whatever conditions there were.

## The Qwen4 comparison

The claim: a changed vLLM configuration lowered the measured memory from 62.1 to 33.7 GiB (68
to 40 GiB reserved) at about the same speed. Testing it again means stopping the model that is
in use, so it runs only with the owner's agreement. Design, rules S1 to S5:

- **Arms.** B: `--gpu-memory-utilization 0.50 --kv-cache-memory-bytes 10G`. A:
  `--gpu-memory-utilization 0.30 --kv-cache-memory-bytes 4G --max-num-seqs 32
  --engram-config '{"disk_offload": true}'`. The same image digest and model revision, and no
  speculative decoding in either, as in the original.
- **Order.** B A A B B A: three fresh starts of each arm, so that a drift over time hits both.
- **Per start.** Wait until ready, one unrecorded request, five rounds of `speed`, then read the
  memory after 60 s without requests.
- **Statistic.** The median per start, then the ratio of the medians of the three starts.
- **Load.** No other requests. vLLM's own counter must equal the number of requests sent, or the
  round is thrown away and repeated.
- **Not covered.** The quality of answers, and contexts so long that a 4 GiB cache is full.

## Known limits

- One machine, one GPU, one operating system. Nothing here says anything about discrete GPUs,
  AMD, macOS or Windows.
- `live` A1 reads the same kernel and driver counters as ballastd does. It finds mistakes in
  attribution, arithmetic and timing, not errors in the counters. `known` covers those, with
  small programs only.
- The state of `live` A2 was seen before its rule was written: all three workloads were above
  their charge. The rule is what ballastd's own setup guide asks for, and it was expected to
  fail.
- The figures of the original Qwen4 measurement were known when S1 to S5 were written.
- The machine is not idle: speech services stay loaded and other programs run. That is the
  normal state, but it adds noise.
- The lifecycle programs are tiny and exit at once. Real models add their own time, see
  `journal`.
- The isolated daemon polls readiness every 0.1 s. The default is slower, and adds up to one
  interval to a start.
- The journal covers several versions of ballastd and was not a controlled experiment.

## Raw data and privacy

Raw files hold sizes, times, counts, states and profile names. They hold no host names, user
names, addresses, paths, process IDs, lease owners, prompts or answers.
`scripts/check_benchmarks.py` runs in CI. It scans everything under `docs/benchmarks/`,
computes each summary and results table from the raw files again, and fails if one differs or if
a report quotes a decimal figure that the run's data does not contain.

## Running it

```sh
uv sync --extra dev
export PYTHONPATH=scripts
OUT=docs/benchmarks/runs/<date>-<name>
.venv/bin/python -m benchmark live --out $OUT
ballast reserve 8GiB --no-evict --no-scope -- .venv/bin/python -m benchmark isolated --out $OUT
.venv/bin/python -m benchmark journal --out $OUT
VLLM_PORT_KEY=... .venv/bin/python -m benchmark speed --out $OUT --model NAME
.venv/bin/python -m benchmark report --out $OUT
.venv/bin/python scripts/check_benchmarks.py --this-machine
```

`isolated` needs Linux with systemd 254 or later. `live` needs a running daemon that `ballast
status` can reach. Add `--quick` for a trial run, into a directory outside the repository.
