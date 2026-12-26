# Benchmark methodology

What ballastd's benchmarks measure, how, and what they can't show. The index of all runs is
in the [README](README.md).

## Order of work

1. The pass/fail rules are in [`rules.json`](../../scripts/benchmark/rules.json). Each was
   committed before its suite ran for the first time: K to S first, M, G and W later, before the
   suites that they judge.
2. A short trial run finds faults in the harness. Its figures are not kept or scored.
3. The scored run writes raw files to a private place. Every table and verdict is computed from
   those files.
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
| `spikes` | Which cheap method sees a short memory spike? | A program takes 512 MiB more for 50 ms to 3 s. Compared: ballastd's own sampled peak, the kernel's `memory.peak` after a reset, and a reading every 20 ms. For the KV cache, `/metrics` of the running model is read all along one prompt of about 9,000 tokens | Isolated daemon, production model |
| `pressure` | Does ballastd keep a second model from pushing the machine into swap, does it notice swap, and does it warn as vLLM would? | See [below](#swap-and-the-second-model) | Isolated daemon |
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

## Swap and the second model

On unified memory a second large model may not fail: the machine swaps, and both crawl. Doing
that on a machine in use would stop its services, so the parts are tested one by one:

- **The gate** (G1, G2). A reservation in the isolated daemon takes the rest of the ledger. A
  second program that does not fit is asked for at rest, and while the first one is still loading
  and the memory looks free.
- **A wrong declaration** (G3). A program that takes 1 GiB declares 256 MiB. It is admitted, as
  ballastd can only trust the declaration. Is it named afterwards?
- **Swap itself** (G4, G5). `memory.high` of one 768 MiB program is lowered to 384 MiB, so that
  only its own cgroup swaps. It then touches its pages slowly. This stays far below the pressure
  at which admissions stop, so it shows what is *visible*, not that the guard trips.
- **vLLM's own demand** (W1 to W3). The real command line plans programs whose command carries
  `--gpu-memory-utilization`. The same is looked at once in the real dashboard.

Two real large models at once were not tested. That needs the owner's agreement.

## The adaptive trial

Would Auto Optimise do better if it adapted itself? The arms and the reasons:
[decision 0012](../decisions/0012-adaptive-auto-optimise.md). Rules T1 to T11.

- **Simulated, not measured.** Doing this on a machine in use would load and stop its models for weeks. A
  simulated machine has 120 GiB, five models whose sizes and load times are of the order seen in the
  journal, jobs, and other programs that grow. Time is virtual, in steps of 5 s.
- **Faithful where it matters.** The settings, their ranges and the rule for recent use are ballastd's own code. A test
  runs the real `Optimiser` on the same machine: its trigger, pause and choice must give the same stops, in all five kinds of
  days. Not compared: how it reads whether a model is idle, its second question right before a stop, and releases that fail.
- **Five kinds of days:** agents that come back often, users who change models by the hour, jobs that reserve memory,
  other programs that grow, and one that changes from day to day. Three days per seed.
- **Three sets of seeds.** 8 to tune the fixed settings, 10 to check the advisor's proposals, 20 to score. Every arm sees the
  same 20 x 5 x 3 = 300 days.
- **Statistic.** The ratio of the mean cost, with a 95% interval from 4000 bootstrap samples of the seeds. Seeds differ
  a lot, so all arms are compared on the same ones.
- **The advisor** gets five short requests at a temperature of 0.7. An answer that is not complete, or has a value out of
  range, counts as no proposal. It is never repaired.
- **Known before the rules were written.** Two trials of the harness on seeds 1 to 5, which belong to no set. In the
  second one the tuned fixed settings won.
- **A second run.** A review of the first one found faults in the simulator, and that the learner had started from the
  worst fixed settings. Both runs are kept. The second one has new days (seeds 4000 to 4019), and three more arms: a controller
  and a learner that start from the tuned settings, and a learner that starts from Balanced. They are held to the same limits,
  but are not among the rules, as they were added after the first result. The code was committed before the run.
- **Not covered.** Real people, real programs, wrong readings, and stops that fail. A small difference here says nothing
  about a real machine.

## Wrongful stops

A stop that takes a model from somebody who still wants it is worse than a few seconds of waiting. The adaptive trial
counted waiting. Two parts look at the wrongful stops themselves:

**Simulated** (suite `protect`, rules U1 to U3). The same machine and days as the adaptive trial. A stop is wrongful if
its workload is needed again within an hour; 5 and 15 minutes are counted too. 180 settings are tried on 8 tuning seeds,
from 0.5 to 10% free memory, and with up to four hours of protection after use. *Careful* is the one with the fewest
wrongful stops among those that make nobody wait longer and run out of memory no more often than Balanced. It is
then scored on 20 new seeds (5000 to 5019). A trial on seeds 1 to 5 was seen before the rules were written.

**Observed** (suite `shadow`). `observe.py` asks a daemon in real use for `GET /status` every 5 s, with the read token, and
writes down the free memory and when each workload was last used. It cannot stop anything: the daemon refuses every
change with that token. The code of the shadow mode (`ballastd/shadow.py`) then decides on these records what each
arm would have stopped, and looks when that workload was used next.

- All arms see the same records, so they differ only in their settings.
- After a stop in the shadow the workload counts as gone and its memory as free, until it is used again. Then it
  counts as loaded again, and the wait is the usual time of its start.
- Each stop is listed with its time, the free memory and when its workload was used again. A window that the record does not
  cover to its end counts as *not judged*, never as "not needed". `--hours` leaves out what came later.
- *Balanced* and *aggressive* are the defaults, as the record does not hold the settings of the machine. *Always-low* acts as if memory
  were always short: it tests the choice of the moment, and is no proposal.
- When a workload counts as idle was decided by the recorded daemon, so other limits for that can't be tried on a record.
- **Limits.** People do not notice the shadow, so nobody waits less because of the memory it would have freed. The use of
  a server is read every 15 s, so a request that begins just before a stop is counted as missed, though the real daemon asks
  again right before a stop. One machine and a few days are few.

**Tried with real models** (suite `trial`, rules V1 to V7). A second daemon runs copies of two language models, one at a time, on
loopback ports. The daemon in daily use goes on with its speech services; only its language model is stopped for the trial, and
then given back with the same owner and timers. Three arms: the defaults, the tuned settings (below 3% for 15 s, a pause of 30 s),
and the tuned settings with protection after use.

- The trial consists of short blocks. In each one a model is used, another program takes memory while the model is idle, and somebody wants the model again 190 to 225 s after its last use. Each arm gets the same block, one after the other, in an order that changes.
- *Pairs* (defaults and tuned): 4 to 9% of the memory stays free, where only the defaults act. The pairs end once 5 of them differ, or after 8. If all 5 point the same way, chance does that in 1 of 32 trials (V7, sign test). That is the smallest number that can reach 5%, so more pairs would only cost time.
- *All three arms*, two blocks: the other program takes more than there is, or leaves 0.5 to 2.5%. Protection after use can make a difference only here. Two blocks show whether it does what it should. They prove no difference.
- Between the two parts one change to the other model and back. Speech and transcription in every block.
- The first design had nine runs of 15 minutes. It was replaced before any scored run, as most of its time could not tell the arms apart. Rules V1 to V6 stayed as they were and compare only blocks that both arms had. V7 is new.
- Time runs ten times faster: a model is idle after 90 s instead of 15 minutes, and 30, 90 and 360 s stand for 5, 15 and 60 minutes. How long the memory has to be low, the pause and the start of a model are not faster, so waiting for a start weighs more than in real use.
- The other program never takes the last 5 GiB. Where a real one would go on and something would be killed, it counts `out_of_memory` and stops there.
- **Limits.** The plans are drawn with far more shortage than this machine sees. They show that the real daemon behaves like the simulated one, not how often anything happens. Every model in it is wanted again, so every stop is a wrongful one: the trial shows who stops, not how often a stop is wrongful in daily use. The speech services report no figures of their use, so Auto Optimise never stops them.

**Tried with stand-ins** (suite `standin`, rules N1 to N7). The trial with real models has to stop a model in daily use, so it waits for
the owner's agreement. This suite needs none: the blocks, arms, seed and times are the same, but the memory of the machine is made up,
and the model is a small server without weights that reports vLLM's figures.

- **Real:** the daemon, its HTTP interface, how it reads the use of a server, the decision, the guard before a stop, and the settings.
- **Made up:** the memory, the other program (the same speed and the same last 5 GiB as in the trial), the driver, and the start of a model, which always takes 98 s, the usual time in the journal of the machine in use.
- Every run has a daemon and a machine of its own, so all go on at once, and all 8 pairs are played. If the process is ever more than 1 s late, the run does not count.
- **Not shown:** that vLLM gives its memory back, how long a start takes under load, and what speech services notice. No change to another model, no speech. A pass here is no pass of V1 to V7.
- **Known before the rules were written.** Sped-up trials of the harness with other blocks. The rules are those of the trial, word for word but for the stand-ins.

## Contamination

- A `speed` round is repeated if vLLM counted other requests than ours, and the suite stops if
  the model stays busy. The number of repeated rounds is in `run.json`.
- `live`, `overhead` and `api` run whatever the machine is doing, as the daemon has to work then
  too. An answer other than 200 ends the run without a result.
- A file round counts only if the file's pages were charged to the program that read them.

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

Raw data, logs and details of the environment are kept, but privately. This repository holds the
harness, this page and one summary per run with aggregates only: medians, percentiles, extremes,
pass counts and the class of the hardware. A summary carries a SHA-256 over its raw files, so
that the data can later be shown to be the one that was summarised.

`scripts/check_benchmarks.py` runs in CI. It fails if anything but a summary is added to
`docs/benchmarks/`, if raw data is pasted into a page or tracked anywhere in the repository, and
if a page holds a host or user name, a private address or path, or a secret. With `--data` it
also computes the results again from the private data and fails if they differ, or if a page
quotes a decimal figure that the data does not contain. It can't tell whether a whole number is
right, or whether a figure stands next to the right words: that takes a reader.

## Running it

```sh
uv sync --extra dev
export PYTHONPATH=scripts
OUT=<private folder>/<date>-<name>
.venv/bin/python -m benchmark live --out $OUT
ballast reserve 8GiB --no-evict --no-scope -- .venv/bin/python -m benchmark isolated --out $OUT
ballast reserve 8GiB --no-evict --no-scope -- .venv/bin/python -m benchmark pressure --out $OUT
ballast reserve 8GiB --no-evict --no-scope -- .venv/bin/python -m benchmark spikes --out $OUT
.venv/bin/python -m benchmark journal --out $OUT
VLLM_PORT_KEY=... .venv/bin/python -m benchmark speed --out $OUT --model NAME
VLLM_PORT_KEY=... .venv/bin/python -m benchmark adaptive --out $OUT --model NAME
.venv/bin/python -m benchmark report --out $OUT
.venv/bin/python scripts/check_benchmarks.py --this-machine --data <private folder>
```

`isolated`, `pressure` and `spikes` need Linux with systemd 254 or later, and `spikes` a kernel
that can reset `memory.peak` (6.12). `live` needs a running daemon that `ballast status` can
reach. Add `--quick` for a trial run. `report` writes the results into
`docs/benchmarks/<run-id>.md`.
