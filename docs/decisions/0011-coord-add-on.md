# 0011: An opt-in add-on for sharing the processor

Status: accepted as a separate package, December 2026. Nothing of it is published.

## Question

ballastd decides about memory. A test suite, a build and a benchmark on the same computer also
share the processor, and slow each other and the models down. What may help with that, how little of
it is enough, and where does it live?

## What a trial showed

Eight processors, twelve batch jobs next to one task that has to answer quickly, medians of five repeats:

| Control | Batch jobs per minute | Slowest 5% of answers begin at |
| --- | --- | --- |
| None | 106.6 | 134.4 ms |
| **Soft priority** (weights and `nice`) | 109.8 | 68.9 ms |
| Admission by memory | 106.2 | 117.3 ms |
| Hard processor limits | 85.3 | 65.7 ms |
| A benchmark that pauses the rest | 68.8 | 52 to 65 ms while it runs |
| Queues | 18.4 to 48.3 | |

So priority costs nothing and helps most. Limits and queues cost much of the throughput. The trial
could not create a shortage of memory, ran on one computer, and not next to real models.

## Decision

**A package of its own in this repository**, `ballastd-coord` in `packages/coord`, with the command `bcoord`.
It is not part of `ballastd`, and not an extra of it.

- An extra can only add dependencies. The code would then be in every installation of ballastd, or
  the extra would only point at another package anyway.
- It has to work without ballastd. As a part of it, a machine that only wants priorities would
  install a web server too.
- It has no dependencies, only Python 3.11 or later. ballastd does not import it, and it does not import ballastd: it
  runs the `ballast` command if there is one. The daemon, its leases and its database do not change.
- An extra `ballastd[coord]` can be added later as a shortcut that names the package. That needs the
  package on PyPI first.

**Versions and releases.** It has its own version, from 0.1.0, and its own changelog. Its releases need tags
of their own (`coord-v0.1.0`), a workflow of their own and another publisher on PyPI, as the workflow of ballastd
refuses any tag that is not its version. None of that exists yet. Until then it installs from a checkout.

*To do later, on its own:* the release workflow for `coord-v*` tags, with the same approval step as that of ballastd, and a
trusted publisher for `ballastd-coord` on PyPI.

**Settings.** Every setting can be changed in the file and with `bcoord config set`. The command edits the text, so comments
stay, and has no TOML writer to depend on. It then reads the result again and writes it only if exactly that one value changed.

**Off until asked for.** Without `bcoord enable`, `bcoord run` starts the command as it is and says so.
`bcoord disable` removes what `enable` wrote.

**Only what the trial supports**, in this order:

1. *Priority.* Batch work gets a low weight and `nice 19`, work that has to answer quickly a high weight. Nothing waits.
2. *Memory, only if a job names it.* With ballastd, `ballast reserve` holds it, without stopping anything
   else, and the job waits until it fits. So there is one record of memory. Without ballastd,
   the figures of the system decide, less what other jobs of `bcoord` have named and do not use yet.
3. *A benchmark alone.* New batch jobs wait for it. Running ones pause only where they
   call `bcoord checkpoint`. Nothing is stopped or frozen from outside. If they neither
   pause nor end in time, the benchmark does not start, as its figures would be worthless.
4. *Hard limits* only if the configuration allows them and the command asks for one.

## Platforms

Each platform is one class behind the same interface (`ballastd_coord/platforms`). The rest of the program does not ask where it runs.

| | Priority | Limits | Memory |
| --- | --- | --- | --- |
| `linux-cgroup`: a systemd user session | Weight of a scope, and `nice` | A quota | `MemAvailable` |
| `macos-qos` | The utility clamp of `taskpolicy`, or background QoS (`PRIO_DARWIN_BG`), and `nice` | Pausing the process group for part of the time | `vm_stat`, and the pressure of the kernel |
| `fallback-nice` | `nice` | Refused, with the reason | `MemAvailable` |

On macOS a process sets its own level and then becomes the command, so all it starts inherits that. No permission is
needed. The percentage of free memory that the kernel gives also counts memory in active use, so it is only an upper bound.

Batch jobs on macOS get `utility` by default. On a MacBook Pro (M2 Pro), next to 24 busy processes, the slowest 5% of answers of another task
took 7.0 ms with it, 5.8 ms with `background` and 36.4 ms with neither. A batch job did 82% of its work with `utility`, and 11% with
`background`. The rule fixed before that trial was: the most batch work among the levels within 1.25 times the best delay.
`utility` is at 1.22 times. `background` stays a setting, for who wants the least disturbance.
The price: a `latency` job that a batch job starts can leave the background, but not `utility`. macOS offers no way out of that clamp without root.

A weight counts only among the scopes of the same user. It does not reach containers and services of the
system.

On Windows a batch job runs below normal priority, which what it starts inherits. Weights and `--cpus` are left out there until
Job Object limits were measured.

## Safety

- No network, no daemon, no root. Jobs are known by small files in the user's own state directory (mode 0700).
- A job is alive as long as it holds the lock on its file. Process IDs decide nothing: in the trial another
  tool took living jobs in containers for dead ones because of them.
- A file holds the name of the program and an optional label, never its arguments or its directory: they can hold secrets.

## Jobs that outlive the shell (December 2026)

Over two days on one Mac, agents spent 6,365 s in 64 blocking shell waits, up to 557 s in one. So `bcoord submit` was added. The choices:

- **No daemon.** Each job has a supervisor of its own and a watchdog, which both end with it. Locks say who is alive, as for `bcoord run`.
- **The supervisor runs `bcoord run`**, so waiting, priority and memory work as before, and `bcoord run` itself did not change. If the supervisor is
  killed, `ballast reserve` still gives the memory back.
- **The record holds nothing that could be a secret**, so a job cannot be started again after a crash. It is `lost` instead of repeated: starting a
  command twice can do harm.
- **Waking an agent.** A finished process cannot wake an idle agent by itself. `t3 thread send` can: it starts a new turn. It is a
  command in the settings, not code for one app, and off by default, as a thread that waits for an answer would take the message as that answer.
  *Note:* [0018](0018-harness-adapters.md) replaces the T3 Code command as the default with a choice of harness.
- **Webhooks** go to this computer only, unless a setting allows others, with TLS. No redirect is followed.
- **The settings are in the file and the command line, not in ballastd's dashboard or MCP server.** ballastd does not know this add-on, and there is no MCP server (below). *Note:* [0018](0018-harness-adapters.md) adds one.

## Left out for now

- **Hooks that change an agent's commands.** They would alter a command after a person allowed it, and nothing shows yet
  that they are needed. The skill asks the agent to use `bcoord run` itself.
- **An MCP server.** To run commands through one would be remote execution, and the state is one command away for
  every agent that has a shell.
  *Note:* [0018](0018-harness-adapters.md) adds `bcoord mcp`; it starts commands only with `--allow-submit`.
- Several computers, queues, and pausing from outside.

## Open

Does it hold on a DGX Spark next to real models? Does it for batch work with many threads and much memory? Both need
measurements before this is recommended to anyone.
