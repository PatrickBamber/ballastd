---
name: ballastd
description: Coordinate memory-heavy local AI work through the ballastd daemon. Use before starting, switching or stopping a local model, speech service, render, fine-tune or benchmark that needs gigabytes of RAM or VRAM, when asked whether something fits in memory, or when leases or memory reservations must be renewed or released.
---

# Memory admission with ballastd

ballastd tracks the memory pools of one machine and decides what may run in
them. Ask it before you use gigabytes of memory, hold a lease or a reservation
while you use them, and release it afterwards.

## Pick the right tool

| Situation | Tools |
| --- | --- |
| "How much memory is free?" | `get_status` |
| Before starting parallel workers: how many more fit? | `get_headroom_recommendation` |
| Start a workload that has a ballastd profile | `plan_workload`, `acquire_lease`, `release_lease` |
| Run something ballastd does not launch (render, benchmark, training script) | `reserve_memory`, `renew_reservation`, `release_reservation` |
| See who holds memory outside workloads | `list_reservations` |
| Admission fails for no clear reason, or the host looks unhealthy | `doctor` |
| See when Auto Optimise acts | `get_auto_optimise_settings` |
| Change that | `set_auto_optimise_settings`, only when the user asks for it |
| See how an owner is found | `get_ownership_settings` |
| Change that | `set_ownership_settings`, only when the user asks for it |
| See the advanced settings (order of the queue, sweep interval, commit limit of Windows, benchmarks) | `get_advanced_settings` |
| Change that | `set_advanced_settings`, only when the user asks for it |
| Measure how fast ballastd is here | `run_benchmark`, only when the user asks for it |
| Propose settings from that | `plan_tuning`, then show the plan |
| Apply the plan | `apply_tuning`, only when the user agreed to it |
| Tear everything down | `drain`, only when the user asks for it |

Choose one `owner` per task, such as `claude-render-42`, and use it in every
call. It starts with a lowercase letter or digit, may contain `a-z 0-9 . _ : -`,
and is at most 63 characters long. Only the same owner can renew or release.

## Inspect headroom

Call `get_status` and read each entry of `pools`:

- `admissible_bytes` is the largest new charge that fits without evicting
  anything. A negative value means the pool is already below its safety floor.
- `headroom_bytes` is the same figure before the safety floor is subtracted.
- `reservation_debt_bytes` is memory held for reservations but not used yet.

Do not rely on the figures when `sweep_stale` is true or `last_sweep_error` is
set. Say so and run `doctor`. When `psi.thrashing` is true, do not start work.

## Ask before starting parallel workers

```json
{"tool": "get_headroom_recommendation", "arguments": {"per_worker_mib": 1024}}
```

On `scale_up`, start at most `recommended_additional_workers`, call `reserve_memory` for each (with its `pid` if
known), then ask again. On `hold`, start none. On `scale_down`, start none and end workers down to
`safe_total_concurrency`. The answer reserves nothing, and a worker counts in `active_workers` only while it has a
reservation. CPU load is not an input and VRAM is not counted.

## Run a configured workload

1. Plan. This changes nothing:

   ```json
   {"tool": "plan_workload", "arguments": {"workload": "coder-llm"}}
   ```

   If `feasible` is false, report `reasons` and stop. If `needs_eviction` is
   true, `victims` lists the workloads that would be stopped. Get the user's
   agreement first unless they already allowed it. Profile names come from the
   daemon's configuration; no MCP tool lists them, so ask if you do not know one.
2. Acquire. The call returns once the workload is ready, which can take minutes:

   ```json
   {"tool": "acquire_lease", "arguments": {"workload": "coder-llm", "owner": "claude-task-1", "ttl_s": 3600, "idle_ttl_s": "never"}}
   ```

   When the plan needs evictions the user agreed to, add its `victims` as
   `approved_victims`. If others would have to stop by then, the daemon refuses with
   `eviction_not_approved` and stops nothing: plan and ask again. An empty list allows
   no eviction. Without the field the daemon's policy decides what to stop:

   ```json
   {"tool": "acquire_lease", "arguments": {"workload": "coder-llm", "owner": "claude-task-1", "ttl_s": 3600, "idle_ttl_s": "never", "approved_victims": ["speech-0123abcd"]}}
   ```

   Keep `lease.lease_id`. `ttl_s` is a hard limit and `idle_ttl_s` a heartbeat
   timer. Omit them for the profile's defaults, or pass `"never"` for no timer.
   If you and the profile name neither, the daemon sets an `idle_ttl_s`: see the answer.
3. If the call times out, do not repeat it at once: the daemon finishes a launch
   it has begun, and a second call starts a second instance. Look for your
   `owner` in the `leases` and `workloads` of `get_status` first.
4. Renew. There is no MCP tool for this. When the lease has an idle timer, reset
   it from the shell before `idle_ttl_s` runs out, with the same owner:

   ```sh
   ballast lease renew LEASE_ID --owner claude-task-1
   ```

   Renewing never extends `ttl_s`, so choose a `ttl_s` that covers the work. The
   shell command finds a local daemon by itself. For another daemon, add
   `--url "$BALLASTD_URL"`.
5. Release, also after a failure. This stops the workload:

   ```json
   {"tool": "release_lease", "arguments": {"lease_id": "lease-0123abcd", "owner": "claude-task-1"}}
   ```
6. **After an eviction, wait.** If an answer breaks off, or a lease is gone with `lease_evicted`,
   the model was stopped to free memory for other work. Do not start it again at once, and do
   not stop the other one: tell the user which it was (`evicted_for`), and wait `retry_after_s` from `details`, or from the
   `endings` of `get_status`. Until then `acquire_lease` fails with `recently_evicted` unless the
   model fits without stopping anything. If it says `insufficient_memory` and names workloads of a
   higher priority, the wait does not help: tell the user.

## Reserve memory for an external job

For a command you run yourself, prefer the shell wrapper. It reserves, measures,
renews and releases on its own. Leave out `--no-evict` only if the user accepts
that other workloads may be stopped:

```sh
ballast reserve 12GiB --no-evict --label render -- ./render.sh
```

For a job that something else starts:

1. Reserve before the job allocates. Give exactly one of `size` and `bytes`, and
   `pool` if the host has more than one:

   ```json
   {"tool": "reserve_memory", "arguments": {"size": "12GiB", "owner": "claude-task-1", "label": "render", "ttl_s": 900, "evict": false, "wait_s": 30}}
   ```

   `wait_s` waits up to 60 s for room. Do not poll `get_status` for it: another caller can be faster.

   `evict` defaults to true, which may stop evictable workloads of priority 0
   or lower. Pass false unless the user accepts that. If the job already runs on
   the daemon's host, pass its `pid` or `cgroup`, so that memory it already uses
   is not held twice.
2. Renew before `ttl_s` runs out (300 seconds if omitted):

   ```json
   {"tool": "renew_reservation", "arguments": {"reservation_id": "rsv-0123abcd", "owner": "claude-task-1", "ttl_s": 900}}
   ```

3. Release as soon as the job ends, also after a failure. Over stdio the reservation also ends when this MCP server ends, whatever its `ttl_s`. For a job that
   outlives your session use `ballast reserve SIZE -- CMD` instead.

   ```json
   {"tool": "release_reservation", "arguments": {"reservation_id": "rsv-0123abcd", "owner": "claude-task-1"}}
   ```

**Say who it is for.** `owner` only decides who can renew and release. So that a person can see which agent
holds memory, ballastd also shows an identity: the thread, run or job. The `ballast` commands and this
server find the thread by themselves if the environment names it in `BALLAST_OWNER_THREAD`, or in a variable
of the settings, such as `T3CODE_THREAD_ID` of T3 Code. If `list_reservations` shows `identified: false` for
yours, pass it yourself: run `echo "${BALLAST_OWNER_THREAD:-$T3CODE_THREAD_ID}"` in the shell and add it as
`identity`. Never put a secret there.

```json
{"tool": "reserve_memory", "arguments": {"size": "12GiB", "owner": "claude-task-1", "ttl_s": 900, "evict": false, "identity": {"thread_id": "0123abcd-thread"}}}
```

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

`drain` releases every reservation and stops every leased workload of every
owner, not just yours. To clean up after yourself, release your own leases and
reservations instead.

1. Call `get_status` and show the user which leases, workloads and reservations
   would end.
2. Continue only after they confirm.
3. Call it. Add `"close": true` only if the daemon should refuse new work until
   it is restarted:

   ```json
   {"tool": "drain", "arguments": {}}
   ```

4. Check `ok` and report every entry of `errors`. That memory is still charged.

## When a call fails

- The daemon is unreachable: tell the user, and suggest `ballast service status`.
  Do not start the heavy job without admission.
- The scope is refused: the token is read-only. Planning and status still work.
- Memory is refused: report the reason. Never stop processes yourself to make room.
