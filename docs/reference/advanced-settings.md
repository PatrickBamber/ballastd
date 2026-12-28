# Reference: Advanced settings

`ballastd` keeps sensible defaults up front and exposes enthusiast and operator tuning
through three settings books backed by `Book` (`src/ballastd/autosettings.py`,
`src/ballastd/ownership.py`, `src/ballastd/advancedsettings.py`).

For step-by-step usage examples, see
[How to tune Advanced settings](../how-to/tune-advanced-settings.md). For the architectural
rationale, see [ADR 0016](../decisions/0016-tunable-settings-books.md).

## Precedence and persistence

Every setting resolves in strict order:

1. **`saved`**: runtime override in `<state_dir>/<file>` (written atomically via `mkstemp` +
   `fsync` + `replace` before taking effect; never modifies `ballastd.toml`).
2. **`config`**: value set under its TOML table in `ballastd.toml`.
3. **`default`**: built-in default in code.

Sending `null` in an HTTP/MCP update (or running `ballast <group> reset`) clears the runtime
override so the setting falls back to `config` or `default`. When all overrides in a book
are cleared, its JSON file in `<state_dir>` is removed. If a saved JSON file is unreadable
or invalid at startup, the daemon starts with `config`/`default` values and reports a
`problem` string across all surfaces until the next valid save replaces it.

## Surface matrix

| Book | `ballastd.toml` | State file | CLI | HTTP API | MCP tools | Web UI |
| --- | --- | --- | --- | --- | --- | --- |
| Auto Optimise | `[auto_optimise]` | `auto-optimise.json` | `ballast auto show\|set\|reset` | `GET`/`POST /optimise/settings` | `get_auto_optimise_settings`, `set_auto_optimise_settings` | **Workloads > Advanced** |
| Ownership | `[ownership]` | `ownership.json` | `ballast ownership show\|set\|reset` | `GET`/`POST /ownership` | `get_ownership_settings`, `set_ownership_settings` | **Detailed tables > Reservations > Advanced: who a reservation is for** |
| Advanced (Windows commit guard, queue, macOS guard, crash log, sweep interval, `ballast headroom`, `ballast bench` and `tune`) | `[advanced]` | `advanced.json` | `ballast advanced show\|set\|reset` | `GET`/`POST /settings/advanced` | `get_advanced_settings`, `set_advanced_settings` | **Settings > Advanced** |

Auth scopes across HTTP API and MCP:

- Reading (`GET`, `get_*`, `show`) requires the `read` scope.
- Modifying (`POST`, `set_*`, `set`, `reset`) requires the `mutate` scope.
- Unknown fields are rejected (HTTP 422 / MCP `isError` / CLI exit 2).

---

## 1. `[auto_optimise]` (`src/ballastd/autosettings.py`)

Controls Auto Optimise thresholds, pacing, manual Optimise plan validity, and metrics probe
timeout. Changing any setting clears the current pressure streak and ends any pass in
progress.

| Name | Type (unit) | Default | Range | Description |
| --- | --- | --- | --- | --- |
| `balanced_room_percent` | `float` (percent) | `10.0` | `1.0` to `50.0` | Pool headroom share below which `balanced` mode may stop idle work. |
| `balanced_pressure_s` | `float` (seconds) | `45.0` | `5.0` to `3600.0` | Unbroken duration room must stay below `balanced_room_percent`. |
| `aggressive_room_percent` | `float` (percent) | `20.0` | `1.0` to `50.0` | Pool headroom share below which `aggressive` mode may stop idle work. |
| `aggressive_pressure_s` | `float` (seconds) | `15.0` | `5.0` to `3600.0` | Unbroken duration room must stay below `aggressive_room_percent`. |
| `cooldown_s` | `float` (seconds) | `120.0` | `10.0` to `86400.0` | Pause after stopping a workload (or completing a pass) before stopping another. |
| `stops_per_pass` | `int` (count) | `1` | `1` to `10` | Maximum idle workloads stopped before `cooldown_s`; each subsequent stop requires verified release and a fresh sweep still showing pressure. |
| `plan_lifetime_s` | `float` (seconds) | `300.0` | `30.0` to `3600.0` | How long a manual Optimise plan (`POST /optimise/plan`) remains confirmable. |
| `answer_timeout_s` | `float` (seconds) | `1.5` | `0.2` to `10.0` | Timeout waiting for a model server to report activity; timeouts yield `Unknown` (never `Idle`). |

> **Not a setting:** The active Auto Optimise mode (`off`, `balanced`, `aggressive`) is
> controlled via `ballast auto mode`, `POST /optimise/auto`, or the dashboard bar. It is
> never saved to disk, resets to `off` on every daemon start, and has no MCP mutation tool.

---

## 2. `[ownership]` (`src/ballastd/ownership.py`)

Controls how `ballast` clients detect unverified caller identity claims (`OwnerIdentity`)
for memory reservations. Clients query `GET /ownership` before sending `identity` and never
send `identity` to older daemons that lack the route.

| Name | Type | Default | Constraints | Description |
| --- | --- | --- | --- | --- |
| `detect` | `bool` | `true` | `true` or `false` | Whether clients inspect environment variables for `thread_id`, `run_id`, and `job_id`. |
| `thread_env` | `list[str]` | `["T3CODE_THREAD_ID"]` | Up to 16 valid non-secret env var names | Ordered fallback variables for `thread_id` (checked after `BALLAST_OWNER_THREAD`). |
| `run_env` | `list[str]` | `[]` | Up to 16 valid non-secret env var names | Ordered fallback variables for `run_id` (checked after `BALLAST_OWNER_RUN`). |
| `job_env` | `list[str]` | `["BCOORD_ASYNC_JOB", "BCOORD_JOB"]` | Up to 16 valid non-secret env var names | Ordered fallback variables for `job_id` (checked after `BALLAST_OWNER_JOB`). |
| `record_command` | `bool` | `true` | `true` or `false` | Whether clients send the bare program name (`command`, never path or arguments) and `pid`. |
| `required` | `bool` | `false` | `true` or `false` | When `true`, refuse reservations that do not name at least one of `thread_id`, `run_id`, or `job_id`. |

Variable name validation (`VariableName`):

- Must match `^[A-Za-z_][A-Za-z0-9_]{0,127}$`.
- Must not match secret-like patterns (`TOKEN`, `SECRET`, `PASSW`, `CREDENTIAL`,
  `AUTHORIZ`, `COOKIE`, `API_?KEY`, or standalone `KEY`/`PASS`/`AUTH`/`PAT`).
- In `ballast ownership set`, pass comma-separated names for `*_env` (for example
  `thread_env=MY_THREAD,T3CODE_THREAD_ID`; pass `thread_env=` to clear to an empty list).

---

## 3. `[advanced]` (`src/ballastd/advancedsettings.py`)

Controls the Windows commit-limit guard, the order of the queue, the macOS guard, the crash log, how often the daemon reads the memory, and what
`ballast bench` and `ballast tune` do ([ADR 0018](../decisions/0018-bench-and-tune.md)).

### Windows commit-limit guard

On Windows, VRAM allocations also consume system
commit space (RAM + page files), read via `K32GetPerformanceInfo`. When `commit_guard` is
`true`, every admission gate and eviction plan also enforces:

```text
commit_available - all_workload_debt - all_reservation_debt >= commit_floor_bytes + total_charge
```

While `commit_guard` is `true` on Windows and the limit could not be read, every gate and plan
refuses a non-zero charge with the reason `commit unobserved`. The request waits for a reading,
as for a memory pool that was not observed, and nothing is evicted for it.

On Linux and macOS, the probe reports no commit limit (`None`), so the two
`commit_*` settings are stored and validated but have no effect.

| Name | Type (unit) | Default | Range | Description |
| --- | --- | --- | --- | --- |
| `commit_guard` | `bool` (switch) | `true` | `false` or `true` (CLI: `on`/`off`/`true`/`false`) | Whether admissions and plans enforce the Windows commit limit. |
| `commit_floor_bytes` | `int` (bytes) | `1073741824` (`1 GiB`) | `0` to `1099511627776` (`1 TiB`) | Commit space that admissions must leave free. CLI accepts raw integer bytes or IEC strings (`2GiB`, `512MiB`). |
| `queue_policy` | `str` (choice) | `first_fit` | `first_fit`, `fifo`, `priority`, `shortest`, `fair_share`, `deadline`. See [Order waiting work](../QUEUE.md) | Who goes first when several wait: first_fit: no order: whoever fits first goes first; fifo: whoever waits longest goes first; priority: the highest priority goes first; shortest: the shortest estimated time goes first; fair_share: the owner that holds the least goes first; deadline: whoever gives up soonest goes first. |
| `queue_ageing_s` | `float` (seconds) | `30.0` | `0.0` to `86400.0` | Under an order, whoever has waited this long goes ahead of all that waited less. 0 turns it off. |
| `queue_backfill` | `bool` (switch) | `false` | `false` or `true` | Under an order, work that fits now may pass work that is ahead of it and does not fit. Work that has waited for queue_ageing_s is never passed. |

### macOS guard, other programs and the crash log

`macos_*` and `heavy_*` act on macOS only. `macos_guard` is the main switch: while it is off,
nothing below refuses new work, but `ballast status` still shows the figures. A limit of 0 turns
its check off. A check that is on and cannot read its figure refuses new work. The guard is on
by default. It only gates work that asks ballastd for admission, and never kills a program that
did not ask.

| Name | Default | Range | Meaning |
| --- | --- | --- | --- |
| `macos_guard` | on | on or off | When on, new work waits outside while macOS itself is short of memory. Nothing that runs is stopped. |
| `macos_refuse_at_warning` | on | on or off | Refuse new work while the kernel reports the memory pressure level 'warning'. |
| `macos_refuse_at_critical` | on | on or off | Refuse new work while the kernel reports the memory pressure level 'critical'. |
| `macos_segments_percent` | 60% | 0% to 100% | Refuse new work once this share of the memory compressor's segments is in use. At 100% macOS can stop with a kernel panic. 0 turns the check off. |
| `macos_swap_used_percent` | 50% | 0% to 1000% | Refuse new work once swap holds this much, as a share of the physical memory. 0 turns the check off. |
| `macos_swapfiles` | 8 | 0 to 100 | Refuse new work once there are this many swap files. 0 turns the check off. |
| `macos_swapout_bytes_per_s` | 100 MiB | 0 to 1024 GiB | Refuse new work while macOS writes this much to swap each second. 0 turns the check off. |
| `macos_vm_free_bytes` | 8 GiB | 0 to 16384 GiB | Refuse new work while the volume with the swap files has less free space than this. 0 turns the check off. |
| `heavy_watch` | off | on or off | macOS: add up the memory of programs that ballastd did not start, by program name, and show the heavy ones. Refuses nothing by itself. |
| `heavy_enforce` | off | on or off | Refuse new work while a cap below is reached. Needs 'watch'. The programs themselves are never touched. |
| `heavy_min_bytes` | 1 GiB | 1 MiB to 1024 GiB | Programs of one name count as heavy from this much memory together. |
| `heavy_budget_percent` | 60% | 0% to 1000% | The most that all heavy programs may hold together, as a share of the physical memory. 0 turns the cap off. |
| `heavy_max_processes` | 32 | 0 to 10000 | The most processes that heavy programs of one name may have, for example the workers of a test runner. 0 turns the cap off. |
| `telemetry_log` | on | on or off | Keep a small log of memory figures on the disk, to find out after a crash what happened. It holds no arguments, paths, users or addresses. |
| `telemetry_interval_s` | 10 s | 1 s to 3600 s | The time between two entries. |
| `telemetry_pressure_interval_s` | 2 s | 1 s to 3600 s | The time between two entries while the guard refuses new work. |
| `telemetry_file_bytes` | 4 MiB | 64 KiB to 256 MiB | A file that reaches this size is closed and a new one begins. |
| `telemetry_files` | 4 | 1 to 50 | How many files are kept. The oldest one is deleted. |
| `telemetry_processes` | 8 | 0 to 50 | How many of the largest programs each entry names. 0 names none. |

`heavy_*` adds up resident memory by program name, so memory that forked processes share counts
more than once: the sum is an upper bound. It never signals, pauses or stops a program.

What is in the crash log and how to read it:
[Diagnose a Mac that crashed](../how-to/diagnose-a-crash.md). Why these limits:
[ADR 0021](../decisions/0021-macos-pressure-guard-and-crash-log.md).

### Room for more workers

The `headroom_*` settings are used by `ballast headroom` only (also `GET /headroom` and MCP
`get_headroom_recommendation`). They are advice: no admission changes. A query or CLI flag replaces the first three for one
answer. CPU load is not an input and VRAM is not counted. See
[the reference](../REFERENCE.md#room-for-more-workers).

| Name | Type (unit) | Default | Range | Description |
| --- | --- | --- | --- | --- |
| `headroom_per_worker_mib` | `int` (count, MiB) | `1024` | `16` to `1048576` | How much memory `ballast headroom` counts for each further worker. Advice only: no admission changes. |
| `headroom_reserve_mib` | `int` (count, MiB) | `1024` | `0` to `1048576` | How much `ballast headroom` leaves free on top of the safety floor. Advice only: no admission changes. |
| `headroom_max_recommended_slots` | `int` (count) | `16` | `1` to `1024` | `ballast headroom` never recommends more workers than this in total. Advice only: no admission changes. |
| `headroom_swapout_mib_per_s` | `int` (count, MiB/s) | `32` | `0` to `1048576` | `ballast headroom` recommends no more workers while the system writes this much to swap each second. 0 turns the check off. Advice only: no admission changes. |

### Time limits, benchmark and tuning

`sweep_interval_s` may be under `[daemon]` or under `[advanced]`, not with two values. The `bench_*`
and `tune_*` settings change nothing in an admission: they only steer the two commands. For one
run, `ballast bench --set NAME=VALUE` and `ballast tune --set NAME=VALUE` replace them.

| Name | Type (unit) | Default | Range | Description |
| --- | --- | --- | --- | --- |
| `sweep_interval_s` | `float` (seconds) | `2.0` | `0.001` to `3600.0` | The daemon looks at free memory this often. The same setting as sweep_interval_s of [daemon]. |
| `probe_timeout_s` | `float` (seconds) | `30.0` | `1.0` to `600.0` | A look that takes longer has failed: nothing new is admitted until one succeeds. A GPU driver that hangs then holds nobody up. |
| `shutdown_timeout_s` | `float` (seconds) | `120.0` | `1.0` to `3600.0` | How long a daemon that stops waits for starts and stops that are under way. What is left then is settled at the next start. |
| `lease_idle_ttl_s` | `float` (seconds) | `900.0` | `0.0` to `604800.0` | A lease for which neither the request nor the profile names a timer ends this long after its last renewal, on top of the time that its start may take. 0 turns it off. 'never' in the request asks for a standing lease. |
| `bench_probes` | `bool` (switch) | `true` | `false` or `true` | Whether a benchmark times how long this machine's memory takes to read. |
| `bench_daemon` | `bool` (switch) | `true` | `false` or `true` | Whether a benchmark starts a daemon of its own, with the fake driver, and times it. |
| `bench_samples` | `int` (count) | `30` | `5` to `1000` | How often a benchmark reads the memory of this machine. |
| `bench_sample_pause_s` | `float` (seconds) | `0.1` | `0.0` to `10.0` | How long it waits between two of them. |
| `bench_requests` | `int` (count) | `40` | `5` to `1000` | How often it sends each request to the private daemon. |
| `bench_cycles` | `int` (count) | `20` | `1` to `500` | How many of each it makes and releases in the private daemon. |
| `bench_starts` | `int` (count) | `3` | `1` to `20` | How often it starts the private daemon. |
| `bench_time_limit_s` | `float` (seconds) | `120.0` | `5.0` to `600.0` | A benchmark that takes longer is cut short, and keeps what it has. |
| `bench_min_free_bytes` | `int` (bytes) | `1 GiB` | `0` to `1 TiB` | With less free memory than this, a benchmark starts no private daemon. |
| `bench_output_dir` | `str` (folder) | empty | empty, or a local absolute folder (`~/x` too) | Where raw data and results go. Empty: the data folder of the user. Never in a checkout of ballastd. |
| `tune_min_samples` | `int` (count) | `10` | `5` to `1000` | Fewer than this, and tune makes no proposal from them. |
| `tune_max_age_days` | `int` (count) | `30` | `1` to `3650` | Tune refuses a benchmark that is older than this many days. |
| `tune_sweep_percent` | `float` (percent) | `2.0` | `0.1` to `50.0` | Tune proposes an interval at which the looks take no more than this share of the time. |
| `tune_sweep_max_s` | `float` (seconds) | `5.0` | `1.0` to `60.0` | Tune never proposes a longer interval than this between two looks. |
| `tune_min_change_percent` | `float` (percent) | `20.0` | `0.0` to `100.0` | Tune leaves a value alone if it would grow by less than this share. |
| `tune_swing_factor` | `int` (count) | `2` | `1` to `10` | Tune leaves this many times as much free as the free memory moved during the benchmark. |
| `tune_spare_bytes` | `int` (bytes) | `256 MiB` | `0` to `1 TiB` | How much it leaves free on top of that. |
| `tune_floor_max_percent` | `float` (percent) | `25.0` | `1.0` to `50.0` | Tune never proposes to leave a larger share of a pool or of the commit limit free. |
