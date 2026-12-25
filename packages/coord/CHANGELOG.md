# Changelog of ballastd-coord

This add-on has its own versions. They do not follow the versions of ballastd.

## [Unreleased]

First version, 0.1.0, not released yet.

- `bcoord run` starts a command in a class: `latency`, `batch` or `benchmark`.
- `--mem` waits until the memory fits, and reserves it with ballastd if that runs.
- A benchmark waits for batch jobs and holds back new ones. `bcoord checkpoint` lets a long
  batch job pause for it.
- `bcoord status` shows what runs, what waits and why.
- `bcoord config get`, `set` and `reset` show and change every setting from the command line.
- `bcoord enable` and `bcoord disable` turn it on and off. It is off after the installation.
