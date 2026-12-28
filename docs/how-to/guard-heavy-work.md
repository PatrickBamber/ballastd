# How to guard heavy work

The memory guard is for work that would push a machine out of memory although nothing was
declared to `ballastd`: parallel test runs, builds, and the like. It does two things. It
holds back and limits commands that you start with `ballast guard`, and it watches for heavy
process trees that were started without it. All settings are in the
[memory guard reference](../reference/guard.md).

**By default the guard only lowers the priority of undeclared test runs and compilers.**
That frees no memory and stops no growth. To be protected, start heavy work with
`ballast guard`, or allow the guard to pause.

## Run a heavy command under the guard

```sh
ballast guard -- python -m pytest -n 8
```

The guard lowers the workers to what is allowed (`max_workers`, `max_workers_total`), waits
while memory is short or `max_guarded` commands run, and then runs the command. Useful
options:

```sh
ballast guard --wait 600 -- make -j16      # give up after 10 minutes (exit code 4)
ballast guard --wait 0 -- cargo test       # refuse at once instead of waiting
ballast guard --memory 2GiB -- ./train.sh  # say what a command without workers needs
ballast guard --require-daemon -- tox -p 4 # fail instead of working without the daemon
```

Put this in front of the commands your coding agents and scripts run. A command started
inside another guarded one runs under its caps and takes no place of its own. Without a
daemon the wrapper says so and limits the command on its own.

## Let it pause work that nobody declared

```sh
ballast guard set unmanaged_action=pause
```

From the warning level on it then pauses the newest heavy tree first and keeps the oldest
running, and resumes in turn once the level is normal. Read the limits below first.
`stop` goes further: at the critical level, after `stop_after_s`, it ends trees. Which kinds
it acts on is `act_on` (test runners and compilers; Node is left out, as coding agents run on
it). Name programs it must never touch in `protected_names`.

To put it back:

```sh
ballast guard reset unmanaged_action
```

## See what it does

```sh
ballast guard status   # level, figures, what is held, who waits
ballast guard trees    # the heavy process trees
ballast guard log      # what it saw and decided
```

## Choose limits for your machine

```toml
[guard]
max_guarded = 2
max_workers = 4
max_workers_total = 8
memory_budget_percent = 50.0
```

Put it in `ballastd.toml`, or change one value while the daemon runs with
`ballast guard set max_workers=2`.

## What it cannot do

- **Pausing does not free memory.** It only stops growth. If what already runs does not fit,
  only the end of a process helps.
- **It cannot make room by itself.** While a model, a virtual machine and other programs keep
  the machine at the warning level, `ballast guard` waits. Unload or stop something, or give
  up with `--wait`.
- **Pausing a command of an interactive shell** (Linux, macOS) makes the shell report it as
  stopped. Type `fg` to continue it. Commands started with `ballast guard` are meant to be
  paused.
- **A raised niceness cannot be lowered again** by an ordinary user, so `renice` is off.
- **Windows** pauses only where the system can do so safely, and can only end a process
  outright. **Linux** needs pidfd to pause. **macOS** is the only one with a compressor
  figure.

## Try it without risk

```sh
python scripts/guard_demo.py                       # a real daemon that changes only what it started
python scripts/guard_replay.py --scenario all      # a made-up 16 GiB Mac, virtual clock
python scripts/guard_replay.py --baseline          # the same without the guard
```

The demo needs `pytest` and `pytest-xdist` (`--python` names another interpreter for the
tests) and, on Windows, a Python that is not from the Microsoft Store.

The replay is a model, not a measurement. In it the default settings do not prevent the
failure when the test runs are started without `ballast guard`; `unmanaged_action=pause` or
`stop` does, and so does starting the runs with `ballast guard`, which then wait until the
idle model is unloaded.
