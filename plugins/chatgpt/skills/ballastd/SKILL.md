---
name: ballastd
description: Coordinate memory-heavy local AI work through the ballastd daemon. Use before starting or stopping a local model, render, fine-tune or benchmark that needs gigabytes of RAM or VRAM, when asked whether something fits in memory, or to renew or release leases and memory reservations.
---

# Memory admission with ballastd

Ask ballastd before using gigabytes of memory on its machine, hold a lease or a
reservation meanwhile, and release it afterwards. Use one `owner` per task (for
example `codex-task-1`: lowercase letters, digits and `. _ : -`) in every call.

## Check headroom

Call `get_status`. For each pool, `admissible_bytes` is the largest new charge
that fits without eviction. If `sweep_stale` is true or `last_sweep_error` is
set, the figures are old: say so and call `doctor`. If `psi.thrashing` is true,
do not start work.

## Ask before starting parallel workers

Call `get_headroom_recommendation`. It reserves nothing.

```json
{"tool": "get_headroom_recommendation", "arguments": {"per_worker_mib": 1024}}
```

On `scale_up`, start at most `recommended_additional_workers`, call `reserve_memory` for each (with its `pid` if
known), then ask again. On `hold`, start none. On `scale_down`, start none and end workers down to
`safe_total_concurrency`. A worker counts in `active_workers` only while it has a reservation. CPU load is not an
input and VRAM is not counted.

## Run a configured workload

1. `plan_workload` changes nothing. Stop if `feasible` is false. If `victims` is
   not empty, get the user's agreement before stopping those workloads.

   ```json
   {"tool": "plan_workload", "arguments": {"workload": "coder-llm"}}
   ```

2. `acquire_lease` starts it and waits until it is ready. Set a `ttl_s` that
   covers the work, and keep `lease.lease_id`. If you and the profile name no
   timer, the daemon sets an `idle_ttl_s`: see the answer.

   ```json
   {"tool": "acquire_lease", "arguments": {"workload": "coder-llm", "owner": "codex-task-1", "ttl_s": 3600, "idle_ttl_s": "never"}}
   ```

   If the user agreed to stop the plan's `victims`, pass exactly those as
   `approved_victims`. If others are needed by then, the call fails with
   `eviction_not_approved` and nothing is stopped: plan and ask again. An empty list
   allows no eviction. Without the field the daemon's policy decides.

   ```json
   {"tool": "acquire_lease", "arguments": {"workload": "coder-llm", "owner": "codex-task-1", "ttl_s": 3600, "idle_ttl_s": "never", "approved_victims": ["speech-0123abcd"]}}
   ```

   After a timeout, look for your `owner` in `get_status` before you try again.
   The daemon finishes a launch it has begun, and a second call starts a second
   instance.
3. Leases have no MCP renew tool. With shell access, reset an idle timer with
   `ballast lease renew LEASE_ID --owner codex-task-1`. Without a shell, use
   `"idle_ttl_s": "never"` as above. Nothing extends `ttl_s`.
4. `release_lease` stops the workload. Call it when done, also after a failure.

   ```json
   {"tool": "release_lease", "arguments": {"lease_id": "lease-0123abcd", "owner": "codex-task-1"}}
   ```
5. **After an eviction, wait.** If an answer breaks off, or a lease is gone with `lease_evicted`,
   the model was stopped to free memory for other work. Do not start it again at once, and do
   not stop the other one: tell the user which it was (`evicted_for`), and wait `retry_after_s` from `details`, or from the
   `endings` of `get_status`. Until then `acquire_lease` fails with `recently_evicted` unless the
   model fits without stopping anything. If it says `insufficient_memory` and names workloads of a
   higher priority, the wait does not help: tell the user.

## Reserve memory for an external job

1. Call `reserve_memory` before the job allocates. `evict` defaults to true, which may stop
   other workloads, so pass false unless the user accepts that. If the job
   already runs on the daemon's host, add its `pid` or `cgroup`.

   ```json
   {"tool": "reserve_memory", "arguments": {"size": "12GiB", "owner": "codex-task-1", "ttl_s": 900, "evict": false, "wait_s": 30}}
   ```

   `wait_s` waits up to 60 s for room. Do not poll `get_status` for it: another caller can be faster.

2. Call `renew_reservation` before `ttl_s` runs out. `list_reservations` shows the time left.

   ```json
   {"tool": "renew_reservation", "arguments": {"reservation_id": "rsv-0123abcd", "owner": "codex-task-1"}}
   ```

3. Call `release_reservation` as soon as the job ends. Over stdio the reservation also ends when this MCP server ends, whatever its `ttl_s`. For a job that
   outlives your session use `ballast reserve SIZE -- CMD` instead.

   ```json
   {"tool": "release_reservation", "arguments": {"reservation_id": "rsv-0123abcd", "owner": "codex-task-1"}}
   ```

**Say who it is for.** `owner` only decides who can renew and release. So that a person can see which agent
holds memory, ballastd also shows an identity: the thread, run or job. The `ballast` commands and this
server find the thread by themselves if the environment names it in `BALLAST_OWNER_THREAD`, or in a variable
of the settings, such as `T3CODE_THREAD_ID` of T3 Code. If `list_reservations` shows `identified: false` for
yours, pass it yourself: run `echo "${BALLAST_OWNER_THREAD:-$T3CODE_THREAD_ID}"` in the shell and add it as
`identity`. Never put a secret there.

```json
{"tool": "reserve_memory", "arguments": {"size": "12GiB", "owner": "codex-task-1", "ttl_s": 900, "evict": false, "identity": {"thread_id": "0123abcd-thread"}}}
```

`get_ownership_settings` shows which variables name the owner. Call `set_ownership_settings` only when
the user asks for a change.

## Auto Optimise

`get_auto_optimise_settings` shows when ballastd stops idle workloads by itself, with the
allowed range of each value. Call `set_auto_optimise_settings` only when the user asks for a
change: it applies to everybody on that machine and stays after a restart. `null` takes a change
back. Neither tool turns Auto Optimise on or off.

## Advanced settings

`get_advanced_settings` shows whether admissions respect the commit limit of Windows (RAM plus
page files), how much of it they leave free, who goes first when several requests wait
(`queue_policy`), how often the daemon looks at the memory, and how benchmarks and tuning work. Call `set_advanced_settings` only when the user
asks for a change: it applies to everybody on that machine and stays after a restart.

## Benchmark and tuning

Only when the user asks. `run_benchmark` measures ballastd on its machine, not models: it touches no workload, takes up to
`bench_time_limit_s` and keeps the result there. `plan_tuning` changes nothing; leave out `run_id` for the newest result. Show
the plan to the user, and call `apply_tuning` with its `run_id` and `plan_id` only when they agree. It applies to everybody on
that machine and stays after a restart; `advice` is for a person, in `ballastd.toml`.

```json
{"tool": "run_benchmark", "arguments": {}}
```

```json
{"tool": "plan_tuning", "arguments": {"run_id": "bench-20261226T120000Z-0123abcd"}}
```

```json
{"tool": "apply_tuning", "arguments": {"run_id": "bench-20261226T120000Z-0123abcd", "plan_id": "tune-0123456789abcdef"}}
```

## Drain safely

`drain` ends the leases and reservations of every owner. Call it only when the
user asks for a full teardown, after showing them what `get_status` lists and
getting confirmation. Report every entry of `errors`: that memory is still
charged. To clean up after yourself, release your own lease or reservation.

If the daemon is unreachable or refuses, tell the user. Do not start the job
anyway, and do not stop processes yourself to make room.
