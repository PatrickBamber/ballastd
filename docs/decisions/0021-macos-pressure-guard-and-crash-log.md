# 0021: macOS has a guard of its own, and a log that survives a crash

Status: accepted, December 2026.

## Context

A Mac with 16 GiB stopped with a kernel panic while ballastd ran. The panic report named the
memory compressor: 100% of its segments were in use, but only 15% of its limit of compressed
pages, with 12 swap files and little swap space. ballastd showed the pressure level of macOS and
decided nothing from it. No program on that Mac had asked ballastd for memory, and nothing on the
disk said what had happened.

Free pages do not show this state: the compressor makes pages free until it runs out of segments.

## Decision

**The guard looks at what ends a Mac.** `HostGuard` takes the place of the PSI guard on macOS and
is asked at the same points: before each admission and again before a start that waited. It reads
the pressure level of the kernel, the segments of the compressor, swap in use, swap files, the
rate of writing to swap, and the free space of the volume that holds the swap files.

- It refuses new work only. Releases, stops and status are never gated, as they relieve pressure.
- A figure that a check needs and cannot read refuses the admission. A key that this version of
  macOS does not have is `unsupported` and refuses nothing, else one renamed key would stop all work.
- An error of a swap reading refuses in the guard and does not fail the sweep, because releases
  are verified by sweeps.
- The share of compressed pages is not used. In the panic it was at 15%.
- Every limit is a setting of `[advanced]`, on the book of [0016](0016-tunable-settings-books.md).

**The available memory is the lowest of three estimates.** Inactive pages can be anonymous and then
have to be compressed first. File-backed pages can be in use. The percentage of the kernel counts
memory that programs hold. None is right alone, and too low is the safe side.

**Programs that ballastd did not start count only if the user asks for it.** `heavy_watch` shows
them, `heavy_enforce` refuses new work above a cap. Both are off by default, so an update changes
nothing here. There is no list of names: processes are added up by program name, which finds a
model server, a virtual machine and forty workers of a test runner alike. Nothing is signalled.

**The crash log is on by default.** It is written and synced every 10 seconds, every 2 seconds under
pressure, and right after a decision, into 4 files of at most 4 MiB. The figures are on the disk before `ps` runs, which can take long
on a host that is short of memory. Entries are made from a fixed list of fields: no owner, label, id,
argument, path or address gets in.

## Why these defaults

- Segments 60%: a Mac in normal use was at 12%, the panic at 100%.
- Swap files 8: the panic had 12, a calm Mac 0. On a Mac with much memory that swaps on purpose,
  raise this one and the swap share.
- Swap 50% of the memory, 100 MiB/s, 8 GiB of free disk: estimates, not measured limits.

## Consequences

- **A start that was admitted before can now be refused** on a Mac under pressure (`memory_thrashing`).
  `ballast status` names the reason and the limit, `ballast advanced set macos_guard=off` turns it off.
- macOS removes swap files late, so after heavy swapping the guard can refuse for a while longer.
- The guard cannot stop a program that never asks ballastd for memory. A panic from such work alone
  is still possible; the log then shows it.
