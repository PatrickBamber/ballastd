# 0024: a guard for heavy work that nobody declared

Status: accepted, December 2026.

## Context

A Mac with 16 GiB stopped with a kernel panic: the memory compressor ran out of segments.
Several parallel test runs were started by coding agents next to a model, a virtual machine and
Node. None of them had asked `ballastd` for memory. The guard of
[0021](0021-macos-pressure-guard-and-crash-log.md) gates declared admissions only, so it had
nothing to refuse, and the pile-up ran on. A replay of it (`scripts/guard_replay.py
--baseline`) shows the same: `HostGuard` would refuse a declared request, but is never asked.

## Decision

**Two things, apart from the ledger.** A wrapper, `ballast-guard -- CMD`, asks before heavy
work starts, caps its workers and waits for room. An engine looks at the host and at all
process trees, and may act on the heavy ones. Its figures are estimates and never enter the
ledger; the invariants of admission and release are unchanged.

**Admission is the default protection; acting on processes is limited.** Undeclared test runs
and compilers are only lowered in priority by default, which frees no memory and stops no
growth. Pausing and stopping are settings that a user turns on. Stopping needs the critical
level for `stop_after_s`. Guarded launches, which the user started through the guard, may be
paused.

**Pausing is not freeing.** It stops growth, so that what runs can finish and give memory
back. One tree always keeps running, and no pause lasts longer than `max_pause_s`.

**Nothing is left held.** What is paused or lowered is written to a journal before it is done,
a watchdog process resumes it if the daemon dies or hangs, and the next start recovers the
journal. A process is named by PID and start time and proven right before each signal.
Each run has a token of its own, kept in a lock file. Every save takes that lock before anything
is paused, and the watchdog takes it for each single release and checks the token under it. So
it never undoes what a daemon that took over has paused. The inode and the time of the journal
cannot prove that: a daemon replaces its own file at each save, and a clock can be set back.
A daemon that takes over while something is still paused has its own watchdog running first, or
leaves the journal alone. It then writes its token at once and keeps the old records, so a full
disk or a failed look at the processes does not delay that. Until the token is written, its
watchdog may also release for the run whose journal the daemon has read. The daemon looks that up
before it reads the records and tells the watchdog, which never looks for itself: by then the
lock file may name a later daemon. A token that cannot be written completely is replaced by the
one before. If a later daemon has taken over, the pauses are left to that one.
The daemon too takes the lock for each single change of a process, also in recovery, and checks
the token under it. Without that, one that was replaced could resume what its successor had paused
between the check and the signal. A run that has lost the journal never takes it back. What it
holds and the journal does not list, it still releases: a process is listed before it is paused,
so its successor has not paused that. Where the lock file cannot be written it is locked as it is.
If there is none and none can be created, there is nothing to lock, and that is checked right
before the signal instead.
The run before may still be alive and pause more after the new one has read the journal. So a
takeover also proves, under the lock, that the file is still the one that was read: the same inode,
time and content. If not, nothing is replaced, the journal stays with the run before and its
watchdog, and the new run reads it again. It still takes over from that run only.
The run before may also have saved a record and pause the process only after the new one has
released it. The file is then still the one that was read. So the new run releases those records
once more as part of the takeover, under the same lock and before its token is written: the run
before can pause nothing meanwhile, nor after it. If one cannot be released then and no watchdog
of the new run is ready, the journal stays with the run before.
Ending a process is recorded nowhere, so the journal is taken over before the first one is ended,
and each one is ended under the lock.

**It works without a daemon.** `ballast-guard watch` runs the same engine in the foreground
and opens no port. The wrapper counts other wrappers through private slot files.

**A separate entry point.** `ballast-guard` (`python -m ballastd.guard`) does not touch
`cli.py`, which another change is editing.

**Tickets, not leases.** `POST /guard/tickets` holds a place that ends if it is not renewed
(`ticket_ttl_s`). It reserves nothing in the ledger.

## Consequences

- With the default settings, work that bypasses the wrapper can still panic a Mac. The replay
  says so, and the how-to says so first.
- A guarded launch can wait for a long time on a machine that stays at the warning level.
- `scope_limit_percent` (off by default) gives a guarded launch a hard limit on Linux. The
  kernel then ends processes of it.
- Memory of a tree is `RssAnon` on Linux (an upper bound), the physical footprint on macOS and
  the private working set on Windows.
- A child that leaves its session stays in its tree by parent links. One whose parent ended
  before the guard saw it cannot be attributed.
- A process whose parent this user may not see (`hidepid`) is left alone until every declared
  process is in the list and the system twice knew no such parent. While a declared workload is
  hidden too, all of them are left alone.
- A member of a declared scope can end, or be hidden, between the listing of the scope and the
  look at its start time. The process that the list of just before has under that PID counts as
  declared, with all below it. A later process with the same PID does not, also if it had the
  PID already when the start time was read. If it is a member itself, the next look finds it.
- macOS has no handle that stays with one process, so a tiny window remains between the check
  and the signal.
- Linux sets priorities by thread ID, and no handle keeps one from being given out again. So each
  thread is proven to be one of the process right before a change. After lowering it is looked
  up again, and what got the ID in between gets its priority back. Two things cannot be undone:
  a niceness, which an ordinary user cannot lower again, and a priority given back to a later
  process that was itself low and got the ID in the moment of the call.
- A Linux thread inherits its priority from the one that starts it, so a lowered one can start
  another while the process is restored. Its threads are listed again until none is found lowered.
  If that does not come about in 32 passes, the record stays and a problem is reported. Each is
  restored once, so that a priority it chooses after that stays.
- A thread or process that started after a Linux process was lowered gets what the main thread had:
  Linux does not tell which thread started it. If the main one was itself `SCHED_BATCH` or idle,
  all threads that were there are recorded, and a later one gets what the lowered ones had. So one
  that the main thread started, and was right to be `SCHED_BATCH`, becomes `SCHED_OTHER`. If a
  record does not tell which threads were there, it stays and a problem is reported.
- A thread that starts during the restoration can choose `SCHED_BATCH` itself. It keeps that if a
  whole list shows that all threads before it had been restored. Else it is taken for a lowered one
  only if it is idle too: the I/O class is restored last. If it is not, or if the I/O class tells
  nothing because it was idle before, the thread is left alone, the record stays and a problem is
  reported until the thread ends. A thread that chooses both, or only the idle class, in the moment
  between the restoration and that list is still restored, and so is a child process.
- A Linux thread that replaces the program takes the ID and the start time of the main one. If one
  that is still lowered does so during the restoration, it is noticed because the list of the old
  program's memory (`/proc/<pid>/maps`, kept open) becomes empty, and is restored. The old memory
  goes a moment after the ID has changed; the guard waits 50 ms for that. A main thread that was
  `SCHED_BATCH` before is restored before the first list, so that it is not idle any more and cannot
  be mixed up with a lowered one that takes over its ID. If that file cannot be
  read, a main thread that is found both idle and `SCHED_BATCH` again is restored again.
- One that replaced the program before the restoration is noticed by a number in the record: a hash
  of `/proc/<pid>/auxv`, whose random addresses differ each time a program starts. It is recorded
  only if the threads had different priorities, needs no open file, and also serves a later daemon
  or the watchdog. Linux does not tell which thread replaced the program. If all that it can have
  been had the same, it gets that back. Else that priority is left alone, the record stays and a
  problem is reported until the process ends or no thread of it is lowered any more. The same holds
  if the number is missing (the file cannot be read, or addresses are not random) and none of the
  other recorded threads is left, even if they only ended.
- The main thread of a Linux process can end before the others, and the process then looks like a
  zombie. It counts as alive while any thread of it lives. If that cannot be told, its record
  stays and a problem is reported.
- Not verified on real macOS or Windows hardware beyond CI.

## Follow-ups

Left out so that this change shares no file with the change that is open beside it:

- `ballast guard` as an alias in `cli.py`;
- an audit event `settings.guard`;
- hard limits and relief under host pressure for declared workloads in the engine;
- entries in `AGENTS.md`, `docs/REFERENCE.md` and `CHANGELOG.md`;
- MCP tools and a panel in the web GUI.
