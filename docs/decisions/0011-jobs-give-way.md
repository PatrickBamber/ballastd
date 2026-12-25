# 0011: Jobs give way to other work

Status: accepted, December 2026.

## Question

ballastd decides about memory. A test suite, a build or a render on the same computer also uses the processor, and slows down the
models and everything else that has to answer quickly. How little of a remedy is enough?

## What a trial showed

Eight processors, twelve batch jobs next to one task that has to answer quickly, medians of five repeats:

| Control | Batch jobs per minute | Slowest 5% of answers begin at |
| --- | --- | --- |
| None | 106.6 | 134.4 ms |
| **Soft priority** (weights and `nice`) | 109.8 | 68.9 ms |
| Admission by memory | 106.2 | 117.3 ms |
| Hard processor limits | 85.3 | 65.7 ms |
| Queues | 18.4 to 48.3 | 48 to 50 ms |

Priority costs nothing and helps most. Limits and queues cost much of the throughput. The trial could not create a shortage of memory, ran
on one computer, and not next to real models.

## Decision

Two rules for a command under `ballast reserve SIZE -- COMMAND`, on by default, as [settings](../REFERENCE.md#jobs-give-way):

1. **A low priority.** On Linux a weight of 35 (others have 100) for the scope that the command gets anyway, and `nice 19`. On macOS
   the background state of `taskpolicy`, and `nice 19`. No root, no limit.
2. **Only memory decides when it starts.** It waits until its memory is free. No workload is stopped for it unless the user says so.

There is no second list of jobs, no queue and no package of its own: the reservation is the record that exists already. An add-on
that did more was written and not kept, as the trial gave no reason for it.

Only the job steps back. Models keep the normal priority, which already puts them before a job, so their containers and
units stay as they are.

## Consequences

- A command that relied on stopping idle workloads now waits. `--evict` or `may_stop_workloads` brings that back.
- Weights count only among the programs of the same user, not against system services or containers.
- Windows has no priority for jobs yet. It was not measured.
