# M1 charge ledger

Two clients each issue one request. TLC explores all four assignments to RAM
and GPU, including both clients sharing one pool (the UMA contention case).
Each pool has five units and a floor of one. Each workload costs two units.
A pre-existing unleased resident occupies two RAM units. External RAM pressure
can rise or fall by two units between any two actions.

Admission atomically checks the floor and records a reservation. An admitted
request has no process: its usage is zero and it holds its full charge. A
STARTING or running request uses between nothing and its charge of two units,
and a sweep may move that by one step at any time the daemon is up (`LoadUse`,
which no fairness forces). It owes only the rest, so the memory of a loading
model is not counted twice, and what was not measured stays owed. Thus the sum
of positive charge deficits is twice the active count minus observed client
usage. The resident is fully observed. Startup checks current headroom again
without subtracting the reservation twice. Different domains can start together.

A blocked RAM request can lock out competing RAM admissions, request a stop
and then verify release. The stop list names the same resident twice. Only
verification credits the distinct target. Admission after verification starts
the timer. Close abstracts rejection, cancellation, failure or owner release.
A failed stop retains the resident. After verified removal, rollback cancels
the request and removes any new reservation, lease and timer. Relaunching the
old workload would require a fresh admission and is outside this model.

Either client may be *cooling* from the start: its profile was evicted a moment ago. It is then
admitted like any other if it fits, but stops nobody (`CoolDown` ends that at any time while the
daemon is up). The evicted instance may still be stopping (`ending`): the cooldown cannot end before
that instance is verified gone (`Ended`). Both are kept in memory only, so a crash forgets them. The
model omits the length of the cooldown, that it doubles, and the memory of the evicted instance.

One memory reservation of two units may be held in either pool for a job the
daemon does not launch. It starts *flat* (unattributed: owed in full, whatever
the job does) and may be attributed once, after which it is *scoped* and owes
only `max(0, 2 - usage)`. The job allocates and frees between zero and three
units whenever it likes, also before attribution, beyond its reservation and
while the daemon is down. Reservation, target and usage survive a crash (the
target is durable, the usage is physical). The model admits a reservation only
when it fits: evicting for one uses the same switch, stop and verification steps
as an evicting workload and is not modelled a second time.

## Checks

- **ExactLedger** compares signed headroom against an independent count of
  distinct active requests, physical resident occupancy and, for a scoped
  reservation, the larger of its size and its job's usage. It covers every pool
  without a flat reservation: attributed memory is counted exactly once, also
  while a request is STARTING.
- **FlatHold** states the price of an unattributed reservation: headroom is too
  low by exactly the part of the reservation its job already uses, never too high.
- **SafeDecision** records a violation at admission or startup if the resulting
  physical budget falls below the floor. Later pressure can cause negative debt.
- **OneStartup** permits at most one STARTING request per pool.
- **VerifiedCredit** and **UniqueCredit** forbid early and duplicate credit.
- **VerifiedTimers** requires timer membership to match committed active leases
  and excludes every uncommitted switch.
- **LeaseRecovery** checks the live index against durable active rows whenever
  online. A crash clears the index and recovery rebuilds it before serving.
- **CoolEvictsNobody**: a cooling request, and one whose evicted instance is still stopping,
  never holds an eviction switch.
- **CanAdvance** checks each unfinished online request has an enabled action,
  even if pressure changes could mask a deadlock. TLC deadlock checking is on.
- **Progress** requires every unfinished request eventually to run or close.
  **Recovery** requires eventual restart. Weak fairness schedules recovery and
  each continuously enabled client step. There is at most one crash, phases
  advance monotonically and cancellation is always possible. This assumes a
  decision eventually arrives, with no guarantee of successful admission.

The WAL abstraction assumes readable atomic commits, durable switch and timer
metadata, and stable process observations during downtime. The model omits
SQLite internals, corrupt state, timer durations, driver behavior, simultaneous
multi-pool charges and authentication. Client identity doubles as owner.
These checks cover the bounded M1 specification, not the daemon implementation.

M2 mechanisms outside this model — verified instead by unit, property and E2E
tests — include two-phase launch binding and `ScopeOwner`/`launch-context`
reclaim for unbound `STARTING` rows, the exclusive `state_dir` lock, full crash
reconciliation (cancelling `RESERVED`/`EVICTING` rows, reaping previous-boot
entries, draining dead/stopping scopes), TTL/idle/orphan reaping with PID-reuse
and cgroup checks, the PSI/refault thrash guard, policy-driven multi-victim
eviction, and 3-way driver/cgroup/fresh-sweep release verification.

Readiness probes (`[workloads.readiness]`) refine **FinishStart**, they do not
change the model: a STARTING request may already stay STARTING arbitrarily long
(holding its charge and its pool's startup slot) or Close. Recovery keeping a
surviving STARTING row STARTING and resuming its probe is the model's Recover,
which preserves `wal` phases. No TLA+ or schema change was needed.

Workload priority is not modelled either: the model has one resident and no
priorities. Which running workloads a request may evict is decided in the pure
planner, before **BeginSwitch**, and is covered by unit and property tests: never
a pinned one, nor one with a strictly higher priority than the incoming work.
This only removes **BeginSwitch** steps. A request that may evict nobody behaves
like a cooling request whose cooldown never ends, which TLC already explores.
The model does not show that the daemon refuses such a request at once instead
of letting it wait: **Close** is always enabled here.

The times of successful starts, kept for people (`typical_start_s`), are never
part of a decision and are not modelled.

## Reproduce

From the repository root with Java 8 or later on PATH, run in Bash. It uses the stable
[v1.7.4 release](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4), as the file of v1.8.0 is
replaced with every change of TLA+.

```bash
cd formal
scratch=$(mktemp -d)
jar="$scratch/tla2tools.jar"
curl -fLsS https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar -o "$jar"
echo "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88  $jar" | sha256sum -c - || exit 1
check_ledger() {
  java -Xmx1g -XX:+UseParallelGC -cp "$jar" tlc2.TLC -workers 1 \
    -metadir "$scratch/states" -config "$1" BallastdLedger
}
check_ledger BallastdLedger.cfg
for cfg in broken/*.cfg; do
  echo "$cfg"
  if check_ledger "$cfg"; then exit 1; else test "$?" -eq 12 || exit 1; fi
done
```

TLC2 2.19 (5a47802), OpenJDK 8, one worker, breadth-first
search. The reference run passed all invariants and temporal checks with
1,290,568 states generated, 137,976 distinct, zero queued and depth 20.

## Failure demonstrations

Each configuration selects one faulty transition or calculation in the same
module and retains all checks. All eighteen produced invariant violations
(exit 12). Trace lengths include the initial state. Check the invariant name
as well as the exit code.

| Configuration | First violation | States | Witness |
|---|---|---:|---|
| clamp | FlatHold | 3 | Reserve in RAM, raise pressure, report zero instead of a negative headroom |
| double | ExactLedger | 4 | Reach running and subtract visible usage twice |
| forget | ExactLedger | 3 | Enter STARTING and omit its reservation |
| overbook | SafeDecision | 3 | Raise pressure and admit against only one free unit |
| skipCheck | SafeDecision | 4 | Admit, raise pressure, start in debt |
| noGate | OneStartup | 5 | Admit and start both clients in the GPU pool together |
| earlyCredit | VerifiedCredit | 3 | Raise pressure and credit the stop request immediately |
| earlyTimer | VerifiedTimers | 3 | Raise pressure and start a timer while stopping |
| duplicate | UniqueCredit | 4 | Verify one stop and credit four units |
| lose | LeaseRecovery | 4 | Admit, crash, recover an empty index |
| leak | LeaseRecovery | 4 | Admit, start, fail and retain the live lease |
| doubleHold | ExactLedger | 4 | Reserve, attribute, allocate and still owe the full reservation |
| forgetHold | FlatHold | 2 | Reserve and leave the reservation out of the headroom |
| overHold | ExactLedger | 4 | Use more than an attributed reservation and credit the excess |
| doubleStart | ExactLedger | 4 | Measure a STARTING request and still owe its full charge |
| ignoreCool | CoolEvictsNobody | 3 | Raise pressure and stop the resident for a cooling request |
| earlyCool | CoolEvictsNobody | 4 | Raise pressure, end a cooldown while the evicted instance still stops, stop the resident |
| assumeStart | ExactLedger | 3 | Enter STARTING and take its unmeasured charge as used |
