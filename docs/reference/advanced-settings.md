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
| Advanced (Windows commit guard) | `[advanced]` | `advanced.json` | `ballast advanced show\|set\|reset` | `GET`/`POST /settings/advanced` | `get_advanced_settings`, `set_advanced_settings` | *Not yet in Web UI* |

Auth scopes across HTTP API and MCP:

- Reading (`GET`, `get_*`, `show`) requires the `read` scope.
- Modifying (`POST`, `set_*`, `set`, `reset`) requires the `mutate` scope.
- Unknown fields are rejected (HTTP 422 / MCP `isError` / CLI exit 2).

---

## 1. `[auto_optimise]` (`src/ballastd/autosettings.py`)

Controls Auto Optimise thresholds, pacing, what counts as idle, shadow mode, manual Optimise plan
validity, and how model servers are asked. Changing any setting clears the current pressure streak and ends any pass in
progress.

| Name | Type (unit) | Default | Range | Description |
| --- | --- | --- | --- | --- |
| `balanced_room_percent` | `float` (percent) | `10.0` | `0.5` to `50.0` | Pool headroom share below which `balanced` mode may stop idle work. |
| `balanced_pressure_s` | `float` (seconds) | `45.0` | `5.0` to `3600.0` | Unbroken duration room must stay below `balanced_room_percent`. |
| `aggressive_room_percent` | `float` (percent) | `20.0` | `0.5` to `50.0` | Pool headroom share below which `aggressive` mode may stop idle work. |
| `aggressive_pressure_s` | `float` (seconds) | `15.0` | `5.0` to `3600.0` | Unbroken duration room must stay below `aggressive_room_percent`. |
| `cooldown_s` | `float` (seconds) | `120.0` | `10.0` to `86400.0` | Pause after stopping a workload (or completing a pass) before stopping another. |
| `stops_per_pass` | `int` (count) | `1` | `1` to `10` | Maximum idle workloads stopped before `cooldown_s`; each subsequent stop requires verified release and a fresh sweep still showing pressure. |
| `plan_lifetime_s` | `float` (seconds) | `300.0` | `30.0` to `3600.0` | How long a manual Optimise plan (`POST /optimise/plan`) remains confirmable. |
| `answer_timeout_s` | `float` (seconds) | `1.5` | `0.2` to `10.0` | Timeout waiting for a model server to report activity; timeouts yield `Unknown` (never `Idle`). |
| `protect_recent_s` | `float` (seconds) | `0.0` | `0.0` to `86400.0` | It never stops a workload that was used within this time. 0 leaves it to idle_after_s and to what was used several times lately. |
| `shadow` | `bool` (switch) | `false` | `false` or `true` (CLI: `on`/`off`/`true`/`false`) | Writes down what Auto Optimise would stop, and whether that was needed again soon. It never stops anything itself, and also runs while Auto Optimise is off. |
| `shadow_room_percent` | `float` (percent) | `3.0` | `0.5` to `50.0` | Shadow mode compares your settings with a careful one. It acts below this room. |
| `shadow_pressure_s` | `float` (seconds) | `15.0` | `5.0` to `3600.0` | How long the room has to stay that low for the careful one. |
| `shadow_cooldown_s` | `float` (seconds) | `30.0` | `10.0` to `86400.0` | The pause of the careful one after a stop. |
| `shadow_protect_recent_s` | `float` (seconds) | `0.0` | `0.0` to `86400.0` | The careful one never stops what was used within this time. |
| `idle_after_s` | `float` (seconds) | `900.0` | `1.0` to `604800.0` | A workload whose server reports no use for this long is idle. The policy of one workload can say otherwise. |
| `recent_uses` | `int` (count) | `3` | `0` to `100` | Used this often lately, a workload is not stopped although it is idle. 0 stops it as soon as it is idle. |
| `recent_within_s` | `float` (seconds) | `3600.0` | `60.0` to `604800.0` | The time in which those uses are counted. |
| `read_every_s` | `float` (seconds) | `15.0` | `1.0` to `30.0` | The longest time between two readings of each model server. It reads more often if workloads count as idle sooner than four times this. |

For `idle_after_s`, `recent_uses` and `recent_within_s`, a value set under `[policies.<workload>]` counts before all of the
above for that workload. `[daemon].idle_after_s` still works in place of `[auto_optimise].idle_after_s`; setting both is a
configuration error. The `shadow_*` values are the careful settings that shadow mode compares with yours. The shadow report
is in `ballast auto shadow`, `GET /optimise/shadow` and the MCP tool `get_shadow_report`.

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

Controls the Windows commit-limit guard. On Windows, VRAM allocations also consume system
commit space (RAM + page files), read via `K32GetPerformanceInfo`. When `commit_guard` is
`true`, every admission gate and eviction plan also enforces:

```text
commit_available - all_workload_debt - all_reservation_debt >= commit_floor_bytes + total_charge
```

On Linux and macOS, the probe reports no commit limit (`None`), so these settings are stored
and validated but have no effect.

| Name | Type (unit) | Default | Range | Description |
| --- | --- | --- | --- | --- |
| `commit_guard` | `bool` (switch) | `true` | `false` or `true` (CLI: `on`/`off`/`true`/`false`) | Whether admissions and plans enforce the Windows commit limit. |
| `commit_floor_bytes` | `int` (bytes) | `1073741824` (`1 GiB`) | `0` to `1099511627776` (`1 TiB`) | Commit space that admissions must leave free. CLI accepts raw integer bytes or IEC strings (`2GiB`, `512MiB`). |
