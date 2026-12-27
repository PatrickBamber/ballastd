# Tutorial: Coordinating heavy jobs with bcoord

In this tutorial you will enable `bcoord` (`ballastd-coord`), run batch and foreground jobs
with soft OS priorities, see how benchmarks wait for batch jobs to finish or pause at a
checkpoint, and (on Linux and macOS) run a background job that outlives your shell.

`bcoord` works standalone and automatically coordinates memory with `ballastd` when a daemon
is running and `ballast` is on `PATH`.

## Prerequisites

- Python 3.11 or later.
- `ballastd-coord` installed from a repository checkout:

```sh
uv tool install ./packages/coord
```

## 1. Enable bcoord and check your platform

Until you enable `bcoord`, `bcoord run` executes commands unchanged. Turn it on:

```sh
bcoord enable
bcoord status
```

`bcoord status` reports the detected platform backend (`linux-cgroup`, `macos-qos`,
`windows-priority`, or `fallback-nice`), what each scheduling class receives on your OS, and
any currently active jobs.

## 2. Run a batch job and a latency job

By default, `bcoord run` uses the `batch` class (low priority when CPU is contended, full
CPU when the machine is idle):

```sh
bcoord run -- python -c "print('batch work done')"
```

For foreground or interactive work that should never wait for benchmarks and should stay
responsive ahead of batch jobs, use `--class latency`:

```sh
bcoord run --class latency -- python -c "print('latency work done')"
```

## 3. Reserve memory for a job

Pass `--mem SIZE` to wait until the requested memory is available before starting:

```sh
bcoord run --mem 512M -- python -c "print('memory checked')"
```

- If `ballastd` is running and `ballast` is on `PATH`, `bcoord` runs the command inside
  `ballast reserve --no-evict` so it shares the daemon's memory ledger without evicting
  loaded models.
- Otherwise, `bcoord` checks host free memory minus `memory.headroom` (default `2G`) and
  minus what other running `bcoord` jobs promised and have not allocated yet.

## 4. Yield to a benchmark with `bcoord checkpoint`

A `benchmark` job waits for running `batch` jobs to finish (or pause) so its measurements
are not noisy. Long-running batch scripts can yield cleanly between stages by calling
`bcoord checkpoint`:

```sh
bcoord run -- sh -c '
  echo "stage 1"
  bcoord checkpoint
  echo "stage 2"
'
```

If no benchmark is waiting, `bcoord checkpoint` returns immediately. If a benchmark is
waiting, it pauses the batch script until the benchmark finishes.

To run a quiet benchmark:

```sh
bcoord run --class benchmark -- python -c "print('quiet benchmark')"
```

## 5. Run a job that outlives your shell (Linux and macOS)

> **Platform note:** `bcoord submit`, `jobs`, `wait`, `output`, and `cancel` are available
> on Linux and macOS. On Windows these commands exit cleanly with an unsupported-platform
> message.

When a build or test suite takes minutes and you do not want to block your shell or agent
turn, submit it in the background:

```sh
JOB_ID=$(bcoord submit --mem 1G -- python -c "import time; time.sleep(2); print('finished')")
bcoord jobs
bcoord status "$JOB_ID"
bcoord wait "$JOB_ID" --timeout 30
bcoord output "$JOB_ID" --bytes 4K
```

- `bcoord wait` exits `0` only if the job succeeded, `124` if it is still running when
  `--timeout` expires, or the job's non-zero exit code / `1` on failure.
- `bcoord cancel "$JOB_ID"` asks the job to terminate cleanly and forces it after
  `jobs.grace_s` seconds.

## 6. Turn bcoord off (optional)

To revert `bcoord` to pass-through mode and remove its config file:

```sh
bcoord disable
```

## Next steps

- Full CLI and `config.toml` lookup: [bcoord reference](../reference/bcoord-reference.md).
- How `bcoord` schedules classes and avoids deadlocks:
  [ADR 0017](../decisions/0017-bcoord-scheduling-and-coordination.md).
- Integrating `bcoord` into any agent or automation workflow:
  [How to integrate any agent or MCP client](../how-to/integrate-any-agent-or-mcp-client.md).
