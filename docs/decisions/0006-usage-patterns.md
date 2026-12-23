# 0006: Learning when workloads are used

Status: proposal for 0.5, December 2026. Nothing of this is in 0.4.0.

## Question

Optimising means using what is needed and keeping it lean: not filling the memory, and not evicting
at every pause either. Whether a workload is idle depends on how it is used over time. A model that a
job needs at nine every morning should not be loaded all night, and should be there at nine. How does
ballastd recognise that, and what may it do about it?

0.4.0 looks one hour back ([0004](0004-optimise.md)): what was used several times lately is not offered. It
forgets when the daemon restarts, and knows nothing of yesterday.

## Proposed

**Keep a history of use.** One row per use in the store: the workload's name, when it began and when
it ended. No requests, no contents, no holder. 90 days at most, and a setting turns it off.

**Look for simple patterns that can be explained.** For each workload count on how many of the last
four weeks it was used in each hour of the week. It is recurring if it was used in the same hour on at
least three of the last four such days, or on most working days. No model is trained: whoever reads a
suggestion can check it against the dates in it.

**Suggest, never act.** A suggestion is a sentence with its evidence and a button:

| Suggestion | When | On confirmation |
| --- | --- | --- |
| Pin | Used in most hours of most days | Shows the line for the configuration, `reclaim_idle = false` |
| Load before it is needed | Recurs at a time, and is not loaded then | Loads it some minutes before, every time, until it is turned off |
| Offer earlier | Used once, and not at this time of day before | Optimise offers it without waiting for the hour to pass |
| Set | Several are used at the same times | Names them as one set, to load or free together |

**Switch in quickly.** A recurring workload that is not loaded gets a "Load again" button on the dashboard and in
the tray. It is the ordinary start, with the plan and the workloads it would evict shown first. What loading
took the last times is shown next to it.

## Rules it has to keep

- Loading in advance never evicts what is in use, pinned or recently active. Without room it does
  nothing and says so.
- Every load in advance was confirmed once by a control token, is a line in the audit log, and has
  a lease that ends if nobody comes.
- A pattern never makes a workload idle. It is another `OptimisePolicy`
  (`src/ballastd/idlepolicy.py`), which can only hold back what is proven idle, so that it can be
  turned off or replaced like the present one.

## Open questions

- **How long does loading take?** The time from start to ready is known for each start. Proposed: use the
  slowest of the last five as the head start.
- **Clock changes and holidays.** Proposed: local time of the host, and a load that nobody used three times in a
  row turns itself off.
- **Without figures from the server** (Ollama, speech) there is no history of use. Proposed: use the starts
  and ends of leases for those, and say so.
