# 0018: A benchmark users can run, and careful tuning from it

Status: accepted, December 2026.

## Question

The harness in `scripts/benchmark` makes published runs on one Linux box and is not in the wheel. How can a user see what ballastd costs
on their own machine, and get settings that follow from it, without risk to the work that runs?

## Decision

**`ballast bench`** measures two things. The harness and the benchmark share the percentile (nearest rank) and the timed requests, which are
now in `ballastd.bench`.

- The sweep of a daemon on this system, with the real probes and **no workloads**. The time is a lower bound: it grows with workloads.
- A **private daemon**: the real one with the `fake` driver, on a free loopback port, with a random token and a temporary state directory.
  It ends when its standard input closes, so a killed benchmark leaves no daemon running. Its admission figures show ballastd's own cost,
  not that of starting a program.

It allocates no memory to test with and never touches workloads. All the command asks of the daemon in use is its settings and safety
floors (`GET /settings/advanced`, `GET /status`).

**`ballast tune`** is a pure function of a result and the settings, and only ever asks for more care than what is set:

- a longer `sweep_interval_s`, from the median (other busy programs stretch the highest values), so that looking takes about
  `tune_sweep_percent` of the time, at most `tune_sweep_max_s`;
- on Windows a larger `commit_floor_bytes`: the swing of the free commit times `tune_swing_factor` plus `tune_spare_bytes`;
- safety floors of pools only as **advice**, with the line for `ballastd.toml`. A floor is part of the validated topology, the charges of
  workloads are checked against it at load, and ballastd never rewrites the user's file. The advice never exceeds what the largest
  workload leaves.

The floor advice uses the same function as `ballast calibrate` (`hostsetup.floor_for_swing`), and works on Windows and macOS too. The cap
differs: `tune_floor_max_percent` (25% by default) here, 50% in `calibrate`.

**`sweep_interval_s` can change while the daemon runs**, so that `tune` has something to apply on Linux and macOS. `[daemon]
sweep_interval_s` still works; two different values are refused, and so are values over one hour.

**No new settings mechanism.** The settings are rows in `[advanced]`, so CLI, file, HTTP and MCP come with them; `--set` changes one for one
run.

**Apply is bound to a `plan_id`**, a hash of the run and the exact changes. The daemon plans again in the same step and refuses
(`tuning_changed`) if they differ. It reads results from its own output folder only, and refuses one of another class of machine (system,
architecture, CPUs, GiB).

**MCP over stdio is a proxy**, so it is the daemon's machine that is measured: the daemon starts `python -m ballastd.bench.worker` as its own
process, one at a time, and ends it when the daemon stops.

**Raw data stays on the machine**, in `<output>/<run_id>/`: `raw.jsonl`, `result.json` (with the SHA-256 of the raw file) and `daemon.log`.
The default is `%LOCALAPPDATA%\ballastd\bench`, `~/Library/Application Support/ballastd/bench`, or `ballastd/bench` under `$XDG_DATA_HOME`
(`~/.local/share`). A folder in a checkout of ballastd is refused, and so is a network path as the setting, because opening one sends
credentials. A run never overwrites another, and ballastd deletes none. `raw.jsonl` and `result.json` name neither the machine nor its user;
`daemon.log` is the private daemon's error output as it is. Over HTTP and MCP a result is named by its run ID only.

**This is no adaptive mode** ([0012](0012-adaptive-auto-optimise.md) stays): nothing measures or changes by itself, and no setting of Auto
Optimise is proposed. It uses the shared settings book ([0016](0016-tunable-settings-books.md)).

## What it cannot do

It says nothing about the speed of models. Short runs on a busy machine are stretched. It does not know how much the memory of the
workloads moves by itself.
