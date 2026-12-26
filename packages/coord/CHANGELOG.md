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
- `bcoord disable` also removes its configuration directory if that is empty.
- Windows: a `batch` job runs below normal priority, and `--mem` also respects the commit limit. `--cpus` is not possible there.
- With a ballastd that enforces the commit limit, `--mem` waits until the job fits under it too.
