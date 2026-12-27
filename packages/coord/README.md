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

**Who goes first for memory.** When several jobs of a class wait with `--mem`, `queue.policy` orders them: `fifo`, `priority` (`--priority N`),
`shortest` (`--estimate SECONDS`), `fair_share` (by agent thread) or `deadline` (`--max-wait`). `first_fit` is no order. The default, `auto`, is
the policy of ballastd if that runs, else `first_fit`. A job goes ahead of all others once it has waited for `queue.ageing_s`. With
`queue.backfill = true` a job that fits may pass one that does not. A benchmark keeps its own turn, and a job that another job started does not queue.

As soon as any job has a tier or a dependency, the [critical path](#tiers-dependencies-and-the-critical-path) takes the place of that policy.

**A benchmark** never stops a job. It waits until the batch jobs end. A long batch job can let it
go first: call `bcoord checkpoint` between two steps. It returns at once if no benchmark waits,
and otherwise when the benchmark has ended. If a script of yours starts jobs
with `bcoord run` itself, it counts as paused while one of them pauses, or waits as a benchmark.

**Only jobs that were started with `bcoord run` take part.** A `latency` job and any other
program go on during a benchmark. `bcoord` is an agreement between programs that work together, not
a protection against others.

## Tiers, dependencies and the critical path

`run` and `submit` take these options:

```sh
bcoord run --tier background -- ./backup.sh       # critical, high, normal (default) or background
bcoord submit -- make                             # prints an ID, here BUILD
bcoord submit --depends-on BUILD -- pytest -q     # begins only after BUILD succeeded
bcoord submit --blocks TESTS -- ./fix.sh          # TESTS, which has not begun, waits for this one too
bcoord queue                                      # what runs, what is next, what is blocked, the critical path
```

`--depends-on` and `--blocks` take up to 32 IDs each, with commas or repeated. Up to 32 jobs that have not ended can block the same job. They are those of `submit`, `queue` and `status`, also of jobs
that `bcoord run` started. To block a job is the same as to be a dependency of it. So if the blocking job fails, the other one is not started,
also if it is of another thread: all jobs run as the same user.

**A job never starts before its dependencies succeeded.** This holds for every class, and also with `queue.critical_path = false`.

| What happens | Result |
| --- | --- |
| A dependency failed, was cancelled, gave up, or had a failed dependency itself | nothing is started, exit code 76. A submitted job is `dependency_failed`, with the reason |
| The same, with `--allow-failed-dependencies` | the job starts |
| Nobody saw the end of a dependency: `lost`, or its `bcoord` was killed | nothing is started, exit code 76, in any case: the command may still run |
| An ID is malformed, unknown or no longer remembered | refused, exit code 2 |
| `--blocks` names a job that has begun or ended | refused, exit code 2 |
| The jobs would wait for each other for ever, also through the job that started this one | refused, exit code 2 |
| `bcoord` is off | refused, exit code 2: nobody would look after the dependency |
| `links.json` is damaged | no job starts until it is readable or removed; `bcoord status` says so |

Time spent on dependencies does not count for `wait.longest_s` or for ageing. An explicit `--max-wait` counts all of it.

**The critical path.** The jobs that have not ended form a graph. For each of them:

- the *effective tier* is the highest of its own and of all jobs that wait for it, directly or not;
- the *length* is that of the longest chain that begins with it. Each job counts as 1. If any linked job has an `--estimate` (at most a year), seconds
  count instead, and a linked job without one counts as the mean of the others. What a running job has done already is not taken off.

The critical path begins with the job that has the highest effective tier, then the greatest length, and goes on to the dependent
that is first by the same rule. Ties go to the longer wait, then to the smaller ID.

**The order.** The highest score goes first. It is the sum of:

| Points | For |
| --- | --- |
| 30000, 20000, 10000, 0 | the effective tier: `critical`, `high`, `normal`, `background` |
| 4000 | being on the critical path |
| 2000 | unblocking at least one job |
| up to 1000 | the length, as a part of the longest one, if it unblocks any |
| up to 900 | 1 for each job that it unblocks, directly or not |
| -1000 to 1000 | `--priority` |
| `queue.ageing_boost` for each second | having waited longer than `queue.ageing_s` |

So a job never passes one of a higher effective tier, but by ageing. The points for ageing have no limit, so new work cannot hold back old
work for ever. With the defaults, a `background` job passes every new job after 700 seconds at the latest. Equal scores go to the longer wait, then to the
smaller ID.

This order counts for jobs of one class that wait for memory, and for benchmarks. A `batch` job without `--mem` starts at once if no
benchmark waits or runs, whatever its tier. It is in force only while some job names a tier or a dependency; otherwise `queue.policy` counts
as before. `queue.backfill` works with both. What a job that has begun waits for does not queue: neither what it started, nor what that depends on.
A job that uses `submit` counts as going on by itself. So inside a benchmark use `bcoord run --depends-on ID`, not `submit` and `wait`: a batch job
that the submitted one depends on would wait for the benchmark, until one of them gives up.

The queue is shown in the order in which jobs start: what a running benchmark waits for, `latency`, what a running `batch` job waits for, the
benchmarks, and then the `batch` jobs that they hold back. What a paused `batch` job started is one of the last. Benchmarks go by arrival while the critical path is not in force, as `queue.policy` is only for memory. Of the others, those that do
not queue for memory come first, as they start together. With `first_fit` or `queue.backfill`, a job that fits may start before one ahead of it.

`bcoord queue --json`, and `schedule` in `bcoord status --json`, have `order`, `benchmark_order`, `critical_path` (`current` is the job that has to end
first, `jobs` the whole path), `running`, `queued` (with `position` and `score`), `blocked` (with `waiting_on`) and `problem`.

## Jobs that outlive the shell

On Linux and macOS. On Windows these commands say that they are not possible yet.

An agent that waits in its shell for a long command can do nothing else. `submit` takes the same options as `run`, but
returns at once:

```sh
bcoord submit --mem 8G -- pytest -q          # prints the ID of the job
bcoord jobs                                  # yours and all others; --mine or --thread ID for one thread
bcoord status ID                             # its state, and why it waits
bcoord wait ID --timeout 60                  # 0 only if it succeeded, else its exit code or 1; 124 if it is not done yet
bcoord output ID --bytes 16K                 # the last part of what it printed
bcoord cancel ID                             # asks it to end, and forces it after jobs.grace_s
```

| State | Meaning |
| --- | --- |
| `queued` | waits for its turn or its memory |
| `running` | the command itself has begun |
| `succeeded`, `failed` | it ended, with this `exit_code` |
| `cancelled` | it was ended by `bcoord cancel` |
| `gave_up` | it waited longer than `--max-wait`; nothing was started |
| `dependency_failed` | a job that it depends on did not succeed; nothing was started |
| `lost` | nobody looked after it any more, so its end is not known |

A submitted job keeps two small processes besides `bcoord run` until it ends: about 18 MiB more for each job, measured on Linux (arm64). `submit` frees the
shell, but does not make a job faster; the agent hears of the end a few seconds later than with `run`, and needs an extra turn for it.

**What happens if**

- *the shell, the turn or the app of the agent ends:* the job goes on. With systemd it is also outside the service that started it. It does not survive a restart of the computer.
- *the command ends but leaves processes in the background:* those in its session are asked to end, and forced after `jobs.grace_s`. `jobs.end_leftovers = false` leaves them alone. The job counts as done after that, but its reservation goes with the command itself. A process that made a session of its own is not found.
- *`submit` is killed before the supervisor of the job has taken it over:* the job may become `lost`. It is then never
  started, and the same `--key` submits a new one.
- *the supervisor of the job is killed:* a second process ends the job, gives its memory back, records `lost` and still tells you.
- *both are killed at the same moment:* the command goes on and gives its memory back when it ends. The next
  `bcoord` command that looks at the jobs asks what is left to end, one after `jobs.grace_s` forces it, and once it is gone the job is `lost`. `bcoord wait ID` does
  all of that. Nobody is told in this case. If only processes without the environment of the job are left, they stay: nothing proves whose they are.
- *the supervisor is killed while it starts the command:* the command never begins, as it waits for a word of the supervisor.
- *a cancel arrives as the job ends:* the record says what really happened first. If the request reaches a command in the very moment in which it ends, the job counts as `cancelled`; its `exit_code` still says how the command ended.
- *a notification fails:* it is tried `notify_attempts` times. A receiver that got the message but answered too late gets it again. `bcoord status ID` shows why it failed. The state of the job does not change.
- *the same command is submitted twice:* two jobs, unless both have the same `--key`. Then there is one, also if both
  arrive at once. The same key with another command, other options or in another directory is refused. A repeated submission does not change who is told. A key counts for as long as the record is kept.

**Being told.** `bcoord wait` always works. A message is extra: `--wake`, or `jobs.wake = true`, runs the wake command of
`jobs.harness` for the thread of the job. Waking is off by default, and no wake command is set. If nobody can be woken (no thread, no
command, the program not found, an unknown harness), the job starts all the same. `submit` then says on stderr why and
to use `bcoord wait ID`. `submit --json` and the record have `wake`, which is true only if a wake command is set up for the job.
`submit --json` also has `wake_problem`. See [Any agent harness](#any-agent-harness).

`--notify COMMAND` runs a command (no shell) with the record as JSON on its standard input and in `BCOORD_JOB_ID`, `_NAME`, `_STATE`,
`_EXIT_CODE` and `_THREAD`. `--webhook URL` sends the same JSON with `POST`. It has to be on this computer, unless
`jobs.webhook_remote` allows others, and then only with `https`. Redirects are not followed. Being told twice is possible, so use
the ID.

**Whose job it is.** A job belongs to the thread in `--thread`, or in the first variable of `jobs.thread_env` that is set. The default
is `BALLAST_OWNER_THREAD`, which ballastd reads too. `jobs.thread_env` may not name a variable that can hold a secret, such as one
with `TOKEN` in its name. Another thread needs `--force` to cancel the job. If no variable names your thread, pass
`bcoord cancel ID --thread ID`. That prevents mistakes, not misuse: all jobs run as the same user. With `--mem` and ballastd, the
thread and the job are also shown at the reservation.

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
and file-backed pages, and never more than the kernel itself counts as free. While macOS reports memory pressure, no job with `--mem` starts,
with or without ballastd. If the pressure level cannot be read, `bcoord` says so and does not check it. If neither ballastd
nor the system says how much memory is free, a job with `--mem` waits.

If a ballastd daemon runs and the `ballast` command is on the `PATH`, ballastd decides whether there is room, and the job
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

[queue]
policy = "auto"
ageing_s = 300
ageing_boost = 100
default_tier = "normal"
critical_path = true
backfill = false

[limits]
allowed = false

[jobs]
keep_s = 259200
keep_finished = 200
active = 32
output = "8M"
shown = "64K"
wait_s = 60
grace_s = 10
end_leftovers = true
harness = "command"
thread_env = "BALLAST_OWNER_THREAD"
wake = false
wake_command = ""
notify = ""
webhook = ""
webhook_remote = false
notify_attempts = 3
notify_timeout_s = 20
notify_pause_s = 2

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
`queue.policy`, `queue.ageing_s` (0 to 86400, 0 is off), `queue.ageing_boost` (0.01 to 1000000), `queue.default_tier`, `queue.critical_path`, `queue.backfill`,
`limits.allowed`, `macos.batch` (`utility`, `background` or `nice`) and those of `[jobs]`, which the file explains. The command refuses what the file would refuse, changes only that one value and keeps your comments. It counts for
jobs that start afterwards.

`bcoord run --cpus N` is a hard limit and works only with `allowed = true`. It also slows the job down
when nobody else needs the processor, so use it only for jobs that run out of control.

## Agents

`bcoord enable --skill claude-code` or `--skill codex` also writes a short skill, which tells the agent when to use `bcoord`. For any
other program, `bcoord skill` prints the same text. There is no hook: the agent calls the command, or uses [`bcoord mcp`](#bcoord-mcp).

## Any agent harness

A *harness* is the program that runs your agent. `bcoord` assumes none. `jobs.harness` says how to meet it:

| `jobs.harness` | Thread of a job | Who is woken |
| --- | --- | --- |
| `command` (default) | the first variable of `jobs.thread_env` that is set | what `jobs.wake_command` runs; empty: nobody |
| `none` | the same | nobody |
| `t3-code` | `T3CODE_THREAD_ID`, then `jobs.thread_env` | `t3 thread send {thread} {message}`; `jobs.wake_command` is ignored |

`--thread` comes before any variable. A name that is not in the table, such as `my-agent`, breaks no command: nobody is woken, and
`bcoord` says so. Only a value that is no name (small letters, digits and `-`) is refused, as with every other setting.

**A command of your own.** `jobs.wake_command` is a program and its arguments. No shell reads it. `{thread}`, `{message}` and `{id}`
(the job) are filled in, also inside an argument such as `--to={thread}`. The name of the program cannot hold one. A thread is needed
only if `{thread}` is used. With a program `my-agent` that sends a message to a thread:

```sh
bcoord config set jobs.wake_command "my-agent send {thread} {message}"
bcoord submit --wake --thread ID -- pytest -q
```

**T3 Code** is a preset that you choose:

```sh
bcoord config set jobs.harness t3-code
bcoord submit --wake -- pytest -q
```

It starts a new turn in an idle thread. If the thread is busy, the message is its next turn. If it waits for an answer from you,
T3 Code takes the message as that answer, so do not use it in a thread that asks questions.

**Polling** works with every harness, and is what remains if nobody can be woken: `bcoord wait ID --timeout 60`, and again while the
exit code is 124.

**From an earlier build.** The defaults of `jobs.thread_env` (was `T3CODE_THREAD_ID`) and `jobs.wake_command` (was
`t3 thread send {thread} {message}`) changed. `bcoord enable` had written every default into the file, so such a `config.toml` still
holds both T3 Code values and works as before. Only without a file, or without those keys, run
`bcoord config set jobs.harness t3-code`, and do it before you repeat a `--key` or cancel a job that is still running: until then
`bcoord` does not know your thread. An installed skill that differs from the new text is left alone: remove the file and run
`bcoord enable --skill` again.

## `bcoord mcp`

For an agent that speaks the Model Context Protocol. It runs over stdio, with no port, no dependency and no state. Each tool runs the
real `bcoord` command. A generic client entry:

```json
{"mcpServers": {"bcoord": {"command": "bcoord", "args": ["mcp"]}}}
```

| Tool | Arguments |
| --- | --- |
| `get_status` | none |
| `list_jobs` | `thread?` |
| `get_job` | `job_id` |
| `wait_job` | `job_id`, `timeout_s?` (at most 300, default 60) |
| `get_output` | `job_id`, `max_bytes?` (at most 1 MiB, default 16384) |
| `cancel_job` | `job_id`, `thread?` |
| `submit_job`, only with `--allow-submit` | `command` (a list), `cwd?`, `class?`, `memory?`, `label?`, `key?`, `thread?`, `run_id?`, `max_wait_s?`, `tier?`, `depends_on?` and `blocks?` (lists of IDs, at most 32), `allow_failed_dependencies?`, `wake?` |

An answer about one job has `done`. A tool that fails answers with `isError` and `{"error": text}`.

Without `--allow-submit` an agent can look, wait and cancel. With it, it can also start commands, without a shell and with your rights.
A harness may ask you before it runs something in a shell, and an MCP tool can get around that. Add `"--allow-submit"` to `args` only
if that is what you want.

On Windows the server starts and `get_status` works. The job tools answer with the error that submitted jobs are not possible there.

## What it stores

One small file for each running job in `~/.local/state/bcoord`, which only you can read: its class, the
name of the program or your `--label`, the memory and the process ID. It never stores arguments or
environment variables. The file goes when the job ends. If `bcoord` itself was killed with
`kill -9`, the command it started goes on, but is no longer on the list.

`ended.json` holds the ID and the result of the last 512 jobs of `bcoord run`, for those that depend on them. `links.json` holds the IDs of
jobs that others block. Neither has a name, a command or an output.

A submitted job has a directory in `~/.local/state/bcoord/async` with its record and the last part of its output (`jobs.output`). The output is
what the command prints, so it can hold secrets if the command prints them. The record has the thread, the state, the times and the
exit code, but no arguments, environment, hooks or webhook addresses. Both go after `jobs.keep_s` seconds (three days), or when there are more
than `jobs.keep_finished` finished jobs, at the next `bcoord` command that looks at the jobs.

## Tests

```sh
cd packages/coord && uv venv && uv pip install -e . pytest mypy
.venv/bin/pytest -q && .venv/bin/mypy
scripts/smoke.sh   # installs into a temporary directory, runs it, also with a real ballastd
```

## Why

[Decision record 0011](https://github.com/PatrickBamber/ballastd/blob/main/docs/decisions/0011-coord-add-on.md)
has the reasons and the limits,
[0020](https://github.com/PatrickBamber/ballastd/blob/main/docs/decisions/0020-harness-adapters.md) those for harnesses and MCP.
