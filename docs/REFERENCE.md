# Reference

Details behind the [README](../README.md). Step-by-step instructions are in
[SETUP.md](SETUP.md). Run `ballast COMMAND --help` for every option.

- [What it does](#what-it-does)
- [Command line, HTTP API and MCP](#command-line-http-api-and-mcp)
- [Finding the daemon and its token](#finding-the-daemon-and-its-token)
- [Running as a service](#running-as-a-service)
- [Token file](#token-file)
- [Reservations and drain](#reservations-and-drain)
- [Room for more workers](#room-for-more-workers)
- [Container workloads](#container-workloads)
- [Readiness](#readiness)
- [Audit log and state](#audit-log-and-state)
- [macOS](#macos)
- [Windows](#windows)
- [Advanced settings](#advanced-settings)
- [Benchmark and tuning](#benchmark-and-tuning)
- [Web GUI](#web-gui)
- [Idle workloads](#idle-workloads)
- [Linked machines](#linked-machines)
- [Memory accounting](#memory-accounting)
- [Development](#development)

## What it does

- **Models memory pools explicitly.** Unified-memory systems (CPU and accelerators share one
  pool: Linux and Apple Silicon) and discrete NVIDIA or AMD GPUs with separate VRAM and RAM
  pools.
- **Keeps a charge ledger.** Every admitted workload is charged its declared memory until its
  observed use catches up, so a recently started workload is never forgotten. See
  [How usage is measured](#how-usage-is-measured).
- **Leases workloads to owners.** Leases are bound to processes or cgroups and released
  safely on exit, failure or daemon restart.
- **Gates startup per memory domain.** A workload starts only once eviction has actually
  freed the memory it needs.
- **Guards against thrashing.** On Linux, memory pressure (PSI) and refault signals can block
  new admissions before the kernel kills something.

## Command line, HTTP API and MCP

- **CLI** `ballast` (also installed as `ballastd`): `serve`, `demo`, `status`, `plan`, `run`,
  `lease acquire|renew|release|list`, `reserve`, `reservations`, `headroom`, `queue`, `ownership`, `drain`, `optimise`,
  `init --detect`, `doctor`, `calibrate`, `bench`, `tune`, `auto`, `advanced`, `config check`, `state check`, `state breaches`,
  `service install|uninstall|start|stop|status|print`, `link`, `tray`, `mcp`, `mcp config`.
  Most commands accept `--json`.
- **HTTP API** on `127.0.0.1:7433`, with an optional Unix socket (not on Windows). Binding any
  other address requires bearer tokens. Every method but `GET`, `HEAD` and `OPTIONS` is
  refused with 403 when its `Origin` is a foreign web page. Pages from loopback hosts are not
  foreign. With tokens, neither are the daemon's own address and `allowed_origins`; the token
  is still required. Without tokens a non-loopback `Host` over TCP is refused too.
- **MCP**: `ballast mcp --transport stdio` (a proxy to the daemon), or streamable HTTP served
  by the daemon at `/mcp`. Tools: `get_status`, `get_headroom_recommendation`, `plan_workload`, `acquire_lease`,
  `release_lease`, `doctor`, `list_reservations`, `reserve_memory`, `renew_reservation`,
  `release_reservation`, `drain`, `get_auto_optimise_settings`, `set_auto_optimise_settings`,
  `get_ownership_settings`, `set_ownership_settings`,
  `get_advanced_settings`, `set_advanced_settings`, `run_benchmark`, `plan_tuning`, `apply_tuning`.
  `ballast mcp config --client claude-code|codex|cursor|generic
  [--transport stdio|streamable-http]` prints a client entry. It refers to `BALLASTD_TOKEN`
  (change with `--token-env`) and never contains the secret. It names an address only if you give `--url` or
  `BALLAST_URL`; without one, stdio finds the daemon of this machine and its token file, and streamable HTTP gets
  the address from its `ballastd.toml`.

```sh
ballast serve --config ballastd.toml          # foreground, instead of the service
ballast run my-model -- ./my-agent --task x   # lease held for the command's lifetime
ballast lease acquire my-model --ttl never    # standing lease; waits until ready
ballast lease list && ballast lease release lease-…   # owner defaults to cli-<user>
ballast reserve 12GiB -- ./render.sh          # memory held for an unmanaged command
ballast drain                                  # release everything (verified)
```

The authenticated `GET /doctor` endpoint and MCP `doctor` tool inspect the daemon's host.
`ballast doctor` checks the host you run it on.

## Finding the daemon and its token

The first match wins.

| | Order |
| --- | --- |
| Address | `--uds`/`--url`, then `BALLAST_UDS`/`BALLAST_URL`, then `[api]` `host`/`port` of `~/.config/ballastd/ballastd.toml` (`$XDG_CONFIG_HOME` respected; a wildcard bind maps to loopback), then `http://127.0.0.1:7433` |
| Token | `--token`, then `BALLAST_TOKEN`/`BALLASTD_TOKEN`, then `BALLASTD_READ_TOKEN` or `BALLASTD_MUTATE_TOKEN` (read commands try read first; changing commands use mutate), then the same names in `~/.config/ballastd/ballastd.env` |

The token file is used only when the address is that local daemon (from its `ballastd.toml`
or the default). An explicit `--url`, `--uds`, `BALLAST_URL` or `BALLAST_UDS` never receives
its tokens. `ballast mcp` resolves the same way; `--token-env` wins when set, and if you name
your own variable and it is empty, an explicit address gets no other variable's token. The
file is read with the same checks as `serve --env-file`. An insecure file is ignored with a
warning. No token value is ever printed.

## Running as a service

`ballast service install` writes one definition and starts it.

| | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Manager | systemd user unit | launchd LaunchAgent | Task Scheduler task `ballastd` |
| Definition | `~/.config/systemd/user/ballastd.service` | `~/Library/LaunchAgents/dev.ballastd.daemon.plist` | `~/.config/ballastd/ballastd.task.xml` |
| Comes back | `Restart=always` | `KeepAlive` | The task starts at logon and looks every minute; a supervisor restarts the daemon after 2 seconds, then up to 60 |
| Log | `journalctl --user -u ballastd` | `~/Library/Logs/ballastd/ballastd.out.log` and `ballastd.err.log` | `%USERPROFILE%\AppData\Local\ballastd\ballastd.log`, rotated at 5 MiB to `ballastd.log.1` |
| Workloads when the daemon stops | Keep running, adopted at the next start | Keep running | End with the daemon |

- `--dry-run` and `ballast service print` show what would be written, without writing.
  `install` does not overwrite a unit or task that `ballast` did not make unless you pass
  `--force`.
- `ballast service start|stop|status` control it. `status` exits 1 if it is not running.
  `stop` lasts until `start` or your next login, except on Windows, where the task stays off
  until `start`.
- `--scope user` (default) needs no root. `--scope system` (Linux and macOS only) writes a
  system service and must run as root.
- **Linux.** To keep a user service after you log out, run `loginctl enable-linger $USER`;
  `install` prints this hint. With `cgroup_parent = "auto"` (which `init --detect` sets when
  systemd user delegation is available), the unit's `Delegate=yes` and
  `DelegateSubgroup=supervisor` let the daemon run in `<unit cgroup>/supervisor` and create
  workload scopes in `<unit cgroup>/workloads` without root. `DelegateSubgroup=` needs
  systemd 254; older versions ignore it and the daemon moves itself, if it is alone in its
  cgroup. If `auto` cannot be resolved, `serve` exits 2 before it binds. `ballast doctor`
  checks this.
- **Windows.** The task runs as your user and needs no administrator. It starts the daemon
  with `pythonw.exe`, so there is no window. `--host` and `--port` are not accepted: set them
  under `[api]`. `uninstall --drain` is not supported: run `ballast drain --close`, then
  `ballast service uninstall`.
- **Uninstall.** `uninstall` removes only what `ballast` made. On Linux and macOS workloads
  keep running unless you use `uninstall --drain`, which first calls the running daemon's
  `POST /drain`. If the drain fails, nothing is removed unless you pass `--force`. It asks
  only the daemon that this service runs, whatever `BALLAST_URL` says.
- `install` drops a `--host`/`--port` that equals the config's value, and keeps one that
  differs with a note, because local clients read the config to find the daemon.

## Token file

Tokens go in `~/.config/ballastd/ballastd.env` (on Windows
`%USERPROFILE%\.config\ballastd\ballastd.env`), for example `BALLASTD_MUTATE_TOKEN=...`.
Another file can be named with `--env-file`. The service then does not start without it, and
installing again keeps it. Tokens are never written into a unit, plist or task. Linux uses
`EnvironmentFile=`; macOS and Windows pass `serve --env-file PATH`, and `install` checks the
file, its tokens and bind safety first.

`serve --env-file` accepts a regular file (not a symlink) of at most 64 KiB, owned by the
daemon's user with mode 0600 or stricter. On Windows only you, `SYSTEM` and the
administrators may be able to open it. Syntax: `KEY=VALUE` lines, blank lines and `#`
comments, an optional `export ` prefix and one optional pair of matching quotes; no escapes,
no `$` expansion, no whitespace in values. Only `BALLASTD_READ_TOKEN` and
`BALLASTD_MUTATE_TOKEN` (or the names given by `--read-token-env`/`--mutate-token-env`) are
allowed, each once. A variable set both in the environment and in the file is an error.
Values are never passed to workloads or logged.

Each token is at least 16 characters. Several, separated by commas, are accepted per scope.
`mutate` includes `read`.

## Reservations and drain

`ballast reserve 12GiB [--pool P] [--ttl S] [--label L] [--no-evict] -- CMD...` holds memory
while CMD runs, for work ballastd does not launch. `BALLAST_RESERVATION_ID` is exported to
CMD, the reservation is renewed in the background (every TTL/3 by default) and released on
exit or SIGINT/SIGTERM. CMD's exit status is forwarded. Without CMD it is held until
signalled.

- A reservation counts against headroom for plans, leases and other reservations. It can
  evict evictable workloads of priority 0 or lower (verified), as a reservation counts as
  priority 0. It never evicts `evictable = false` ones or takes the safety floor.
- It survives daemon restarts and expires after its TTL unless renewed.
- On Linux with a systemd user manager, CMD runs in its own transient scope and the
  reservation is *attributed* to it: only what CMD does not use yet stays held, so its memory
  is not counted twice. `--no-scope` (or `BALLAST_SCOPE=0`) turns this off.
- On macOS it is attributed to CMD's process and everything that starts. On Linux without a
  systemd user manager it is attributed to CMD's process alone, so what its children use
  stays held as well. In a container with process IDs of its own, nothing is attributed.
- For a job that already runs, use `--cgroup PATH` (Linux) or `--pid PID` (on macOS with
  everything it started, elsewhere without its children; the daemon's user must be able to read it).
- `--wait S` (`wait_s`, up to 60) waits for room, and for memory pressure on the host to pass, instead of failing at once. Without it, a request that does
  not fit fails with `insufficient_memory`. Its `details` name the `pool`, `requested_bytes`,
  `admissible_bytes` and `retry_after_s`. Do not poll `GET /status` first: others can take the room
  between the two calls. The daemon checks and reserves in one step.
- On Linux, Docker starts containers outside the launcher's scope. By default,
  `ballast reserve 24GiB -- docker run --rm IMAGE` measures the container automatically.
  A private PATH entry captures the first `docker run` or `docker container run` at
  startup (including inside a script) using Docker's `--cidfile`. The CLI verifies the
  full ID against the local init process's cgroup. It never guesses from names or
  other containers on the machine. Keep the command running for the life of the job.
  A detached launch by itself releases the reservation when the CLI exits.
- For a delayed launch (more than 250 ms after scope detection), an absolute Docker
  path, or a command that supplies its own ID file, use
  `ballast reserve 24GiB --docker-container bench -- docker run --rm --name bench IMAGE`
  or replace the Docker command with a script that creates that named container and
  waits for it to finish. Choose an unused name. The CLI checks Docker before launch,
  then waits up to 60 seconds for the local container and verifies its full ID against
  the init process's cgroup. Only that container counts toward the reservation.
  A failed match leaves the full amount held. A replacement container needs a new
  reservation. Labels are for display and never select a container.
- Without a target, or when it cannot be measured, the reservation is `unattributed` and held
  in full. See [Reservations and headroom](#reservations-and-headroom).
- HTTP: `GET|POST /reservations` (optional `identity`, `cgroup` or `pid`, plus `boot_id` and `pid_start`),
  `POST /reservations/{id}/attribution`, `POST /reservations/{id}/renew`,
  `DELETE /reservations/{id}`.
- `ballast mcp` over stdio uses `POST /mcp/session`, a response that stays open, and
  `POST /mcp/reservations` (`session`, `request`). When that connection closes, the daemon releases
  what was reserved through it and nothing else. Both need the `mutate` scope and a caller on this
  computer (else 403 `loopback_only`), and no link carries them. Other clients use `/reservations`.

### Who a reservation is for

`owner` is the key that renews and releases a reservation, and by default only names a process that is soon gone.
`identity` says which agent the memory is for:

| Field | Flag of `ballast reserve` | Variables, in this order |
| --- | --- | --- |
| `thread_id` | `--thread` | `BALLAST_OWNER_THREAD`, then `thread_env`: `T3CODE_THREAD_ID` |
| `run_id` | `--run-id` | `BALLAST_OWNER_RUN`, then `run_env`: none |
| `job_id` | `--job-id` | `BALLAST_OWNER_JOB`, then `job_env`: `BCOORD_ASYNC_JOB`, `BCOORD_JOB` |
| `command` | | `BALLAST_OWNER_COMMAND`, else the name of the program; never a path or arguments |
| `pid` | | the process that asked |

A flag, or a field in the request, comes before a variable. `source` says which it was: `explicit`, `environment` or `mixed`.
IDs are 1 to 512 printable ASCII characters without spaces; a variable with anything else is skipped and named in a warning.
`thread_env`, `run_env` and `job_env` may not name a variable that can hold a secret, such as one with `TOKEN` in its name: the daemon refuses it, and so does a client.

- **It is a claim.** ballastd checks its form, keeps it and shows it. It gives no access and changes no decision about memory. Do not put a secret there.
- **It is not the attribution.** That is the cgroup or process whose memory is measured, and ballastd verifies it. A reservation can have
  either, both or none. `reservation_coverage` in `GET /status` counts them separately, and `attribution_problem` explains a
  failed attribution. It is null when no process or cgroup was named.
- **Any app.** `BALLAST_OWNER_THREAD` is read first, so an app or a launcher that sets it needs no setting. An app with a variable of
  its own goes into `thread_env`.
- **T3 Code**, for example, sets `T3CODE_THREAD_ID` for the shells of its agents (seen with Claude, Codex and Antigravity), and
  `thread_env` names it by default. It sets no variable for the run, so that stays empty unless you pass it.
- **MCP.** `ballast mcp` over stdio is started by one agent, and reads its own environment if a call names nothing. Codex passes on only the variables that the
  entry names: `ballast mcp config --client codex` includes them. An endpoint that several agents share (`/mcp`, or `ballast mcp --transport
  streamable-http`) cannot know who calls: the agent has to pass `identity`.
- **Older versions.** The client asks `GET /ownership` first and sends no `identity` to a daemon that does not know it.

Change the settings with `ballast ownership set NAME=VALUE`, under **Advanced** next to the reservations in the dashboard, over MCP, with `POST /ownership`, or in
`ballastd.toml`. What was changed while the daemon ran counts more than the file, until `ballast ownership reset`.

```toml
[ownership]
detect = true                       # clients read the variables
thread_env = ["T3CODE_THREAD_ID"]   # the first one that is set counts
run_env = []
job_env = ["BCOORD_ASYNC_JOB", "BCOORD_JOB"]
record_command = true               # send the name of the program
required = false                    # refuse a reservation without a thread, run or job
```

`ballast drain [--close]` (`POST /drain`) releases all reservations and stops all leased
workloads with verified release. It reports anything it could not release and exits 1.
`--close` keeps refusing new work (and `/ready` says so) until restart, but only after a
clean drain. Requests that were already being admitted or launched get `admission_timeout_s` to
settle. If one has not by then, the drain fails with `workload_busy` or `reservation_busy` and ends
nothing. That request can only fail from then on: it gets no reservation, and what it launched is
stopped. Until it has ended, new work stays refused and `/ready` false; then drain again. Over HTTP, a daemon whose process ID is not the `expected_pid` in the body
refuses, and `GET /health?pid=N` tells whether `N` is its process ID (`pid_matches`).

## Room for more workers

`ballast headroom` (`GET /headroom`, MCP `get_headroom_recommendation`) says how many more parallel workers fit in memory
now. It is advice only: it reserves nothing, changes no state and no admission. It needs the `read` scope and is not carried
over a link. **CPU load is not an input**, because the daemon does not sample it for decisions. **VRAM is not counted**: only
the host memory pool and, on Windows while it is enforced, the commit limit.

### The figure

1. For the host pool, take what an admission could use now (`admissible`: headroom minus the safety floor) and subtract the
   memory to keep back (`reserve_mib`). Where the commit limit counts, do the same for it and take the smaller result.
2. Divide by the memory of one worker (`per_worker_mib`) and round down. That is what fits.
3. The answer is what fits, but at most `max_recommended_slots` minus the active reservations of the host pool
   (`active_workers`), and never below 0.

`available_headroom_mib` is the result of step 1, at least 0. It is `null` when the memory figures are missing or
cannot be trusted (order 1 below). If only the pressure guard cannot be read, it is still a number.
`shortfall_mib` is a proven shortage below the safety floor, rounded up to MiB, else 0. It does not count `reserve_mib`, and
it assumes that reservations whose use cannot be measured are fully used already. `safe_total_concurrency` is
`active_workers` plus the recommended workers, or less than `active_workers` on `scale_down`.

### Limiting factor

The first one that applies is named:

| Order | `limiting_factor` | When |
| --- | --- | --- |
| 1 | `telemetry_unavailable` | There is no host pool, the last sweep failed or is too old, a figure is missing, or the state store is inconsistent |
| 2 | `telemetry_unavailable` | The pressure guard cannot be read |
| 3 | `admission_closed` | The daemon is closing or draining |
| 4 | `memory_pressure`, `swap` or `guard_active` | The pressure guard refuses new work |
| 5 | `swap` | The host writes `headroom_swapout_mib_per_s` or more to swap each second. A rate that makes no sense counts as `telemetry_unavailable` |
| 6 | `active_reservations` | An eviction is under way in the host pool |
| 7 | `max_slots_cap` | The cap on workers allows fewer than what fits |
| 7 | `active_reservations` | Without what reservations still hold, more would fit |
| 7 | `commit_limit` | The commit limit of Windows leaves less than the memory |
| 7 | `memory` | Otherwise |

### Scale action

| `scale_action` | When | Workers recommended |
| --- | --- | --- |
| `scale_up` | Nothing refuses and at least one more worker fits | 1 or more |
| `hold` | No worker fits, something above (1 to 6) refuses, or the telemetry is unknown | 0 |
| `scale_down` | There is a proven shortage (`shortfall_mib` above 0), or the guard says the system is critically short | 0, and `safe_total_concurrency` is below `active_workers` (never below 0) |

Nothing unknown ever gives `scale_up`. Memory figures that cannot be trusted (order 1) always give `hold`. If they are good and
only the pressure guard cannot be read, the answer is `hold` too, or `scale_down` where the figures prove a shortage.

Asking leaves no trace in the pressure guard, so it does not change what the next admission is told.

### Request and answer

| Query parameter | CLI flag | Range | Setting if left out |
| --- | --- | --- | --- |
| `per_worker_mib` | `--per-worker-mib` | 16 to 1048576 | `headroom_per_worker_mib` |
| `reserve_mib` | `--reserve-mib` | 0 to 1048576 | `headroom_reserve_mib` |
| `max_recommended_slots` | `--max-recommended-slots` | 1 to 1024 | `headroom_max_recommended_slots` |

Over HTTP a value is 1 to 10 plain digits. Any other value, and an unknown or repeated parameter, is refused with 422
(`validation_error`). The CLI exits 2 for what is no whole number or out of range; it also reads `+16` and `1_6` as 16.

```sh
ballast headroom                              # action and count, the reason, the figures
ballast headroom --per-worker-mib 2048 --json # the answer of the daemon, unchanged
curl -s "http://127.0.0.1:7433/headroom?per_worker_mib=1024"
```

The exit code is 0 for every action. An example answer, with made-up figures:

```json
{
  "recommended_additional_workers": 4,
  "safe_total_concurrency": 6,
  "available_headroom_mib": 4300,
  "shortfall_mib": 0,
  "limiting_factor": "memory",
  "scale_action": "scale_up",
  "reason": "4 more workers of 1024 MiB fit in 4300 MiB of usable memory.",
  "active_workers": 2,
  "pool": "ram",
  "per_worker_mib": 1024,
  "reserve_mib": 1024,
  "max_recommended_slots": 16,
  "observed_age_s": 1.2
}
```

`observed_age_s` is the age of the figures. Over MCP, call `get_headroom_recommendation` with any of the three parameters, or
none. A worker counts in `active_workers` only while it has a reservation, so reserve memory for each one and then ask again.
See [the loop for a harness](how-to/integrate-any-agent-or-mcp-client.md#4-ask-before-you-spawn-workers).

## Container workloads

Linux only. Under the `process` driver a workload may set `driver = "docker"`. Its
`launch.argv` is `[image, *command]` and `launch.docker_args` holds `docker run` options.
ballastd runs it as `ballastd-<workload id>`, labelled `ballastd.workload_id`, measures it by
the container's own cgroup plus unified-memory GPU allocations, stops it with the image's
stop signal, kills it after `stop_grace_s`, and removes it once release is verified.
`docker_args` may not set `--name`, `-d`/`--detach`, `--rm`, `--restart`, `--cgroup-parent`,
`--label-file` or `ballastd.*` labels. The daemon's user needs access to the Docker socket.
Pull images first: `docker run`, including a pull, is limited to 15 minutes.

```toml
[[workloads]]
name = "vllm"
driver = "docker"
charges = { host = "38GiB" }
[workloads.launch]
argv = ["vllm/vllm-openai:latest", "--model", "/models/m"]
docker_args = ["--gpus", "all", "--ipc=host", "-p", "127.0.0.1:8000:8000", "-v", "/models:/models:ro"]
```

## Readiness

A workload with `[workloads.readiness]` stays `starting` (holding the part of its charge that
is not measured as used yet, and the pool's startup slot; `ballast status` shows the last probe
result) until the probe passes. If
the process exits or `startup_timeout_s` passes first, it is stopped with verified release
and the request fails (HTTP 502 `start_failed`, CLI exit 6). Probes are a loopback `http://`
GET (2xx by default, `status_min`/`status_max`) or a TCP connect, never a command.
`POST /leases` answers only once the workload runs; `lease acquire` and `run` wait as long as
the profile allows unless you pass `--timeout`. A daemon restart during a slow start keeps
probing.

```toml
[[workloads]]
name = "vllm"
startup_timeout_s = 600
[workloads.readiness]
kind = "http"                      # or: kind = "tcp", port = 8000
url = "http://127.0.0.1:8000/v1/models"
interval_s = 2.0                   # defaults: 2.0 / 2.0, status 200..299
timeout_s = 2.0
```

## Which workloads are stopped

Each profile has a `priority` in `[policies.NAME]` (-1000 to 1000, default 0). To make room,
ballastd stops running workloads by these rules:

- A workload never stops one of a strictly higher priority.
- The lowest priority goes first. Of equal priority, the one unused longest goes first.
- `evictable = false` pins a workload: it is not stopped, even for a higher priority.
- A reservation has no priority of its own. It counts as priority 0, the default.
- A running workload whose profile is no longer in the configuration counts as priority 0 too.

If there is not enough room without stopping a higher priority, the request fails with
`insufficient_memory` and nothing is stopped. The message and `ballast plan` name the running
workloads that were left alone for their priority. It fails at once, unless another workload in that pool is
just starting or stopping: then it waits for the outcome, up to `admission_timeout_s`. This is about making room only: `ballast optimise`, `drain` and a stop by the
operator do not compare priorities.

## After an eviction

ballastd is not in the path of a request, so a client in the middle of an answer only sees the
connection close. A streamed answer that ends without `[DONE]` or a `finish_reason` is cut off, not
finished. What happened is told elsewhere:

- Renewing or releasing the lease answers 410 `lease_evicted` for an hour, not `unknown_lease`. Only its
  owner is told, anyone else gets 409 `lease_owner_mismatch`. `details`
  has the `reason` (`evicted`: other work needed the memory, `operator_stop` or `idle_reclaimed`)
  and, after an eviction, `retry_after_s`, which is also the header `Retry-After`. A release while the workload is still
  stopping waits for that and succeeds.
- `evicted_for` in the same `details` names whom it was stopped for: `{"kind": "workload", "id", "spec_name"}`,
  `{"kind": "reservation", "id"}` or `{"kind": "operator"}`. It is `null` if nobody asked for the memory (Optimise). It never
  holds an owner, a label or a lease. The one named may have ended since, or failed to start.
- `endings` in `GET /status` and MCP `get_status` say the same. `ballast status` lists those that were evicted for other work.
- `ballast run` ends its command with exit code 7, within 10 seconds unless `--renew-every` is longer.

**Cooldown.** From the start of its eviction until 60 seconds after it has stopped, a workload starts only if
it fits without evicting another one. Otherwise `POST /leases` answers 409 `recently_evicted`, also with
`approved_victims`, and the plan says so. A running instance of a profile with a `placement_group` can still
be reused, and the plan names it (`reusable`). If only workloads of a higher priority are in the way, the
answer is `insufficient_memory` without a time, as waiting for the cooldown does not help. Two agents thus cannot go on stopping each other's model. The
time doubles with each eviction within an hour of the one before, up to 15 minutes. Instances that stop at the
same time count as one. To start it sooner, stop the other workload yourself. `eviction_cooldown_s` in
`[daemon]` changes the time, and `0.0` turns it off. The daemon forgets evictions when it restarts.

## Audit log and state

`ballast serve` writes one INFO line per decision to stderr, for example
`ballastd.audit event=workload.ready workload_id=vllm-3f2a spec=vllm owner=cli-me
charge=unified:40802189312 elapsed_s=174.8`. Events cover `lease.*`, `reservation.*`,
`eviction`, `workload.*`, `drain.*` and linked machines (`link.*`). `reservation.*` lines
also carry `attribution` and the pool's figures. Tokens are never logged.
`--no-audit-log` turns it off.

The daemon holds an exclusive lock in `state_dir`. Keep its `launch-context` file with the
database. Recovery uses the recorded driver and cgroup parent to find workloads interrupted
during launch, so drain leases before you change either.

## macOS

The daemon launches, measures and stops native workloads with `driver = "process"`, which
`ballast init --detect` sets. Apple Silicon is one pool shared by CPU and GPU. It differs
from Linux:

- **Containment** is a process group, not a cgroup. A stop sends SIGTERM, then SIGKILL after
  the grace period, and is reported only once no member is left.
- **A process that starts its own session or group** (`setsid`, `setpgid`) stays part of the workload.
  Every look at the workload lists all processes and records the members of the group and the
  descendants outside it, by PID and start time, next to the launch records, so also across a restart
  of the daemon. A stop
  signals them too, and the charge stays held while one of them runs. Two kinds are **not** tracked,
  measured or stopped: one that no look found before it left the group and lost all its parents up to
  the workload (also one started while the daemon was down), and one that `launchd` or another service
  starts on the workload's behalf.
- **Usage** is the resident memory of the workload's largest process, not the sum, because
  forked processes share pages. The rest of the charge stays held, as does Metal memory
  missing from resident memory. A workload of many processes is held close to its full
  charge.
- **Under memory pressure** macOS compresses or swaps the pages of an idle workload. They leave
  resident memory and are held again as not used yet, so headroom reads lower than it is, never higher.
- **While a workload starts** its full charge stays held, since files a model maps count in its
  resident memory and as available. Headroom dips during a start and comes back once it runs.
- **Availability** is the lowest of three estimates from `vm_stat` and the kernel, so keep a generous
  `floor_bytes`. `ballast init` proposes at least 2 GiB.
- **Orphans after a restart:** if a main process exits while the daemon is down and leaves
  children, macOS cannot prove the group is still the workload's. The daemon warns, never
  signals it, and holds the charge until the group is gone. Stop such processes yourself.
- **Reservations** are attributed to a process with everything it started. Counted is the resident memory
  that each process holds alone, so several reservations add up. Memory that processes share
  (a fork, a shared segment) and pages of mapped files stay held. So does what a process of another user holds, but for the largest one, and what a child keeps after
  its parent has ended.
- **A guard stops new work while macOS itself is short of memory** (`pressure_guard` in `GET /status`): the
  pressure level of the kernel, the segments of the memory compressor, swap (how much, how many files, how
  fast) and the free space of the volume that holds the swap files. It is on by default. It only gates work
  that asks ballastd for admission, never stops what runs, and never kills a program that did not ask
  ballastd. A figure that it needs and cannot read also stops new work. Every limit is an
  [Advanced setting](#advanced-settings).
- **A crash log** in `<state_dir>/telemetry` keeps the last figures through a kernel panic. It holds program
  names, no arguments, paths, users or addresses. See [Diagnose a Mac that crashed](how-to/diagnose-a-crash.md).
- No PSI, no `--cgroup`, no Docker workloads, no `demo` driver and no
  `calibrate`.
  (`ballast demo` itself works on macOS.)

`driver = "fake"` admits and tracks leases without launching anything. Verified on real
hardware: the launchd service and the `process` driver on a MacBook Pro (M2 Pro) with macOS
27.2.1. CI runs the test suite and `scripts/mac_smoke.sh` on GitHub's `macos-latest` (Apple Silicon)
with Python 3.12 and 3.14. Those are virtual machines: they do not test Metal memory of real models.

`scripts/mac_smoke.sh` checks an installation on a Mac in a temporary directory: command line, daemon,
a small real process, dashboard, tray and a clean end. `--pypi` tests the released package instead of
the checkout. It installs nothing for the system.

## Windows

The daemon runs natively with the `process` driver. It was verified on Windows 11 with an
AMD Radeon RX 9070 XT on standard Python, and so were the start, stop and return after a crash
of the Task Scheduler service, but not a restart of the PC. NVIDIA and Intel cards are tested in CI
against simulated Windows calls. Testing 0.6.3 on an RTX 3080 Laptop GPU exposed
[limitations in GPU reporting and admission](SETUP.md#windows-with-an-nvidia-card).
0.6.4 has fixes, which still have to be verified on that laptop.

- Every workload runs in its own Job Object, assigned before its first instruction. A stop
  sends Ctrl+Break, then ends the job with all descendants after the grace period.
- **Use a Python from python.org or uv, not the Microsoft Store's.** Windows creates the
  children of the Store's Python outside Job Objects, so they could not be contained.
  `ballast serve` refuses the `process` driver there and `ballast doctor` fails. Client
  commands and the `fake` driver work.
- Use such a Python for workloads too. A packaged program cannot be a workload itself. If a
  workload starts one, ballastd looks for it and puts it into the job. If Windows refuses, or
  the child or its parent ends before it can be identified, the daemon logs an error and
  keeps the workload counted as running, with its memory charged. That is stored, so a restart of
  ballastd changes nothing. After a restart of Windows ballastd releases it if it can prove the
  restart: the boot identity is another one, and Windows has been up for a shorter time than when the
  workload last changed. Otherwise only you can release it: end what is left
  yourself, stop ballastd, run `ballast state breaches DB --acknowledge WORKLOAD_ID` and start it
  again (`DB` is `ballastd.db` in `state_dir`; without `--acknowledge` it lists them). ballastd
  cannot prove by itself that nothing is left. A child that starts a process and ends between
  two sweeps is not noticed, nor one that escapes after the last sweep before the daemon ends.
- **Workloads end when the daemon exits**, also when it crashes.
- RAM comes from `GlobalMemoryStatusEx`. VRAM of AMD, NVIDIA and Intel cards comes from the
  registry and performance counters, in total and per process. For NVIDIA cards the driver's
  library adds what it reserves for itself, so free VRAM is never above what `nvidia-smi` shows.
  If the use of two cards cannot be told apart, nothing is admitted.
- `ballast init` names NVIDIA cards first, in the order of `nvidia-smi`. An integrated Intel GPU
  gets no VRAM pool, as its memory is RAM; `--include-integrated-gpus` makes one all the same.
- **The commit limit counts too.** Windows charges every allocation, VRAM included, against RAM
  plus page file, and a program fails when that is used up, however much RAM is free. Work starts
  only if the limit also has room for its whole charge in all pools. `GET /status` and
  `ballast status` show it as `commit`. If work is refused for it, a larger page file helps.
  While Windows does not tell the limit, new work is refused with `commit unobserved`.
  See [Advanced settings](#advanced-settings).
- Ctrl+Break and Ctrl+C stop `ballast serve` cleanly.
- Commands are argument lists, so `.bat` and `.cmd` files are refused. Name the real program.
- Workloads get a small set of Windows variables plus the profile's `env`, never the tokens.
- Not available: Docker workloads, the `demo` driver, `calibrate`, Unix sockets and the PSI
  guard.
- The daemon does not check who may write `state_dir`, `ballastd.toml` or its own program
  files. Keep them where no other account can write.
- Some tools give other accounts access to a whole user profile. Then the token file and
  `links_dir` are refused. Lock the configuration directory in PowerShell:

  ```powershell
  icacls "$HOME\.config\ballastd" /inheritance:r /grant:r "${env:USERDOMAIN}\${env:USERNAME}:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F"
  ```

  That protects this directory only, not the program files.

## Leases that end by themselves

A program that holds a lease can be killed, and then nobody releases it. So each lease has an end, unless somebody asks for
a standing one:

- `ttl_s` is a hard limit. `idle_ttl_s` counts from the last renewal (`ballast lease renew`, `POST /leases/{id}/renew`).
- What the request leaves out comes from the profile. If neither of them names a timer, the daemon sets `idle_ttl_s` to
  `lease_idle_ttl_s` plus the longest time that the start may take (`acquire_timeout_s` of `GET /profiles`), because nobody can
  renew a lease before the start is done. The answer shows the sum.
- `ballast run` renews by itself, at least every 10 seconds. After a `kill -9` its workload stops once that time is over.
- **A standing lease** has no end: pass `"never"` (`--ttl never` or `--idle-ttl never`). `ballast lease acquire` without a timer and **Start** in the
  dashboard ask for one, unless the profile names a timer: nobody renews what they start.
- `lease_idle_ttl_s = 0` turns the default off. Leases that exist already keep the timers that they have.

## Advanced settings

What most people never need to change. `commit_guard` and `commit_floor_bytes` act on the commit limit, which only Windows has;
on Linux and macOS they do nothing. All others work everywhere.

| Setting | Default | Range | Meaning |
| --- | --- | --- | --- |
| `commit_guard` | on | on or off | Windows charges all memory, VRAM too, against RAM plus page files. When on, work starts only if that limit has room for it. |
| `commit_floor_bytes` | 1 GiB | 0 to 1 TiB | How much of the commit limit admissions never use. |
| `sweep_interval_s` | 2 s | 0.001 s to 3600 s | The daemon looks at free memory this often. The same setting as `[daemon] sweep_interval_s`. |
| `probe_timeout_s` | 30 s | 1 s to 600 s | A look that takes longer has failed: nothing new is admitted until one succeeds. A GPU driver that hangs then holds nobody up. |
| `shutdown_timeout_s` | 120 s | 1 s to 3600 s | How long a daemon that stops waits for starts and stops that are under way. What is left then is settled at the next start. |
| `lease_idle_ttl_s` | 900 s | 0 s to 604800 s | A lease for which neither the request nor the profile names a timer ends this long after its last renewal, on top of the time that its start may take. 0 turns it off. 'never' in the request asks for a standing lease. See [Leases that end by themselves](#leases-that-end-by-themselves). |
| `headroom_per_worker_mib` | 1024 MiB | 16 to 1048576 MiB | How much memory `ballast headroom` counts for each further worker. Advice only: no admission changes. |
| `headroom_reserve_mib` | 1024 MiB | 0 to 1048576 MiB | How much `ballast headroom` leaves free on top of the safety floor. Advice only: no admission changes. |
| `headroom_max_recommended_slots` | 16 | 1 to 1024 | `ballast headroom` never recommends more workers than this in total. Advice only: no admission changes. |
| `headroom_swapout_mib_per_s` | 32 MiB/s | 0 to 1048576 MiB/s | `ballast headroom` recommends no more workers while the system writes this much to swap each second. 0 turns the check off. Advice only: no admission changes. |
| `bench_probes` | on | on or off | Whether a benchmark times how long this machine's memory takes to read. |
| `bench_daemon` | on | on or off | Whether a benchmark starts a daemon of its own, with the fake driver, and times it. |
| `bench_samples` | 30 | 5 to 1000 | How often a benchmark reads the memory of this machine. |
| `bench_sample_pause_s` | 0.1 s | 0 s to 10 s | How long it waits between two of them. |
| `bench_requests` | 40 | 5 to 1000 | How often it sends each request to the private daemon. |
| `bench_cycles` | 20 | 1 to 500 | How many of each it makes and releases in the private daemon. |
| `bench_starts` | 3 | 1 to 20 | How often it starts the private daemon. |
| `bench_time_limit_s` | 120 s | 5 s to 600 s | A benchmark that takes longer is cut short, and keeps what it has. |
| `bench_min_free_bytes` | 1 GiB | 0 to 1 TiB | With less free memory than this, a benchmark starts no private daemon. |
| `bench_output_dir` | empty | absolute path, `~/...` or empty | Where raw data and results go. Empty: the data folder of the user. Never in a checkout of ballastd. |
| `tune_min_samples` | 10 | 5 to 1000 | Fewer than this, and tune makes no proposal from them. |
| `tune_max_age_days` | 30 | 1 to 3650 | Tune refuses a benchmark that is older than this many days. |
| `tune_sweep_percent` | 2% | 0.1% to 50% | Tune proposes an interval at which the looks take no more than this share of the time. |
| `tune_sweep_max_s` | 5 s | 1 s to 60 s | Tune never proposes a longer interval than this between two looks. |
| `tune_min_change_percent` | 20% | 0% to 100% | Tune leaves a value alone if it would grow by less than this share. |
| `tune_swing_factor` | 2 | 1 to 10 | Tune leaves this many times as much free as the free memory moved during the benchmark. |
| `tune_spare_bytes` | 256 MiB | 0 to 1 TiB | How much it leaves free on top of that. |
| `tune_floor_max_percent` | 25% | 1% to 50% | Tune never proposes to leave a larger share of a pool or of the commit limit free. |
| `queue_policy` | `first_fit` | see [Queue order](#queue-order) | Who goes first when several requests wait |
| `queue_ageing_s` | 30 | 0 to 86400 | Whoever waited this long goes ahead of all that waited less. 0 turns it off |
| `queue_backfill` | off | on or off | Work that fits may pass work ahead of it that does not fit |

Change them with `ballast advanced set commit_floor_bytes=2GiB`, over MCP (`set_advanced_settings`), with
`POST /settings/advanced`, or in the file:

```toml
[advanced]
commit_guard = true
commit_floor_bytes = 2147483648
sweep_interval_s = 3.0
queue_policy = "priority"
queue_ageing_s = 30.0
queue_backfill = false
```

A change is kept in `advanced.json` in the state directory and counts more than the file. It applies at once; a new
`sweep_interval_s` counts from the next look on. `sweep_interval_s` can also be set as `[daemon] sweep_interval_s`; two different values are refused.
`ballast advanced show` says where each value comes from, and `ballast advanced reset` goes back to the file or the default.

`macos_*`, `heavy_*` and `telemetry_*` set the limits of the macOS guard, the opt-in caps for programs that ballastd
did not start, and the crash log. All of them, with defaults and ranges:
[Advanced settings reference](reference/advanced-settings.md#macos-guard-other-programs-and-the-crash-log).

### Queue order

A request with `wait_s` (`--wait`) stays in a queue until there is room. That goes for `POST /reservations` and
`POST /leases`, `ballast reserve`, `ballast run` and `ballast lease acquire`, and the MCP tools `reserve_memory` and
`acquire_lease`. `queue_policy` says who goes first:

| Policy | Who goes first | What it looks at |
| --- | --- | --- |
| `first_fit` | Nobody in particular: whoever fits first. The default, and how ballastd always worked | Nothing |
| `fifo` | Whoever waits longest | The time of arrival |
| `priority` | The highest priority | `priority` of the profile in `[policies]`; `queue_priority` (`--priority`) of a reservation |
| `shortest` | The shortest estimated time | `estimate_s` (`--estimate`). Without one it goes last |
| `fair_share` | The owner that holds the least memory, then the one that was served longest ago | The thread in `identity`, else `owner` |
| `deadline` | Whoever gives up soonest | `wait_s`. Without one it goes last |

`wait_s` is one deadline for everything: room, and an end of the memory pressure that the guard of the host (PSI on Linux,
`pressure_guard` on macOS) sees. If that lasts longer, or the guard still cannot read its figures then, the request fails with
`memory_thrashing` (503), as it does at once without `wait_s`. When the pressure ends, the requests that wait go on one by one,
and each is checked again for pressure and room. Pressure that passes only after the deadline is too late, and so is a guard that
answers only then, also the first time, or an eviction that takes longer. Give `wait_s` enough time for that. A workload that got its
memory in time may still start later, if there is no pressure then. If the guard does not answer at all, a request without
`wait_s` fails the same way after 30 seconds. `GET /status` then says after 5 seconds that the pressure cannot be read.

Equals go by the time of arrival. Under every policy but `first_fit`:

- A request waits for those ahead of it that need the same pool, even if it would fit now. `queue_backfill` lets it pass those
  that do not fit.
- Whoever has waited for `queue_ageing_s` goes first, and is not passed. So nobody waits for ever.
- A request without `wait_s` that is not first is refused at once with `queue_ahead` (409).

The order never changes what fits or what may be evicted. `queue_priority` says nothing about evictions: a reservation keeps
priority 0 there. A request that has begun to evict keeps its turn.

`ballast queue` shows who waits, the next one first; so does `queue` in `GET /status`, which is there only while somebody waits or a
policy other than the default is chosen.

**Linked machines.** Every daemon orders its own queue, and a request that came over a link stands in it like any other.
`ballast queue --fleet` (`GET /fleet/queue`) shows the queues of all linked machines in one order, by the policy of this one.
`POST /placement` prefers a machine where fewer requests are ahead (`queued`).

`bcoord` follows the policy of ballastd unless its own `queue.policy` names another. How to choose one:
[Order waiting work](QUEUE.md). Why it is built this way: [decision 0019](decisions/0019-queue-policies.md).

## Benchmark and tuning

```sh
ballast bench                      # measure this machine; touches no workload
ballast tune                       # what follows from the newest result; changes nothing
ballast tune --apply               # ask the daemon to apply that
ballast advanced reset sweep_interval_s   # undo: back to the file or the default
```

`bench` prints median, 95th percentile, highest value and count in milliseconds for each thing it timed, and the range of free
memory in each pool. `tune` prints each change with its reason, what it keeps and why, and the safety floors you can raise by hand.

**What is measured.** The sweep of a daemon on this system, with the real probes and no workloads, so the time is a lower bound
that grows with workloads. Then a private daemon with the `fake` driver: how long it takes to start, to answer requests, to admit
and release, and to reserve. These show ballastd's own cost, not that of starting a program or the speed of a model. `bench` takes
its settings from the daemon on this machine if there is one, and its pools from your `ballastd.toml`, else it detects them.
`--config` names another file, `--set NAME=VALUE` changes a `bench_*` or `tune_*` setting for one run, and `--url` of another
machine is ignored: `bench` always measures where you run it. It exits 1 if a part failed or was cut short.

**Safety.** It allocates no memory to test with, starts no workload, and asks the daemon in use only for its settings and safety floors. The private
daemon listens on loopback with a random token, and ends when the benchmark does, also when that is killed. With less free memory than
`bench_min_free_bytes` none is started.

**Where data goes.** Each run has a folder `<output>/<run_id>/` with `raw.jsonl`, `result.json` and `daemon.log`. The default
output folder is `%LOCALAPPDATA%\ballastd\bench` (Windows), `~/Library/Application Support/ballastd/bench` (macOS) or
`$XDG_DATA_HOME/ballastd/bench` (Linux, default `~/.local/share`); `bench_output_dir` names another one. Whoever may read the settings sees
that folder, with your home as `~`. A folder in a checkout of
ballastd and a `\\host\share` path are refused. ballastd never overwrites or deletes a run. `raw.jsonl` and `result.json` name
neither the machine nor its user; `daemon.log` is error output as it is, so read it before you share it.

**Apply and undo.** A proposal only asks for more care: a longer interval between sweeps and, on Windows, more free commit. Safety
floors stay advice: you change them in `ballastd.toml` and restart the daemon. `tune` without a result runs a benchmark first;
`tune --apply` does not. `--apply` makes a new plan from the daemon's settings and results and applies it, so run `tune` first to
see it. It cannot be used with `--result`, `--set` or `--config`. A result older than `tune_max_age_days`, or from another class of
machine, is refused. `advanced reset` goes back to the file or the default; to restore a value you had saved, set it again.

**Over HTTP and MCP.** `POST /bench` (MCP `run_benchmark`, mutate) measures the daemon's machine, one run at a time, with the
daemon's pools. `POST /tune/plan` (`plan_tuning`, read, `run_id` optional) returns `plan_id` and the changes; `POST /tune/apply`
(`apply_tuning`, mutate, `run_id` and `plan_id`) applies exactly that plan, or answers `tuning_changed`. None of them crosses a
link. Why: [decision record](decisions/0018-bench-and-tune.md).

## Web GUI

Open `http://127.0.0.1:7433/ui` (or the daemon's address plus `/ui`). The page is static and
part of the package: it loads nothing from other hosts, and refreshes every 3 seconds while
its tab is visible.

- The header names the daemon and its total capacity. Set `display_name = "studio"` under
  `[daemon]` to override the hostname. Anyone with status access can see it.
- **Top:** headroom of all pools, running workloads, health, and tokens per second if a
  server reports them.
- **Memory pools:** free memory, what takes the rest, and how that went since you opened the
  page (up to 5 minutes, kept in the page only).
- **Workloads:** a card each, with state, share of the pool and controls. **Who uses what**
  draws owners, workloads, pools and dependencies.
- **Memory guard, live:** how tight the memory of this computer is, with RAM, swap, the disk that swap
  grows on, and what the system adds: compressor segments (macOS), memory stalls (Linux), commit
  charge (Windows). Compressor segments, swap files and the heaviest programs come from the recorder
  log, so they show only while something writes it. Programs are listed by name only. What this system does not have is
  named as such, and what could not be read is never shown as 0.
- **Flight recorder:** what happened before the last stop. It reads the recorder log in
  `<state_dir>/telemetry`, also that of earlier boots, and marks pressure, refused work and
  throttling on one timeline, with a table of the events. Without a log it says so.
- **Memory guard settings:** every setting of `[advanced]`, with its range and where its value comes
  from. A change applies at once, as with `ballast advanced`.
- **Details:** click a card (or press Enter). A drawer shows reserved, current and highest
  memory, use, owner, run time, events, dependencies, command and server figures. History is
  kept in memory (half an hour, 32 events) and starts again when ballastd restarts. What looks
  like a secret in a command is shown as `[hidden]`.
- **Live figures** are real or absent. Host CPU and network are shown on Linux. A workload
  shows what its model server reports, if you say where:

  ```toml
  [[workloads]]
  name = "vllm"
  description = "Chat model for the coding agent"   # optional: shown on its card
  depends_on = ["embeddings"]       # optional: a line in the graph, and a warning
  [workloads.metrics]
  kind = "vllm"                     # tokens/s, requests, KV cache; or "ollama": loaded models
  url = "http://127.0.0.1:8000"     # loopback only, without /metrics
  ```

  If the server wants a key on `/metrics`, add `api_key_env = "VLLM_API_KEY"`, a variable in
  the daemon's environment. It is sent to that address only. Do not put it into
  `ballastd.env`, which may hold only ballastd's tokens: with systemd, add a second
  `EnvironmentFile=` with `systemctl --user edit ballastd`. `depends_on` is information only.
- **From another machine** it works at the daemon's address if tokens are set. Behind a
  reverse proxy that changes the `Host` header, add the address in your browser:

  ```toml
  [api]
  allowed_origins = ["https://ballast.example"]
  ```
- **Tokens.** Without tokens the page works at once. With them it asks for one and keeps it in
  `sessionStorage`, so it is forgotten when you close the tab or press **Clear Token**. A read
  token shows everything, with controls off. Click **Read only** or use **Settings > Unlock
  full control**: open the dashboard from the tray, or paste a control token there.
- **Signing in from the tray.** "Open dashboard" opens the page with a one-time sign-in ID.
  The page shows a six-digit number and the tray shows the same one. Confirm in the tray. The
  browser then has the tray's rights for up to 12 hours, or until the daemon restarts. The ID
  is not a secret; no token goes into the address. It needs a tray that has a token.
- **Pairing a phone.** **Settings > Pair phone** shows a QR code for two minutes. Scan it: the phone shows a six-digit number
  and the tray of the computer that runs ballastd asks for it. Choose **View only** or **Full control** first; a read-only page
  can only give the first. The phone is signed in for up to 12 hours. It needs a daemon that listens on an address of your Tailscale or home
  network (`host` in `[api]`, with tokens); one on loopback says so and shows no code. `POST /phone-pairing` with
  `{"access": "read"}` makes a code, at most 20 a minute.
- **Start workload** plans first and lists what would have to stop. Only those can be stopped
  (`approved_victims`): if others are needed by then, the daemon refuses and the page asks
  again. The lease is held by `web-ui`.
- An action belongs to the token it was started with. A request already sent still completes.
- **Stop (graceful)** releases the lease for its holder. **Evict (free memory now)** stops it
  as the operator, whoever holds it, even with `evictable = false`. Both ask first, as do
  **Release** and **Drain**.
- **About & settings** has the version, build, links, refresh setting and Machines.
- **Admission bound** is `admissible_bytes` and **Reservation debt (held)** is
  `reservation_debt_bytes`; see [Headroom telemetry](#headroom-telemetry). Free memory is
  rounded down.

## Idle workloads

`ballast optimise` frees the memory of workloads that nobody uses. It shows a plan and asks:

```text
$ ballast optimise
evict chat-3f2a (held by team-a, idle for 47 min): frees 20.00GiB of unified
keep  code-91bc: in use
keep  tts-07de: not known to be idle: its server reports no requests and tokens
Evict these now? [y/N]:
```

`--dry-run` only shows the plan, `--yes` does not ask. Right before a workload is stopped its
server is asked again, and one that was used since the plan is skipped.

An idle workload is offered even if somebody holds its lease. Two kinds stay:

- **Recently active:** used at least 3 times within the last hour.
- **Pinned** with `reclaim_idle = false`. It may still be evicted to make room for another
  workload; `evictable = false` prevents both.

`optimise_policy = "off"` in `[daemon]` turns Optimise off.

```toml
[policies.chat]
reclaim_idle = false                # pinned: never offered. Default: true
idle_after_s = 1800                 # default: `idle_after_s` in [daemon], 900 seconds
recent_uses = 3                     # this many uses ...
recent_within_s = 3600              # ... within this time: recently active. 0 uses: never

[[workloads]]
name = "chat"
# ... charges, launch and so on
[workloads.metrics]                 # right below its workload; without it, its use is not known
kind = "vllm"
url = "http://127.0.0.1:8000"
```

The local dashboard's **Auto Optimise** control works even with the browser closed.
It starts **Off** after each daemon restart. With control access, select **Balanced**
to act after 45 seconds below 10% room for new work, or **Aggressive** after 15 seconds
below 20%. The percentage is of pool capacity, after outstanding promises and the
safety floor. Both respect the same idle time, recent use and pins as manual Optimise.
An active lease alone does not protect a workload. A stop cannot be undone by selecting Off.

The daemon chooses one idle workload that helps the affected pool, preferring the smallest
sufficient release. It checks activity and pressure again, verifies release and waits at
least two minutes before the next stop. A failed or stale sweep, a start or an unverified stop
prevents reclamation. No eligible workload means the target may stay unmet.
`POST /optimise/auto` accepts `{"mode":"balanced"}`, `"aggressive"` or `"off"` as the mode.
`GET /status` includes `auto_optimise` and the latest ten outcomes in `auto_history`.

All these figures are settings. Change them in the dashboard under **Advanced** below the control,
with `ballast auto set NAME=VALUE`, over MCP (`set_auto_optimise_settings`), or in the file:

```toml
[auto_optimise]
balanced_room_percent = 10
cooldown_s = 120
```

| Setting | Default | Range | Meaning |
| --- | --- | --- | --- |
| `balanced_room_percent`, `aggressive_room_percent` | 10, 20 | 1 to 50 | Acts below this room for new work |
| `balanced_pressure_s`, `aggressive_pressure_s` | 45, 15 | 5 to 3600 | The room has to stay that low for this long |
| `cooldown_s` | 120 | 10 to 86400 | Pause after stopping something |
| `stops_per_pass` | 1 | 1 to 10 | Stops before that pause. Each needs a verified release and a new measurement |
| `plan_lifetime_s` | 300 | 30 to 3600 | How long a plan of the Optimise button can be confirmed |
| `answer_timeout_s` | 1.5 | 0.2 to 10 | How long a model server may take to report its use |

A change from the dashboard, the command line or MCP applies at once, is kept in `auto-optimise.json` in the state
directory, and counts more than the file. `ballast auto show` says where each value comes from, and `ballast auto reset`
goes back to the file or the default. A value outside its range is refused with the range. `ballast auto mode
off|balanced|aggressive` is the control itself, which no restart keeps.

The dashboard shows measured usage, the largest sampled usage in each pool since
monitoring began and what the ledger still holds. A sampled peak can miss short
spikes: a sweep comes every 2 seconds. While a vLLM server with `[workloads.metrics]` has
requests, its `/metrics` and its own memory are read every 250 ms instead, on Linux with an
NVIDIA GPU. Admission uses full sweeps only.
A vLLM launch can independently require a fraction of total device memory to be free
at startup (`--gpu-memory-utilization`). The configured fraction and KV cache size
are settings. Neither should be added to measured usage. Check a cold start and
representative peak traffic with `ballast calibrate --cgroup PATH` before changing charges.

**The KV cache.** vLLM takes its whole cache at the start. ballastd keeps the highest use it read for each profile, also
over restarts. After 24 hours of readings, 100 of them with a request, Optimise suggests a smaller size if at least 1 GiB can be
saved: twice the highest use, at least one and a quarter conversations of full length, and at least the blocks that some
models need for `--max-num-seqs` requests (256 unless the command sets it). This needs
`--kv-cache-memory-bytes` in the command. Readings are samples, so a short peak can be missed. Nothing is changed for you.

The figures belong to one launch configuration, so another one starts from nothing:

- Of a `vllm` command everything counts but what is known to change neither memory nor context: addresses and ports, the
  served name, API keys and tokens, TLS and logging. An option that ballastd does not know makes another configuration.
  The environment, the working directory, the container image and the options of `docker run` count by the same rule.
- An option that would not count does if more than one argument follows it, as with several served names, since the next
  one may be the model. `--served-model-name=NAME` avoids that for a single name.
- Equal spellings of the common options are equal: `--max-model-len 4096` and `--max_model_len=4K`, or the same options in
  another order. All others count as written, in their order. An option left out is not the same as its default written out.
- This needs `vllm serve`, `python -m vllm.entrypoints...` or options right after a vLLM image, at most after
  `env NAME=VALUE`. Of any other command, such as a script around vLLM, everything counts, also the port.
- The path of `vllm` or of the Python interpreter counts, as each may have a vLLM of its own.
- Not seen: a new vLLM version under the same command or image name, and a change inside a file, such as that of `--config`
  or a script.
- Up to 8 configurations per profile are kept, so going back to one finds its figures.
- Figures from before this was introduced are dropped, as their options are not known. A workload that was running during
  the upgrade is watched again from its next start.

The largest sampled memory in the dashboard is another figure: it is kept in memory only, for one run of a workload. No
measurement ever changes a declared charge.

**A failed start.** The last output of a container is kept in `failed-starts/<profile>.log` of the state directory. Only you
can read it, as it may hold secrets.

**The start.** `ballast plan` and the dashboard warn if less memory will be free than `--gpu-memory-utilization` asks for. `ballast lease acquire` and `ballast run` print the same warning before they start it.
If a vLLM command leaves the option out, the warning uses vLLM's default of 92%.

Only vLLM reports enough to prove that nothing runs. Ollama and all others are "not known"
and stay. Check that `url` is this workload's own server. More:
[decision record](decisions/0004-optimise.md).

## Linked machines

Setup is in [SETUP.md](SETUP.md#8-link-your-machines). Design: decision records
[0008](decisions/0008-linked-environments.md) and [0010](decisions/0010-two-way-links.md).

- Needs the extra `ballastd[links]` on both machines.
- A link has one direction. `ballast link share-back` adds the way back without a second
  invitation; see [two-way links](#two-way-links-and-introductions).
- Keys and grants are in `links_dir`, by default `links` next to `ballastd.toml`, readable by
  you only. `links = false` under `[api]` turns linking off. The demo links only to machines that it makes up.
- The link listener is the one listener that may leave loopback without tokens: mutual TLS
  takes their place. It hears an unapproved client only while an invitation is open or an
  introduction is approved.
- A linked dashboard can do only a fixed list of operations. What it may do is the lesser of
  its own token and the grant on the target, which is checked on every request. No ballastd
  token goes to another machine, and a link does not reach further than one machine.
- Revoking applies to every later request. A change already begun runs to its end.
- If a reply to a change is lost, the dashboard says the outcome is unknown and does not try
  again.
- A dashboard says how each linked machine is doing: online, reconnecting (it answered within
  the last 5 minutes), offline, waiting for approval or not asked yet, and why.
- **Where should it run?** Give the same `placement_group` to profiles that do the same job on
  different machines. Before a start, the dashboard compares them: a copy already running,
  what would have to stop, and how much memory stays free. It recommends one, and you choose
  and confirm. Nothing is moved or placed automatically.

  ```toml
  [[workloads]]
  name = "chat"
  placement_group = "chat-8b"
  # placement_targets = ["<fingerprint>"]   # optional: only these other machines. [] = never elsewhere
  ```

### Two-way links and introductions

| Command | What it does |
| --- | --- |
| `ballast link share-back FP [--control] [--address HOST]` | Lets the machine `FP`, which this one sees, see this one too. `--address` is needed if nothing listens here yet |
| `ballast link introduce A B` | Suggests to two machines, both linked both ways with full control, that they link with each other |
| `ballast link proposals` | Shows what other machines suggest here |
| `ballast link accept ID [--control]` | Approves a suggestion |
| `ballast link unlink FP` | Ends a link with a machine in both directions and tells it |

- **The way back.** The offer goes over the link that exists, so no code is needed. A machine
  that may change the other one is accepted at once. An offer from a dashboard that may only
  view waits until somebody there accepts it. Accepting lets nobody in: it only says where the
  offering machine is.
- **Introductions** trust nothing by themselves. Each of the two machines shows the other's
  name and fingerprint, and links only after somebody there has approved it and chosen what the
  other may do. A suggestion lasts 24 hours. The code it carries works once, and only for the
  machine whose key was named: who introduces cannot use it. A machine holds at most 16
  suggestions, 8 from one introducer.
- **Saying yes needs a token** on the machine where it lets somebody in (share back, accept,
  introduce), as for an invitation. The command line needs the user's own files instead.
- **Unlinking** takes effect here at once. If the other machine cannot be told, it has lost its
  access all the same, and its dashboard says so.

### Several addresses

A machine names the addresses at which it can be reached when it offers or accepts the way
back. ballastd keeps at most 8, uses the one that answered last, and tries the others only if
that one does not answer and nothing was sent yet. So a change is never delivered twice. The
others are checked at most once a minute while a dashboard is open. Each is labelled
Tailscale, local network, direct or this computer, from the address alone.

### Preferences and suggestions

A dashboard can mark each machine **prefer**, **normal**, **less often** or **manual only**.
This stays on that machine. A recommendation ranks a running copy first, then the fewest
stops, then the preference, then the most memory left. A manual-only machine is never
recommended, but you can still choose it.

`GET /fleet/suggestions` (read scope) lists at most 8 things worth doing across the machines:
move a workload away from a machine that is short of memory, stop idle ones, correct a
profile's size, repair a link, or share back. It only reads; nothing is done until you do it.

## Memory accounting

### How usage is measured

This table is for Linux. See [macOS](#macos) and [Windows](#windows) for theirs.

| Memory | Source |
| --- | --- |
| Host memory of a workload | Its cgroup's working set, `max(0, memory.current - inactive_file - active_file)`, as `MemAvailable` counts file cache as available. Shared memory (`shmem`, `/dev/shm`, CUDA IPC) counts as used. If `memory.stat` cannot be read, the use is unknown, and the workload keeps owing its full charge |
| GPU memory on unified-memory NVIDIA GPUs (GB10) | NVML's per-process figure for every process in the workload's cgroup, added to the working set. `cudaMalloc` takes system RAM there but charges it to no cgroup |
| VRAM of discrete NVIDIA GPUs | NVML's per-process figure, in the GPU's own pool |
| VRAM of AMD GPUs | DRM fdinfo (`/proc/<pid>/fdinfo`, Linux 5.19 or later) of every process in the cgroup. Each DRM client counts once. `amd-smi process --json` is the fallback |
| GTT of AMD GPUs | The same sources, in the host pool. GTT may include pinned memory the cgroup is already charged for, so the larger of GTT and working set counts, never their sum |
| Swap (Linux) | `memory.swap.current` of the cgroup, without pages that are in memory as well. It is shown as part of the workload's usage (`memory.swapped_bytes`), but the ledger does not credit it: the memory comes back as soon as it is used, so its room stays owed |

Docker containers and native processes are measured the same way. The NVIDIA library is loaded once
and stays open, so a driver module cannot be unloaded while the daemon runs. If it cannot be
used, `nvidia-smi` is asked instead. What cannot be measured is
never assumed to be free: if NVML is missing or reports `[N/A]` on a unified-memory host, the
daemon warns and keeps that part of the charge held. On a discrete NVIDIA GPU the sweep fails
instead.

### AMD GPUs

> **Not yet verified on hardware.** Per-process attribution on Linux AMD GPUs (DRM fdinfo and
> the `amd-smi` fallback) is tested only with unit tests and synthetic fixtures. It still
> awaits a real Linux AMD host
> ([checklist](verify-ballastd.md#8-amd-gpus-pending-hardware-verification)).

AMD memory that cannot be measured never fails a sweep. The daemon warns and that part of the
charge stays held:

- Reading fdinfo needs ptrace access, usually the same user. Containers running as root are
  typically unreadable to a user-level daemon.
- `amd-smi` runs as the daemon's user, so it often cannot read them either. It also adds up
  duplicated descriptors. Its figures are capped at what the card has in use beyond what
  fdinfo accounts for, and within one workload only the largest counts. If it is missing,
  fails, takes over 3 s or does not know the processes, it is not tried again for 60 s.
- Buffers shared between DRM clients are not credited on kernels that report them
  (`drm-shared-vram`). Figures that add up to more than the card has in use are dropped.

A sweep cannot read everything at one instant. GPU memory on a unified-memory host therefore
counts only as far as a process held it both before and after host memory was read, and
available memory is the lower of a reading before and one after.

*Active* page cache counts as used. A workload that rereads its model files may look larger
than its own memory. That can only lower headroom.

`ballast calibrate --cgroup PATH` (Linux) samples the same figure and recommends a charge from
its peak. Run it under the workload's heaviest load. AMD VRAM and GTT are not part of its
recommendation.

### Headroom telemetry

Each pool in `GET /status` and `ballast status --json` reports:

| Field | Meaning |
| --- | --- |
| `capacity_bytes` | Physical size of the pool |
| `observed_available_bytes` | Free memory at the last sweep |
| `debt_bytes` | What running workloads were charged but do not use yet |
| `observed_headroom_bytes` | `observed_available + release_credit - debt`: what is left before reservations. Telemetry only |
| `reserved_bytes` | Nominal size of all active reservations |
| `reservation_debt_bytes` | The part of `reserved_bytes` still held |
| `unattributed_reserved_bytes` | The part of `reserved_bytes` whose use cannot be measured |
| `headroom_bytes` | `observed_headroom - reservation_debt`: what every admission decision uses |
| `admissible_bytes` | `headroom - floor`: the largest new charge that fits without eviction |
| `swap` | On Linux with swap and on macOS (0 of 0 until it makes a swap file), for the pool of the host's memory: total and used bytes, and how fast it moves in and out |

`psi` in `GET /status` has the share of time that programs waited for memory, and the limits
(`some_limit`, `full_limit`) at which new starts stop. The dashboard shows both, and warns from a
fifth of a limit on. On macOS, which has no PSI, `enabled` says whether its own guard is on, and `level` (`normal`, `warning`
or `critical`) and `available_percent` have what the kernel says.

`GET /status` also reports `last_sweep_at`, `last_sweep_age_s`, `last_sweep_error` and
`sweep_stale`. When the last sweep failed or is too old, `ballast status` prints
`SWEEP FAILING` or `SWEEP STALE`; the figures are then those of the last good sweep.

### Reservations and headroom

An attributed reservation holds `max(0, reserved - usage)`, measured on every sweep. For
`--pid`, usage is the process's proportional share of its anonymous memory (`Pss_Anon`) plus
its GPU memory. On macOS it is the private memory of the process and its descendants. When a 12 GiB reservation's job has allocated 10 GiB, 2 GiB stay held.

An unattributed reservation is held in full, so memory its job allocates is counted twice.
This is deliberate: assuming the job had finished allocating could admit work that runs the
machine out of memory. `ballast status` then adds `observed_headroom=` and a note.

A target can be named once and must not overlap a workload or another reservation. If an
overlap appears later, or the target cannot be read, the reservation is held in full. A target
is one particular cgroup (by inode) or process (by start time).

## Development

Python 3.11 or later.

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

.venv/bin/pytest                 # unit, property and real-daemon end-to-end tests
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy                   # strict
python3 scripts/check_release_package.py   # build, inspect and test-install (needs uv)
```

Set `HYPOTHESIS_PROFILE=ci` for a longer property-test run. The source layout is in
[AGENTS.md](../AGENTS.md#layout-srcballastd).
