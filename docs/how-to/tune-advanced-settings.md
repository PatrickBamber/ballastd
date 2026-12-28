# How to tune Advanced settings

`ballastd` keeps sensible defaults up front and groups enthusiast and operator tuning under
three **Advanced** settings books. Every book uses the same precedence and persistence model:

1. **Runtime overrides** saved atomically in `<state_dir>/*.json` (highest priority).
2. **`ballastd.toml`** sections (`[auto_optimise]`, `[ownership]`, `[advanced]`).
3. **Built-in defaults** (lowest priority).

Runtime changes take effect immediately and survive daemon restarts without modifying your
`ballastd.toml`. Setting a value to `null` (or running `reset`) removes the runtime override
so the setting falls back to `ballastd.toml` or its default.

For the complete list of setting names, types, defaults, and ranges, see the
[Advanced settings reference](../reference/advanced-settings.md).

---

## 1. Tune Auto Optimise (`[auto_optimise]`)

Controls when Auto Optimise triggers, how long it pauses between stops, how long manual
Optimise plans stay valid, and how long to wait for a model server's metrics response.

> **Note:** Whether Auto Optimise is *enabled* (`off`, `balanced`, `aggressive`) is an
> operational mode, not a saved setting. It always starts `off` after a daemon restart and is
> never exposed as an MCP mutation tool.

### Via Web UI

Open `http://127.0.0.1:7433/ui`, go to **Workloads**, and expand **Advanced** below the
Auto Optimise bar. Adjust sliders or numeric inputs and click **Save**. Use **Reset all**
(or each setting's reset button) to return to `ballastd.toml` or defaults.

### Via CLI

```sh
ballast auto show
ballast auto set balanced_room_percent=15 cooldown_s=90 stops_per_pass=2
ballast auto reset cooldown_s
ballast auto reset --all
```

To change the active mode until the next daemon restart:

```sh
ballast auto mode balanced   # off | balanced | aggressive
```

### Via `ballastd.toml`

```toml
[auto_optimise]
balanced_room_percent = 15.0
balanced_pressure_s = 45.0
cooldown_s = 90.0
stops_per_pass = 2
```

### Via HTTP API

```sh
curl -s http://127.0.0.1:7433/optimise/settings
curl -s -X POST http://127.0.0.1:7433/optimise/settings \
  -H "Content-Type: application/json" \
  -d '{"balanced_room_percent": 15.0, "cooldown_s": null}'
```

### Via MCP

- Read: `get_auto_optimise_settings` (`{}`)
- Update / reset: `set_auto_optimise_settings` (`{"balanced_room_percent": 15.0, "cooldown_s": null}`)

---

## 2. Tune Reservation Ownership (`[ownership]`)

Controls which environment variables clients inspect to attach caller identity claims
(`thread_id`, `run_id`, `job_id`, `command`) to memory reservations, and whether reservations
without an identity claim are refused.

### Via Web UI

Open `http://127.0.0.1:7433/ui`, expand **Detailed tables > Reservations**, and open
**Advanced: who a reservation is for**. Edit the toggles or comma-separated variable lists
and click **Save**.

### Via CLI

```sh
ballast ownership show
ballast ownership set thread_env=MY_AGENT_THREAD,T3CODE_THREAD_ID required=true
ballast ownership reset required
ballast ownership reset --all
```

### Via `ballastd.toml`

```toml
[ownership]
detect = true
thread_env = ["MY_AGENT_THREAD", "T3CODE_THREAD_ID"]
run_env = ["MY_AGENT_RUN"]
job_env = ["BCOORD_ASYNC_JOB", "BCOORD_JOB"]
record_command = true
required = false
```

Variable names that look like secrets (for example containing `TOKEN`, `SECRET`, `PASSW`,
`API_KEY`, or `AUTH`) are rejected by both daemon and client.

### Via HTTP API

```sh
curl -s http://127.0.0.1:7433/ownership
curl -s -X POST http://127.0.0.1:7433/ownership \
  -H "Content-Type: application/json" \
  -d '{"thread_env": ["MY_AGENT_THREAD"], "required": null}'
```

### Via MCP

- Read: `get_ownership_settings` (`{}`)
- Update / reset: `set_ownership_settings` (`{"thread_env": ["MY_AGENT_THREAD"], "required": null}`)

---

## 3. Tune the Windows Commit-Limit Guard (`[advanced]`)

On Windows, VRAM allocations also consume system commit space (RAM + page files). When
`commit_guard` is enabled, `ballastd` refuses admissions that would leave less than
`commit_floor_bytes` of commit headroom across all pools. If Windows' limit cannot be read,
new work is refused with `commit unobserved` until it can; switching the guard off lifts that.
On Linux and macOS these two settings are stored and validated normally but have no effect at
admission time. `[advanced]` also holds the order of waiting work, which counts on every system: see [QUEUE.md](../QUEUE.md).

### Via Web UI

Open **Settings** (the gear) and go to **Advanced**. The bar shows how full the commit limit is.
Change the switch or the size in GiB and click **Save**.

### Via CLI

```sh
ballast advanced show
ballast advanced set commit_floor_bytes=2GiB
ballast advanced set commit_guard=off
ballast advanced reset commit_guard
ballast advanced reset --all
```

`ballast advanced set` accepts `on`/`off`/`true`/`false` for a switch, raw integer bytes or IEC
quantities (`2GiB`, `512MiB`) for a size, and a number for the rest.

On a Mac, for example:

```sh
ballast advanced set macos_segments_percent=50 macos_vm_free_bytes=16GiB
ballast advanced set heavy_watch=on                        # only shows other heavy programs
ballast advanced set heavy_enforce=on heavy_max_processes=16   # also refuses new work
ballast advanced set macos_refuse_at_warning=off           # refuse at 'critical' only
ballast advanced set telemetry_log=off                     # no crash log
```

### Via `ballastd.toml`

```toml
[advanced]
commit_guard = true
commit_floor_bytes = 2147483648
```

### Via HTTP API

```sh
curl -s http://127.0.0.1:7433/settings/advanced
curl -s -X POST http://127.0.0.1:7433/settings/advanced \
  -H "Content-Type: application/json" \
  -d '{"commit_floor_bytes": 2147483648, "commit_guard": null}'
```

### Via MCP

- Read: `get_advanced_settings` (`{}`)
- Update / reset: `set_advanced_settings` (`{"commit_floor_bytes": 2147483648, "commit_guard": null}`)

---

## 4. Tune the room for more workers (`[advanced]`)

`ballast headroom` says how many more parallel workers fit in memory. The `headroom_*` settings change only that advice,
never an admission. For workers that need about 2 GiB each, with at most 8 at once:

```sh
ballast advanced set headroom_per_worker_mib=2048 headroom_max_recommended_slots=8
ballast headroom
ballast advanced reset headroom_per_worker_mib headroom_max_recommended_slots
```

For one answer only, use a flag: `ballast headroom --per-worker-mib 2048`. All four settings:
[Advanced settings reference](../reference/advanced-settings.md#room-for-more-workers).

---

## 5. Measure this machine, then tune from it

`ballast bench` times the memory probes and a private daemon with the `fake` driver. It starts
no workload and stops none. `ballast tune` proposes settings that follow from the result, and
changes nothing unless `--apply` is there:

```sh
ballast bench                  # add --json for scripts
ballast tune                   # only shows what it would change, and why
ballast tune --apply           # asks the daemon to change those settings
ballast advanced reset --all   # back to ballastd.toml or the defaults
```

Raw data goes to the data folder of the user. To choose another one, outside every checkout of
`ballastd`: `ballast advanced set bench_output_dir=/path/to/results`. Over MCP: `run_benchmark`,
`plan_tuning`, `apply_tuning`.

---

## 6. Tune bcoord settings (`~/.config/bcoord/config.toml`)

`bcoord` does not run a daemon, and `bcoord mcp` changes no settings; they live in one small TOML
file and can be edited safely from the CLI while preserving comments:

```sh
bcoord config get
bcoord config set weights.batch 50
bcoord config set memory.headroom 4G
bcoord config set jobs.thread_env MY_AGENT_THREAD
bcoord config reset weights.batch
```

See the [bcoord reference](../reference/bcoord-reference.md) for all keys and defaults.
