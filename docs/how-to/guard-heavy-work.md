# How to guard heavy work

The memory guard is for work that would push a machine out of memory although nothing was
declared to `ballastd`: parallel test runs, builds, and the like. It does two things. It
holds back and limits commands that you start with `ballast-guard`, and it watches for heavy
process trees that were started without it. All settings are in the
[memory guard reference](../reference/guard.md).

**By default the guard only lowers the priority of undeclared test runs and compilers.**
That frees no memory and stops no growth. What protects you by default is starting heavy work
with `ballast-guard`, so that it waits for room. Pausing is your choice.

## Run a heavy command under the guard

```sh
ballast-guard -- pytest -n auto
```

The guard lowers the workers to what is allowed (`max_workers`, `max_workers_total`), waits
while memory is short or `max_guarded` commands run, and then runs the command. Useful
options:

```sh
ballast-guard --wait 600 -- make -j16      # give up after 10 minutes (exit code 4)
ballast-guard --wait 0 -- cargo test       # refuse at once instead of waiting
ballast-guard --memory 2GiB -- ./train.sh  # say what a command without workers needs
ballast-guard --workers 2 -- tox -p 4      # fewer workers than allowed
ballast-guard --require-daemon -- tox -p 4 # fail instead of working without the daemon
```

Put this in front of the commands your coding agents and scripts run. A command started
inside another guarded one runs under its caps and takes no place of its own. Without a
daemon the wrapper says so and limits the command on its own.

## Guard a host whose daemon has no guard

```sh
ballast-guard watch
```

It runs in the foreground, opens no port, and counts commands that wrappers start without a
daemon. `--set NAME=VALUE` changes a setting for this run, `--once` looks once and ends.
When it ends, whatever it paused or lowered is put back.

## Let it pause work that nobody declared

```sh
ballast-guard set unmanaged_action=pause
```

From the warning level on it then pauses the newest heavy tree first and keeps the oldest
running, and resumes in turn once the level is normal. Read the limits below first.
`stop` goes further: at the critical level, after `stop_after_s`, it ends trees. Which kinds
it acts on is `act_on` (test runners and compilers; Node is left out, as coding agents run on
it). Name programs it must never touch in `protected_names`.

To put it back:

```sh
ballast-guard reset unmanaged_action
```

## Give guarded launches a hard limit (Linux)

```sh
ballast-guard set scope_limit_percent=150
```

Each guarded command then runs in a systemd user scope that may take at most 150% of what was
set aside for it. The kernel ends processes of one that needs more. `0`, the default, sets no
limit. Without a systemd user instance the wrapper says so and runs without one.

## See what it does

```sh
ballast-guard status   # level, figures, what is held, who waits
ballast-guard trees    # the heavy process trees
ballast-guard log      # what it saw and decided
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
`ballast-guard set max_workers=2`.

## What it cannot do

- **Lowering priority and pausing do not free memory.** Pausing only stops growth. If what
  already runs does not fit, only the end of a process helps.
- **It cannot make room by itself.** While a model, a virtual machine and other programs keep
  the machine at the warning level, `ballast-guard` waits. Unload or stop something, or give
  up with `--wait`.
- **Pausing a command of an interactive shell** (Linux, macOS) makes the shell report it as
  stopped. Type `fg` to continue it. Commands started with `ballast-guard` are meant to be
  paused.
- **A raised niceness cannot be lowered again** by an ordinary user, so `renice` is off.
- **Windows** pauses only where the system can do so safely, and can only end a process
  outright. **Linux** needs pidfd to pause. **macOS** is the only one with a compressor
  figure. macOS and Windows are tested in CI only.

## Try it without risk

```sh
python scripts/guard_demo.py                       # a real daemon that changes only what it started
python scripts/guard_unmanaged_demo.py             # Linux: undeclared trees, a killed guard, the wrapper alone
python scripts/guard_replay.py --table             # a made-up 16 GiB Mac, before and after
python scripts/guard_replay.py --scenario all      # the timelines, virtual clock
python scripts/guard_replay.py --baseline          # the same without the guard
```

The demo needs `pytest` and `pytest-xdist` (`--python` names another interpreter for the
tests) and, on Windows, a Python that is not from the Microsoft Store.

The replay is a model, not a measurement. Five test runs of eight workers start next to a
model, a virtual machine and Node:

| Setup | First step | Panic | Runs finished |
| --- | --- | --- | --- |
| Without the guard | none | at 67.5 s | 0 of 5 |
| Default settings, runs started as before | priority lowered at 30 s | at 67.5 s | 0 of 5 |
| Runs started with `ballast-guard` | first run held back at 30 s | never | 5 of 5 |
| `unmanaged_action=pause` | first pause at 34 s | never | 5 of 5 |

The held runs start only after the idle model is unloaded; with `--model-stays` they wait for
as long as it stays.
