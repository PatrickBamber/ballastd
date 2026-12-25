# 0004: Stopping idle workloads

Status: accepted for 0.4.0, December 2026. The last two sections are proposals for 0.5.

## Question

A model that nobody uses still holds its memory. How does ballastd find out that nobody uses
it, and what may it do about that?

## Decision

**Use is one of three states**, not a flag: in use, idle since a time, or not known. Only proof
makes a workload idle:

- Its server reports requests (running and waiting) and tokens, there are none, and the token
  counters have not moved for `idle_after_s` (900 seconds by default). Today that is vLLM, through
  `[workloads.metrics]`.
- Its lease was not renewed in that time either.
- The figures are recent and without a gap. The time counts up to the last answer, not up to now,
  and starts again after an answer that was missing or could not be read in full.

Everything else is not known, and stays. Ollama reports loaded models but no requests, so its
workloads are never idle. So are those without `[workloads.metrics]`.

**An idle workload is offered by default**, although somebody holds its lease. Every running
workload has exactly one lease, so "idle and without a lease" would never be true, and memory that
nothing uses helps nobody. What keeps this safe is not a setting: use has to be disproved, a person
confirms the plan, and each server is asked again before the stop. An earlier draft asked for
`reclaim_idle = true` for each workload; then the usual answer would have been an empty plan.

**But not what is recently active.** Optimising is keeping the memory lean, not evicting at every
pause: a model used every twenty minutes would be loaded again and again. So a workload used at least
3 times within the last hour stays, and the plan says "recently active: used 3 times in the last 60
min". Requests less than a minute apart are one use, and so is a long request. `recent_uses` and `recent_within_s` change it for each workload, and
`recent_uses = 0` turns it off. The uses are kept in memory, so after a restart of the daemon it starts to count again.

**The policy can be replaced.** `OptimisePolicy` in `idlepolicy.py` has one method, `keep`: why
an idle workload is not offered, or nothing. It is asked only about workloads that are proven idle and not
pinned. So a new policy can hold back more or less, but none can stop what is in use, not known or
pinned. `[daemon] optimise_policy` chooses it: `"recent-use"` (the default) or `"off"`. Learned patterns
of use are the next candidate ([0006](0006-usage-patterns.md), proposed for 0.5).

`reclaim_idle = false` in `[policies.<workload>]` **pins** a workload against Optimise, for
example because loading it takes long. The plan says so and leaves it out, and the drawer shows
"Pinned". It can still be evicted to make room for another workload. `evictable = false` prevents that too:
then only a person can stop it.

**Plan, then apply.** `POST /optimise/plan` names what would stop, what that frees and why
the rest stays; it stops nothing, so a read token is enough. `POST /optimise/apply` takes the id of
that plan, once, within 5 minutes; asking again prolongs nothing. It asks each server again, and reads the answer and begins the
stop in one step that nothing can interrupt. What was used in between, or can't be proven idle
any more, is skipped, also if it has been used and is idle again. The stop is the ordinary one, with verified release.

`tests/test_usage.py` checks "what was used lately is never idle" with random histories. The TLA+ model
was not extended: it has no notion of requests, and for the ledger this stop is an ordinary one.

## Limits

- ballastd is not in the path of requests. One that arrives after the server's answer and
  before the stop signal is cut off, as with any stop. This is milliseconds, not minutes.
- A wrong `url` in `[workloads.metrics]` that points to another vLLM server gives that one's figures.
- After a restart of the daemon a workload counts as used at the moment of the first reading.
- No MCP tool stops idle workloads or turns the automatic mode on: an agent should release its own lease, not stop the work of others.

## Not the same as `idle_ttl_s`

`idle_ttl_s` ends a lease whose holder no longer renews it, automatically, whatever the server
does. Optimise looks at the server and stops nothing without a confirmation.

## Automatic mode

Built in 0.5.3 for the whole daemon, as a choice in the dashboard: Off, Balanced or Aggressive. It acts only when room for new
work stays low, as proposed below, and is off after each restart of the daemon. The rehearsal and the setting per workload were
not built. What follows is the first proposal.

## Settings of the automatic mode

Decided in December 2026: nothing about when it acts is fixed. The figures that were constants are now settings with the same
defaults, in the dashboard under Advanced, `ballast auto`, `[auto_optimise]` and MCP. All of them read one table of names, ranges and
texts, so they cannot differ.

- **A change made while the daemon runs is kept** in the state directory and counts more than the file. The file belongs to the
  user, with their comments, so ballastd does not write to it. Every surface says where a value comes from, and can take it back.
- **The mode itself is not kept.** That it is off after a restart is a safety rule, not a figure.
- **Ranges are wide, but end where the setting would lose its meaning:** a share above 50% would call half-empty memory full, and a pause below
  10 seconds would stop the next workload before the memory of the last one shows in the measurements.
- **Several stops in a row** are possible, one after the other, each with a verified release and a new measurement in between.

## First proposal of an automatic mode

Off by default, per workload:

```toml
[policies.chat]
reclaim_idle = "auto"
idle_after_s = 1800
```

- It begins as a rehearsal: for some days the audit log only says what would have been stopped. A
  second setting turns it on.
- It uses the same plan and the same check, and at most one workload at a time.
- Open: does it act on time alone, or only when a pool is low? Proposed: only when low, as loading
  a model again costs minutes and free memory by itself earns nothing.

## Proposed for 0.5: does the declared memory fit?

Compare `charges` with what was measured, for each workload:

| Shown | When |
| --- | --- |
| Fits | The highest measured use is 80 to 100% of the declared memory |
| Too large | It stayed below 80% through enough hours of real use |
| Too small | It was above the declared memory |
| Not known | Too little history, or not measured |

It needs a history of peaks in the store, which 0.4.0 does not have. For vLLM the KV cache matters
too: it allocates its cache at the start, so the memory looks fully used while `kv_cache_percent`
shows that a smaller one would do. The advice is a sentence, never a change of the configuration.
