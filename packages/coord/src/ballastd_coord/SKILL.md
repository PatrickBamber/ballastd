---
name: bcoord
description: Run heavy commands (test suites, builds, benchmarks, data jobs) with bcoord so that they do not slow down models, the user or other agents on this computer. Use before starting any command that keeps several processors busy for more than about a minute, needs gigabytes of memory, or measures speed.
---

# Heavy commands with bcoord

Put `bcoord run` before a heavy command. It ends with the command's own exit code.

| Work | Command |
| --- | --- |
| Test suite, build, conversion | `bcoord run --class batch -- pytest -q` |
| The same, and it needs much memory | `bcoord run --class batch --mem 8G -- make all` |
| Something that must answer quickly | `bcoord run --class latency -- ./server` |
| Measures speed | `bcoord run --class benchmark -- ./bench.sh` |
| Takes longer than about a minute | `bcoord submit --wake -- pytest -q` |

- A batch job only gives way to others. It does not wait, unless its memory does not fit or a benchmark runs.
- If `bcoord` waits, it says why. Do not start the command a second time and do not leave `bcoord` out to get around it.
  Exit code 75 means that it gave up and started nothing: tell the user the reason it gave.
- A long loop of your own can call `bcoord checkpoint` between two pieces of work. It pauses there while a benchmark runs.
- `bcoord status` shows what runs and waits.
- `bcoord submit` prints a job ID at once. Do other work or end your turn. With `--wake` a message starts your next turn when the job
  ends; this needs T3 Code. Do not use it if you are about to ask the user a question. Without it, call
  `bcoord wait ID --timeout 60` (exit code 124: not done yet). Do not poll `bcoord status` in a loop.
- After it ended, read `bcoord status ID` and `bcoord output ID --bytes 16K`. `bcoord cancel ID` ends a job that you no longer need.
- Add `--key NAME` if you may submit the same work twice: the second time returns the first job.
- Models that ballastd manages are not run this way: use the leases of ballastd.
- Give a `--label` only without secrets, as other programs of this user can read it.
