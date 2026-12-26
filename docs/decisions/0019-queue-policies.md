# 0019: Who goes first when several wait

Status: accepted, December 2026.

## The question

A request with `wait_s` waited beside others, not behind them. Whoever noticed the free memory first got it. With several
agents on one computer that is a lottery, and a large job can lose it every time. Different people want different orders, so
one built-in order would be wrong for most.

## Decision

**A policy is a pure function and one row of a table** (`queuepolicy.POLICIES`). It gives each waiting item a sort key. The
settings, the command line and the MCP schema take their choices from the table, and a test compares all surfaces.

**The default is no order.** `fifo` looks like the natural default, but it would hold back small work that passes a large job
today. So `first_fit` stays, and whoever wants an order chooses one.

**The order asks, the ledger decides.** The engine checks whose turn it is in the same synchronous step that checks the gate or
begins an eviction. A policy cannot make anything fit, and it cannot choose a victim. A reservation can have a `queue_priority`,
but for an eviction it stays priority 0: otherwise any caller could stop other work by naming a number.

**Whoever begins to evict has left the queue.** Otherwise a better request that arrives meanwhile would take the turn, and something
would have been stopped for nothing.

**What cannot fit waits behind all others.** A request above the commit limit of Windows may wait for a larger page file, but it
never holds others up. bcoord does the same with its own jobs, also for one that is larger than the pool.

**Ageing is a threshold, for every policy.** After `queue_ageing_s` an item goes first. That is easier to explain and to test than a
priority that grows, and it works with policies that have no priority.

**A fair share is counted by the agent thread** if the request names one, else by `owner`, which is often just one process.
[0013](0013-owner-identity.md) says that nothing about memory is decided from `identity`. That still holds for what fits, for evictions and
for access. The order of the queue is the one exception. A caller can lie about its thread and so move forward,
but whoever may reserve memory can take it anyway.

**Each machine orders its own queue.** A queue for all machines would need one that is in charge, and an answer for when it is
off. Requests over a link stand in the queue of the machine they ask, placement counts who is ahead there, and one view
merges all queues with the same function. Ages are exchanged, never times, as the clocks differ.

**bcoord has a copy of the file.** Neither package may import the other. A test fails if the copies differ. With `queue.policy = "auto"`
bcoord asks ballastd for the name of the policy, so one change counts for both.
All its jobs share the last answer (for 10 minutes, `policy.json`): two jobs that remember different policies would wait for each other.

## What it cannot do

- Keep a place between two requests. One request waits 60 seconds at most, and the next one starts at the end.
- Order jobs of bcoord among those that wait in ballastd. bcoord asks ballastd only when it is the turn of a job, and asks again if
  others are ahead there.
- Check an estimate or a priority. Both are what the caller says.
