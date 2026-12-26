# ballastd-coord

`bcoord` runs heavy jobs, such as builds, test suites and benchmarks, so that they disturb the
other work on the same computer less. It is an optional add-on of
[ballastd](https://github.com/PatrickBamber/ballastd), and it also works without it.

Status: an early version, not on PyPI yet. Linux, macOS and Windows, Python 3.11 or newer, no
dependencies, no root, no service in the background and no open port.

## Install

From a checkout of the repository:

```sh
uv tool install ./packages/coord
bcoord enable
```

Until `bcoord enable`, `bcoord run -- CMD` only runs `CMD`. `bcoord disable` turns it off again
and removes what `enable` wrote.

## Use

```sh
bcoord run -- make -j8                                # a batch job: gives way to other work
bcoord run --mem 8G -- pytest -q                      # waits until 8 GiB are free
bcoord run --class latency -- my-server               # goes before batch jobs
bcoord run --class benchmark --mem 2G -- ./bench.sh   # runs while no batch job does
bcoord status                                         # what runs, what waits and why
```

The exit code is that of the command. If a job waited too long, the exit code is 75 and nothing was
started. `--max-wait 0` does not wait at all.

| Class | Priority | Turns |
| --- | --- | --- |
| `latency` | more than normal | never waits for others |
| `batch` (default) | less than normal, nice 19 | waits while a benchmark waits or runs |
| `benchmark` | more than normal | one at a time, waits for the running batch jobs |

**Priorities are soft.** If the processor is idle, a batch job uses all of it. Only when it is short
does the batch job get a smaller share.

**A benchmark** never stops a job. It waits until the batch jobs end. A long batch job can let it
go first: call `bcoord checkpoint` between two steps. It returns at once if no benchmark waits,
and otherwise when the benchmark has ended. If a script of yours starts jobs
with `bcoord run` itself, it counts as paused while one of them pauses, or waits as a benchmark.

**Only jobs that were started with `bcoord run` take part.** A `latency` job and any other
program go on during a benchmark. `bcoord` is an agreement between programs that work together, not
a protection against others.

## Platforms

`bcoord status` says which platform it found and what each class gets there. Nothing needs root.

| | `linux-cgroup` (systemd user session) | `macos-qos` | `windows-priority` | `fallback-nice` (any other) |
| --- | --- | --- | --- | --- |
| `batch` | low cgroup weight and nice 19 | utility QoS and nice 19 | below normal priority | nice 19 |
| `latency`, `benchmark` | high cgroup weight | default QoS | normal priority | normal priority |
| `--mem`, benchmarks, checkpoints | yes | yes | yes | yes |
| `--cpus`, if allowed | a quota of the cgroup | pauses the job for part of the time | refused | refused |

**On Windows** a batch job and what it starts run below normal priority. Available memory is the lower of the free physical memory and
what may still be committed (physical memory and page file). What running jobs already use is not measured there, so the whole `--mem`
of each counts until it ends. The command runs as a child of `bcoord`, and Ctrl+C reaches it through the console. The settings and the
list are in `.config\bcoord` and `.local\state\bcoord` of your user folder, with the usual access rights of that folder.

**On macOS** a batch job gets the `utility` level: it may use every core, but goes after other work. `bcoord config set macos.batch
background` disturbs others even less, but keeps the job on the efficiency cores of Apple silicon and slows its disk access, also when
nothing else runs. So a batch job takes much longer then, even on an idle Mac. macOS never lifts `utility` again: a `latency` or `benchmark` job that a
batch job starts stays at that level, so start it on its own. `nice` changes only the nice value. Next to a task that needs four processors at once, on a MacBook
Pro (M2 Pro) with 24 busy processes, medians of five repeats:

| `macos.batch` | Slowest 5% of answers take | Batch work per second |
| --- | --- | --- |
| No batch jobs | 5.7 ms | |
| No `bcoord` | 36.4 ms | 371,000 |
| `nice` | 35.5 ms | 375,000 |
| `utility` (default) | 7.0 ms | 305,000 |
| `background` | 5.8 ms | 41,000 |

**`--cpus` on macOS** lets the job run and pause several times a second, so that it uses about that many processors on average. It is
not exact: on that Mac `--cpus 1` used 1.4 processors and `--cpus 2` used 2.7. It is meant for jobs that run out of control. The job gets a process group of its own and no keyboard input. What moves to another
process group is not limited. The limit
ends with `bcoord`: after `kill -9` the job goes on without one, or ends if it was paused at that moment. Processes of the job that
ignore a request to end also go on without a limit.

## Memory

`--mem` is a promise of the job, not a limit. `bcoord` compares it with the memory that is available,
less what other jobs were promised and do not use yet, less a reserve (`headroom`). On macOS, available means free, purgeable
and file-backed pages, and never more than the kernel itself counts as free. While macOS reports memory pressure, no job with `--mem` starts.

If a ballastd daemon runs and the `ballast` command is on the `PATH`, ballastd decides instead: the job
runs inside `ballast reserve --no-evict`. It counts together with the models that ballastd
manages, and no model is ever stopped for it. If a token is needed, `ballast` finds it as usual;
`bcoord` never reads it.

## Configuration

`bcoord enable` writes `~/.config/bcoord/config.toml` with the defaults:

```toml
[weights]
latency = 300
batch = 35
benchmark = 300

[memory]
headroom = "2G"

[wait]
longest_s = 900

[limits]
allowed = false

[macos]
batch = "utility"
```

Change it in the file or with the command:

```sh
bcoord config get                       # every setting, and the default of those that differ
bcoord config set weights.batch 50
bcoord config set memory.headroom 4G
bcoord config reset weights.batch
```

The settings are `weights.latency`, `weights.batch`, `weights.benchmark` (1 to 10000), `memory.headroom`, `wait.longest_s`,
`limits.allowed` and `macos.batch` (`utility`, `background` or `nice`). The command refuses what the file would refuse, changes only that one value and keeps your comments. It counts for
jobs that start afterwards.

`bcoord run --cpus N` is a hard limit and works only with `allowed = true`. It also slows the job down
when nobody else needs the processor, so use it only for jobs that run out of control.

## Agents

`bcoord enable --skill claude-code` or `--skill codex` also writes a short skill, which tells the
agent when to use `bcoord run`. There is no hook and no MCP server: the agent calls the command.

## What it stores

One small file for each running job in `~/.local/state/bcoord`, which only you can read: its class, the
name of the program or your `--label`, the memory and the process ID. It never stores arguments or
environment variables. The file goes when the job ends. If `bcoord` itself was killed with
`kill -9`, the command it started goes on, but is no longer on the list.

## Tests

```sh
cd packages/coord && uv venv && uv pip install -e . pytest mypy
.venv/bin/pytest -q && .venv/bin/mypy
scripts/smoke.sh   # installs into a temporary directory, runs it, also with a real ballastd
```

## Why

[Decision record 0011](https://github.com/PatrickBamber/ballastd/blob/main/docs/decisions/0011-coord-add-on.md)
has the reasons and the limits.
