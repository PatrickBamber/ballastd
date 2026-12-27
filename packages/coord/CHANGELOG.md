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
- On macOS, `--mem` also looks at the memory pressure of the kernel, and `--cpus` pauses the job for part of the time.
- Batch jobs on macOS run at the `utility` level: they use every core, but go after other work. `macos.batch` also takes `background` and
  `nice`. A `latency` job that such a batch job starts keeps the `utility` level. A configuration file that was made by an earlier build keeps its `background`; `bcoord config reset macos.batch` changes that.
- `bcoord config get`, `set` and `reset` show and change every setting from the command line.
- `bcoord enable` and `bcoord disable` turn it on and off. It is off after the installation.
- `bcoord submit` starts a job that outlives the shell or the turn of an agent, and prints its ID at once. `bcoord jobs`,
  `status ID`, `wait`, `output` and `cancel` follow it. `--key` makes a repeated submission return the same job.
- When a submitted job ends, `--wake` sends a message to the agent's thread, `--notify` runs a command and `--webhook` calls an address on this computer.
- Jobs know the agent thread they run for, and pass it on to ballastd with the memory they reserve.
- `bcoord disable` also removes its configuration directory if that is empty.
- Windows: a `batch` job runs below normal priority, and `--mem` also respects the commit limit. `--cpus` is not possible there.
- `queue.policy` says who goes first when several jobs of a class wait for memory, with `queue.ageing_s` and `queue.backfill`. `auto`, the default, is what
  ballastd says; without one it is `first_fit`, no order. `--priority` and `--estimate` are for the policies `priority` and `shortest`.
- With a ballastd that enforces the commit limit, `--mem` waits until the job fits under it too.
