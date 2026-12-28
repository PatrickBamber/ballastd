# Changelog of ballastd-coord

This add-on has its own versions. They do not follow the versions of ballastd.

## [Unreleased]

First version, 0.1.0, not released yet.

- `bcoord run` starts a command in a class: `latency`, `batch` or `benchmark`.
- `--mem` waits until the memory fits, and reserves it with ballastd if that runs.
- A benchmark waits for batch jobs and holds back new ones. `bcoord checkpoint` lets a long
  batch job pause for it.
- `bcoord status` shows what runs, what waits and why.
- What a class gets depends on the platform: a cgroup weight on Linux with systemd, quality of service on macOS, `nice` elsewhere.
- On macOS, `--mem` also looks at the memory pressure of the kernel, also when ballastd runs, and `--cpus` pauses the job for part of the time.
- Batch jobs on macOS run at the `utility` level: they use every core, but go after other work. `macos.batch` also takes `background` and
  `nice`. A `latency` job that such a batch job starts keeps the `utility` level. A configuration file that was made by an earlier build keeps its `background`; `bcoord config reset macos.batch` changes that.
- `bcoord config get`, `set` and `reset` show and change every setting from the command line.
- `bcoord enable` and `bcoord disable` turn it on and off. It is off after the installation.
- `bcoord submit` starts a job that outlives the shell or the turn of an agent, and prints its ID at once. `bcoord jobs`,
  `status ID`, `wait`, `output` and `cancel` follow it. `--key` makes a repeated submission return the same job.
- When a submitted job ends, `--wake` runs the wake command of the harness, `--notify` runs a command and `--webhook` calls an
  address on this computer. If nobody can be woken, the job starts all the same, `submit --wake` says so on stderr, and
  `bcoord wait` follows the job. Records and `submit --json` have `wake`, and `submit --json` also `wake_problem`.
- No agent harness is assumed. `jobs.harness` is `command` (default), `none` or `t3-code`. `jobs.thread_env` is now
  `BALLAST_OWNER_THREAD` and `jobs.wake_command` is empty. A configuration file of an earlier build keeps its T3 Code values and
  works as before; without them, set `jobs.harness` to `t3-code`.
- `bcoord skill` prints the instructions for an agent of any harness. `bcoord jobs --thread ID` and `bcoord cancel ID --thread ID`
  are for a harness without a variable.
- `bcoord mcp` serves the submitted jobs over MCP (stdio). It can start commands only with `--allow-submit`.
- Jobs know the agent thread they run for, and pass it on to ballastd with the memory they reserve.
- `bcoord disable` also removes its configuration directory if that is empty.
- `bcoord` starts its helper processes with `python -P`, so a file such as `selectors.py` in the working directory is not imported by them.
- Windows: a `batch` job runs below normal priority, and `--mem` also respects the commit limit. `--cpus` is not possible there.
- `queue.policy` says who goes first when several jobs of a class wait for memory, with `queue.ageing_s` and `queue.backfill`. `auto`, the default, is what
  ballastd says; without one it is `first_fit`, no order. `--priority` and `--estimate` are for the policies `priority` and `shortest`.
- Jobs have a tier and can wait for each other: `--tier critical|high|normal|background`, `--depends-on ID`, `--blocks ID` and
  `--allow-failed-dependencies` of `run` and `submit`, and the same fields of `submit_job` over MCP. A job never starts before its
  dependencies succeeded. If one did not, it ends with exit code 76 and nothing is started; a submitted one is then
  `dependency_failed`. Unknown IDs, more than 32 of them and circles are refused.
- As soon as a job uses one of these, waiting jobs and benchmarks go by the critical path: the tier, then the longest chain of jobs that wait
  for each other. A job that waited for longer than `queue.ageing_s` rises by `queue.ageing_boost` (100) points for each second.
  `queue.critical_path = false` turns the order off, and `queue.default_tier` (`normal`) is the tier of a job without one. Without
  tiers and dependencies nothing changes, and `--priority` means what it did.
- `bcoord queue [--json]` shows what runs, what is next, what waits for another job, and the critical path. `bcoord status --json`
  has the same as `schedule`. The queue is in the order in which jobs start, so benchmarks are by arrival unless the critical path is in force.
- `ended.json` and `links.json` in the state directory hold how the last 512 jobs of `bcoord run` ended, and which jobs block others.
- With a ballastd that enforces the commit limit, `--mem` waits until the job fits under it too.
- A submitted job that was recorded as `lost` before its supervisor was ready is never started, and stays `lost`. So a
  submission that is repeated with the same `--key` runs the command once.
- If neither ballastd nor the system says how much memory is free, a job with `--mem` waits. It ran unchecked before.
- While ballastd does not answer, `--mem` also counts what was promised to jobs that it holds memory for, less what they use. When it answers
  again, the memory of jobs that began in between counts, as ballastd holds none for them.
