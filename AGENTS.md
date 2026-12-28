# AGENTS.md

ballastd: single-host daemon that admits, leases, evicts and verifies release
of memory-heavy local AI workloads across unified (UMA) and split (VRAM + RAM)
memory pools. CLI: `ballast`. Python ≥ 3.11, Apache-2.0.

## Commands

```sh
.venv/bin/pytest -q                  # all tests, incl. real-daemon E2E (tests/test_e2e_daemon.py); CI is the gate for it
.venv/bin/pytest -q -m hardware      # only on a DGX Spark: reads the real GB10, left out otherwise
python3 scripts/fuzz_harness.py [--target config|cli|mcp|scheduler|guard] [--seed N] [--max-examples N]   # property and fuzz tests; run it with the Python of .venv
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy src tests             # strict
python3 scripts/check_hygiene.py     # tracked-file OSS hygiene scan
python3 scripts/check_benchmarks.py  # docs/benchmarks: summaries only, no raw data or names; --data DIR --this-machine before a push
python3 scripts/check_release_package.py   # build wheel + sdist, inspect, install in a clean venv; never uploads. --dist DIR checks built files, --tag TAG a release (RELEASING.md)
python3 scripts/desktop_smoke.py [--wheel FILE]   # clean install with the extras, tray from its shortcut; --first-run only in CI
scripts/mac_smoke.sh [--wheel FILE|--pypi [VERSION]] [--python PATH]   # installs into a temporary directory and checks it on a real Mac
ballast serve --config ballastd.toml [--demo|--fake] [--port N] [--uds PATH] [--env-file F]
ballast status|plan W|run W -- CMD…|init --detect|doctor|calibrate|config check F|state check DB|state breaches DB [--acknowledge WORKLOAD_ID]
ballast reserve SIZE [--pool P] [--ttl S] [--renew-every S] [--label L] [--no-evict] [--cgroup P | --pid N] [--no-scope] [--wait S] [--priority N] [--estimate S] [--thread ID] [--run-id ID] [--job-id ID] [-- CMD…]
ballast ownership show|set NAME=VALUE…|reset [NAME…|--all]   # how a reservation says who it is for
ballast headroom [--per-worker-mib N] [--reserve-mib N] [--max-recommended-slots N] [--json]   # how many more workers fit now; advice only
ballast reservations|drain [--close]
ballast lease acquire W [--owner O] [--ttl S|never] [--idle-ttl S|never] [--wait S] [--estimate S]   # standing lease, waits for readiness
ballast lease renew|release LEASE_ID [--owner O]  ·  ballast lease list   # owner default: cli-<user>
ballast mcp --transport stdio|streamable-http
ballast mcp config --client claude-code|codex|cursor|generic [--transport stdio|streamable-http]
ballast optimise [--dry-run] [--yes]   # plan, ask, evict idle workloads
ballast auto show|set NAME=VALUE…|reset NAME…|--all|mode off|balanced|aggressive   # Auto Optimise and its settings
ballast advanced show|set NAME=VALUE…|reset NAME…|--all   # order of the queue, sweep interval, commit guard of Windows, bench_* and tune_*
ballast bench [--config F] [--set NAME=VALUE]   # time the probes and a private fake-driver daemon
ballast tune [--run ID|--result PATH] [--apply]   # propose settings from a benchmark; --apply asks the daemon
ballast queue [--fleet]   # who waits, the next one first
ballast demo [--port N]   # three linked made-up machines for recordings (docs/DEMO.md)
ballast tray [--interval S]  ·  ballast tray autostart enable|disable|status  ·  ballast tray shortcut install|remove|status   # needs ballastd[tray]
ballast service install|start|stop|uninstall|status|print [--scope user|system] [--platform auto|systemd|launchd|taskscheduler] [--dry-run]
ballast service install --create-tokens   # first makes ballastd.env with random tokens, unless it is there
ballast link [--directory D] listen HOST PORT|invite [--address A]|pending|approve FP [--control]|revoke FP|list   # on the target
ballast link connect HOST PORT --name N --fingerprint FP|disconnect FP   # on the dashboard's machine; needs ballastd[links]
ballast link share-back FP [--control] [--address HOST]|unlink FP|introduce A B|proposals|accept ID [--control]
ballast service uninstall --drain [--force]   # POST /drain first; fails closed unless --force; not on Windows
```

`ballastd` is an alias entry point for `ballast`.

All must pass with zero warnings before committing. Verification runbook:
`docs/verify-ballastd.md`.

## Layout (`src/ballastd/`)

| Path | Role |
| --- | --- |
| `ledger.py`, `lease.py`, `lifecycle.py`, `topology.py` | Pure core: headroom equation, gates, leases, state machine (mirrors `formal/BallastdLedger.tla`) |
| `headroom.py` | How many more workers fit: limiting factor and scale action (pure; advice for `GET /headroom`, never a gate) |
| `store/` | Fail-closed SQLite WAL store + forward-only migrations |
| `orchestrator/` | Async engine (admit/evict/start/stop), planner, PSI guard, reaper, crash recovery |
| `probes/`, `drivers/` | Host observation; argv-only drivers (`process` = cgroup v2, on macOS process groups, on Windows Job Objects; `demo`, `fake`) |
| `probes/macos_sysctl.py` | macOS: figures of the kernel through `sysctlbyname`, fresh for each call. Why not `host_statistics64`: `docs/decisions/0022-macos-kernel-figures-in-process.md` |
| `probes/macos_uma.py`, `probes/process_group.py`, `drivers/macos_process.py` | macOS: `sysctl`/`vm_stat` memory, `ps`/`killpg` scopes, process-group driver (wired by `macos_components`) |
| `orchestrator/host_guard.py`, `probes/macos_pressure.py`, `probes/programs.py` | `HostGuard`, the admission guard of macOS: pressure level, compressor segments, swap, swap files, disk behind it; opt-in caps for programs that ballastd did not start, by name. Why: `docs/decisions/0021-macos-pressure-guard-and-crash-log.md` |
| `telemetry.py` | The crash log `<state_dir>/telemetry/host*.jsonl`: rotated, synced, built from a list of allowed fields only |
| `api/` | FastAPI server, auth, runtime wiring, service layer, strict schemas |
| `api/webui.py`, `web/` | Built-in GUI at `/ui`: static `index.html`, `app.js` (state, actions), `visual.js` (cards, graph), `detail.js` (drawer of one workload), `charts.js` (icons, sparklines, rings), `environments.js` (tabs and overview), `map.js` (map and list of all machines, the panel of one), `suggestions.js` (suggested actions, only after a confirmation), `memory.js` (the bar of a pool and what is free now; a click on a part opens `partView` of `detail.js`), `owners.js` (names of holders), `starting.js` (time of a start), `advise.js` (the Optimise dialog, the Auto Optimise bar), `machines.js` (Settings: links, why one is offline), `pairing.js` (the dialogs of both sides), `signin.js`, `tour.js` (the introduction), `start.js` (the first steps, only without a workload), `advanced.js` (the advanced settings), `live.js` (memory and pressure now), `recorder.js` (what happened before a stop, from the log on disk), `dom.js`, `style.css`, `memory.css`, `fleet.css`, `setup.css`, `guard-panels.css` (no build step), read once at startup. `status-{green,amber,red}.png` are the tray's icons and the favicon: the mark, bolder for 16 px. The header and the About panel use the shapes `#mark` and `#wordmark` in `index.html`; the brand colour is `--brand` |
| `links.py`, `link_store.py`, `link_scope.py` | `ballast link`: mTLS listener and client, invitations, grants and keys on disk, the list of operations a link may carry. Why: `docs/decisions/0008-linked-environments.md`; the way back, introductions, several routes: `docs/decisions/0010-two-way-links.md` |
| `flightlog.py`, `api/flightrecorder.py` | Reads the recorder log (`<state_dir>/telemetry/host*.jsonl`) and the log of the guard (`<state_dir>/guard-log.jsonl`) if they are there, never writes them: records, the newest 200 runs and how they ended, marks for a timeline; `GET /flight-recorder`. GUI: `web/recorder.js` |
| `api/hostlive.py`, `api/hostviews.py`, `api/guardviews.py` | `GET /host/live`: figures of this host for people, read when somebody looks, and why one is missing (compressor segments, swap files and programs come from the newest records of the log); the models and the wiring of both routes. GUI: `web/live.js` |
| `api/fleet.py` | `GET /fleet/suggestions`: reads this and the linked machines, suggests, never acts |
| `orchestrator/advice.py` | Level of a pool (`roomy`, `low`, `settling`, `over`) and advice of `POST /optimise/plan` (pure, for people only) |
| `api/environments.py`, `api/placement.py`, `web/environments.js` | `/environments`: this and the linked machines, one hop; `POST /placement`: compares dry runs, starts nothing; the tabs, the overview and the choice |
| `api/machines.py` | `/links`: pairing, approval and revocation for the dashboard, over `links.py` |
| `api/signin.py` | `/sign-in`: a browser gets a session from the tray. Why: `docs/decisions/0009-supervision-and-sign-in.md` |
| `api/phone.py`, `web/phone.js`, `web/qr.js` | `/phone-pairing`: a signed-in dashboard shows a QR code, the tray confirms the number of the phone; where a phone reaches this daemon; the QR encoder. Why: `docs/decisions/0023-phone-pairing.md` |
| `api/activity.py`, `metrics.py`, `probes/activity.py` | `GET /activity`: figures of vLLM/Ollama (`[workloads.metrics]`) and the Linux host, sampled on request. Why: `docs/decisions/0002-dashboard-metrics.md` |
| `history.py`, `masking.py` | `GET /workloads/{id}`: bounded in-memory samples and events per workload (pure); hides secrets in a shown `argv` |
| `usage.py`, `idlepolicy.py`, `orchestrator/optimise.py` | Whether a workload is in use, idle or not known (pure); which idle ones are offered (pure, replaceable `OptimisePolicy`); and `ballast optimise`: plan, apply. Why: `docs/decisions/0004-optimise.md` |
| `orchestrator/bounded.py` | `Bounded`: a time limit for reads that may never return (NVML, files of the kernel), one at a time; `BoundedSweeps`, `BoundedSensor`; `DaemonCalls`: the calls of the loop that looks at the host, on daemon threads |
| `orchestrator/evictions.py` | Which lease ended by an eviction and why, and the cooldown of its profile (pure, in memory only) |
| `ownership.py`, `identify.py` | Who a reservation is for (`OwnerIdentity`: claims, never used in a decision), `[ownership]`, `<state_dir>/ownership.json`, `detect` (pure); how a client asks `GET /ownership` and finds it. GUI: `web/ownership.js`. Why: `docs/decisions/0013-owner-identity.md` |
| `autosettings.py` | The settings of Auto Optimise: `SETTINGS` (ranges, texts), `[auto_optimise]`, the change that API, CLI, MCP and GUI (`web/tuning.js`) share, `<state_dir>/auto-optimise.json` |
| `queuepolicy.py`, `orchestrator/queue.py` | The queue policies (`POLICIES`, pure; the same file is in `ballastd_coord`) and the tickets of requests being admitted. Why: `docs/decisions/0019-queue-policies.md` |
| `api/queueview.py` | `GET /fleet/queue`: the queues of all machines in one order; how many are ahead of a start, for placement |
| `advancedsettings.py` | `[advanced]`: the guard for the commit limit of Windows (`commit_guard`, `commit_floor_bytes`) and the order of the queue (`queue_policy`, `queue_ageing_s`, `queue_backfill`), `sweep_interval_s`, `probe_timeout_s`, `shutdown_timeout_s`, `lease_idle_ttl_s`, `bench_*`, `tune_*`, the limits of the macOS guard (`macos_*`, `heavy_*`) and the crash log (`telemetry_*`), on the same `Book` and `Setting` as Auto Optimise; `<state_dir>/advanced.json`. GUI: `web/advanced.js`. `tests/test_settings_parity.py` fails if a setting is not in the configuration, API, CLI, MCP and GUI alike |
| `bench/` | `ballast bench` and `tune`: `measure` takes figures, `result` keeps them, `tune` proposes (pure), `private` is the measured daemon, `worker` runs a benchmark for a daemon, `timing` is shared with `scripts/benchmark`. Why: `docs/decisions/0018-bench-and-tune.md` |
| `api/bench.py` | One benchmark process at a time for the daemon, and the results it keeps (`/bench`, `/tune/*`) |
| `orchestrator/cachewatch.py` | The highest fill of the KV cache of each vLLM profile and launch configuration, over days (table `cache_use`, schema v8), for the `kv_cache` advice only |
| `launchfingerprint.py` | `LaunchFingerprint`: which launches count as the same for what was measured of a server (pure). Of a proven vLLM command all but an allowlist of irrelevant options counts, of any other the whole launch |
| `orchestrator/quickwatch.py`, `orchestrator/swapwatch.py` | Reads a busy vLLM server every 250 ms, for its peaks only; swap of the host and how fast it moves |
| `probes/libnvml.py` | ctypes binding of `libnvidia-ml.so.1` and, on Windows, `nvml.dll`, loaded once and kept; without it `probes/nvml.py` asks `nvidia-smi` |
| `failedoutput.py` | What a container printed before a failed start: `<state_dir>/failed-starts/<profile>.log`, private, never in a log or an answer |
| `buildinfo.py` | Commit of an installation from git (PEP 610), for `GET /about` |
| `tray/` | `ballast tray`, optional extra: `model`/`view` pure, `session` HTTP, `local` this computer's own daemon, `tokens` whether its token file can be used, `command` runs `ballast`, `app` control, `desktop` pystray + dialogs, `autostart` login entry, `shortcut` entry in the menu of programs, `setup` first run without a configuration, `single` one tray per daemon, `alert` a reason without a terminal. Stack: `docs/decisions/0001-tray-stack.md` |
| `demo.py`, `demo.toml`, `demo_machines.toml` | `ballast demo`: `fake` driver with made-up measurements (`DemoHost`), linked to two more daemons in the same process if the extra `links` is there; loopback, temporary state directory, no tokens or configuration; shows no path, user or host name |
| `mcp/` | JSON-RPC 2.0 MCP server (stdio + streamable HTTP) |
| `cli.py`, `client.py` | `ballast` CLI and blocking HTTP/UDS client |
| `winloop.py`, `winproactor.py` | The event loop of the servers on Windows: a proactor whose `accept` skips clients that are gone already, else one reset ends the listener (Python 3.11, 3.12). Never the selector loop there: 512 sockets end the process |
| `interfaces.py` | This machine's own addresses, from `getifaddrs` and `/proc/net/route` (on Windows its own list): opens no socket to the outside, asks no DNS server |
| `doctor.py`, `hostsetup.py` | Read-only doctor, `init` config rendering, `calibrate` |
| `hostos.py` | Host-OS capability checks (`require_posix`/`require_linux`/`require_workload_host`/`require_daemon_host`, file lock via `flock` or `msvcrt`, `geteuid`) → `PlatformUnsupportedError` |
| `win32.py` | ctypes wrapper for kernel32 and ntdll (jobs, completion ports, processes, memory); loadable only on Windows, faked by `tests/windows_fakes.py` |
| `probes/windows_{memory,gpu,jobs}.py` | Windows memory and commit limit; registry + PDH VRAM (total, per process), with NVML's reserved and free memory for NVIDIA cards; job-scoped usage, reservation targets, boot id |
| `probes/windows_scope.py` | Which processes belong to a Job Object and whether all have ended: held handles, completion port, process list; containment and breach |
| `drivers/windows_process.py` | Windows `process` driver: argv-only, suspended launch into a Job Object, Ctrl+Break then `TerminateJobObject` |
| `envfile.py` | `serve --env-file`: fail-closed bearer-token file loading |
| `win32_acl.py` | Whether only this user can open a file, from its Windows access list (`problem` is pure) |
| `drivers/docker.py`, `drivers/dispatch.py` | Per-workload `driver = "docker"` containers; `DispatchDriver` routes by `LaunchSpec.driver` at launch and by cgroup path afterwards (also after restart) |
| `delegation.py` | `cgroup_parent = "auto"` → `<delegated unit cgroup>/workloads` (daemon in `supervisor` leaf) |
| `service.py` | systemd unit / launchd plist / Windows task rendering, atomic install, start, stop, injectable `Runner` |
| `windows_task.py`, `supervisor.py` | The Windows task (user scope, `schtasks`), and the loop it starts: runs `serve` again whenever it ends, writes `ballastd.log`. Why: `docs/decisions/0009-supervision-and-sign-in.md` |
| `mcp/clientconfig.py` | `ballast mcp config` snippets (token via env var reference only) |
| `reservation.py` | `Reservation` model (TTL, owner, boot) for memory held outside a workload; optional attribution target (cgroup or PID); ledger `ReservationEntry` + store table `reservations` (schema v7 adds `identity`) |
| `orchestrator/attribution.py` | Resolves reservation targets on the host and keeps them disjoint from workload scopes and each other |
| `probes/usage.py` | `SharedGpuUsage`: NVML per-process memory of unified-memory GPUs, used by sweeps, reservations and `calibrate`; `AmdGpuUsage`: VRAM/GTT per process on AMD GPUs, used by sweeps and reservations |
| `probes/drm_fdinfo.py`, `probes/amd_smi.py` | amdgpu clients from `/proc/<pid>/fdinfo`; `amd-smi process\|list --json` fallback (fixture-verified only, no real AMD hardware yet) |
| `probes/macos_private.py` | macOS: resident memory that a process holds alone (`libproc`, ctypes), so reservations can be added up |
| `transientscope.py` | `systemd-run --user --scope` for `ballast reserve -- CMD` |
| `readiness.py` | `[workloads.readiness]` probes (loopback HTTP GET / TCP connect, validated at load); STARTING -> RUNNING only once it passes |
| `__init__.py` | `__version__`, the only place the version is set (`pyproject.toml` reads it; `X.Y.Z.devN` between releases; the plugin manifests must equal it, as `X.Y.Z-dev.N`) |
| `../../packages/coord` | `ballastd-coord` (`bcoord`): a separate, optional package with its own version, tests and `scripts/smoke.sh`; neither imports the other. `jobs.py` (records of submitted jobs), `supervisor.py` (one process and a watchdog for each), `notify.py`, `harness.py` (which thread, and which command wakes it), `mcp.py` (`bcoord mcp`, stdio). Why: `docs/decisions/0011-coord-add-on.md`, `0020-harness-adapters.md` |
| `audit.py` | `ballastd.audit` INFO decision log: one `event=... key=value` line per admission/eviction/lease/reservation/workload transition/drain |
| `clientconf.py` | Client endpoint/token resolution: flags → `BALLAST_*` env → role token env → `~/.config/ballastd/ballastd.{toml,env}` → default |

## Invariants (do not break)

- Every request/config/tool-argument model forbids unknown fields (HTTP 422 / MCP `isError`).
- Never bind a non-loopback address without bearer tokens (`ensure_bind_allowed`, exit 2).
- Tokens: ≥16 chars, compared with `hmac.compare_digest` against all tokens; `mutate` ⊇ `read`.
- `serve --uds PATH` holds `PATH.lock`, which records the socket it made (inode, mtime); a file with anything else in it is never written to. After a
  crash only that socket is replaced; a stop removes it in `_Server.shutdown` (uvicorn then raises
  SIGTERM again, so nothing after `serve` runs). Never decide from a list of the system that a socket is unused.
- Memory is credited back only after *verified* release (driver + cgroup drained + fresh sweep).
- Active reservations count against headroom everywhere (plan, lease, reservation); their
  evictions take the same pool switch locks and verified release as workloads. `drain`
  releases through the same verified path and reports, never hides, what stayed charged.
- Usage of a scope = `max(0, memory.current - inactive_file - active_file)` (both are in `MemAvailable`; never minus `file`: it
  includes shmem) + NVML memory of its processes on `shared_memory` GPUs. VRAM of a
  discrete GPU never counts in a unified/RAM pool. NVML is read before and after host
  memory (`SharedGpuUsage.around`) and each process gets the lower figure; availability is
  read first and last. A process target uses `Pss_Anon`, never `RssAnon` (forks share pages). Unknown is never zero: on unified
  memory it stays out of the usage (the charge stays held), in a VRAM pool the sweep fails
  (NVIDIA) or it stays out of the usage (AMD).
- AMD: a DRM client `(drm-pdev, drm-client-id)` counts once across all descriptors and
  processes, without `drm-shared-*`. `amd-smi` figures may contain duplicates: cap them at
  the card's remaining used VRAM, credit only the largest per owner, never add them up.
  Totals above the card's used VRAM are dropped, never a failed sweep. GTT overlaps the
  cgroup's charge (pinned host memory): host usage is the larger of the two, never the sum.
- Swap is never credited: `usage_with_swap` is for people, the ledger's usage has no swap in it, so the room stays owed.
  `Orchestrator.glance` and `QuickWatch` write only the history and the cache peak. A workload launched after a sweep began
  has no figure in it and owes its full charge; one that was asked for and has none fails the sweep.
- Up to 1 MiB of `file_dirty` + `file_writeback` does not pin an empty scope (it is on disk-backed files and in
  `MemAvailable`). Every other user page does.
- Only a RESERVED workload owes its full charge. One that was launched, also while it is STARTING, owes `max(0, charge - usage)`;
  `begin_start` forgets all usage, and what was not measured stays owed.
- Gates use only `headroom = observed_headroom - reservation_debt`. An attributed and
  measured reservation owes `max(0, bytes - usage)`, any other its full size.
  `observed_headroom` ignores reservations and is telemetry only.
- `GET /headroom` is advice only: it works from the same `admissible` as the gates, never scales up on anything unknown, is on no
  link and changes no state: it asks the guard with `peek`, which keeps the base of its rates. Its `reason` never quotes an exception.
- `identity` is a claim of the caller: validated, stored, shown and audited, never a key and never part of a decision about memory (only the order of the queue looks at the thread, `share_key`, and
  `[ownership] required` asks that it is there). It is not `target`. Clients find it, never the daemon: a shared MCP endpoint does not read its own
  environment (`RemoteBackend(environ=None)`). Of a command only `program_name` is sent, never a path or an argument. Clients ask
  `GET /ownership` first and send no `identity` to a daemon without it.
- `group_of` says `None` only of a process that has ended. A failed probe raises, and that reservation stays held in full.
- A refused target leaves the reservation held in full, with the reason (`Orchestrator.attribution_problem`).
- A stdio proxy (`ballast mcp`) holds `POST /mcp/session` open; when that connection closes, `_StdioSession` releases what was admitted
  through it, never by owner, and nothing while the daemon itself shuts down. Admission and its record are one synchronous step. Both
  routes need `mutate` and a loopback peer or the Unix socket, a session also the boot id of this host (a tunnel looks like loopback), and are on no link. The key of a session is never logged or on a command
  line. Only `session_closed`, said before any admission, is repeated with a new session.
- `bcoord` never stores the arguments, environment, hooks or webhook address of a submitted job, and never starts a job again. Whoever ends one
  spares `bcoord run` and `ballast reserve` around the command (`jobs.targets`), so the memory is given back.
- `bcoord` assumes no harness: an unknown or unusable `jobs.harness` or wake command means polling, never a failed job; `bcoord mcp`
  has `submit_job` only with `--allow-submit`.
- Commit limit (Windows; `None` elsewhere): VRAM is charged against RAM + page file too. While it is enforced, every gate and
  plan also needs `available - all workload debt - all reservation debt >= floor + the whole charge` over all pools. It is no
  pool, has no release credit, and can only refuse more. Where the host has one (`CommitGuard.host_limited`) and a sweep did not read it, every
  charge is refused (`COMMIT_UNOBSERVED`) and nothing is evicted for it. It comes from `K32GetPerformanceInfo`: the figures of
  `GlobalMemoryStatusEx` are also limited by the job of the calling process. Its floor and switch are settings, never constants.
- A reservation target is set at most once, belongs to this boot, is one instance (cgroup
  inode, or PID + start time; confirmed after every measurement), and never overlaps a
  workload scope or another target in the same pool (pools are separate memory, so one PID may have a
  reservation in each). That is checked in the same synchronous step that
  records it (`_check_claim`, symmetric) and on every sweep; an overlapping, replaced,
  unreadable or implausible one is held in full and cannot fail a sweep.
- The queue policy only orders who is asked. It never changes a gate, a plan or a victim, and `queue_priority` never reaches the planner. The turn
  is checked in the same synchronous step as the gate or the begin of an eviction; whoever begins one leaves the queue first. The default,
  `first_fit`, holds nobody back. A request that only waits is in neither `inflight` nor `reserving`. A new policy is a row of `POLICIES`, nothing else.
- `queuepolicy.py` is the same file in both packages (`tests/test_queuepolicy.py`). A job of bcoord that a live job started never queues behind others.
- A reservation or a workload with `wait_s` waits on the ledger only (`_wait_for_room`), never by sweeps of its own; it sweeps
  before it decides. Under memory pressure it asks only the guard (`_wait_for_calm`), one request for all, until the same deadline; then
  `memory_thrashing`. The verdict and the reservation, or the start, are one step (`_admitting`); any await after a verdict makes it stale. With a guard nobody is admitted after its deadline (`_too_late`), also on a first verdict; only a workload that got its memory in time may start later.
  Status reads use `peek()` of the guard (`Peeks`): one shared daemon thread, never the default executor, and unreadable after `PEEK_LIMIT_S`.
  The guard is asked on a thread of its own, one call at a time (`_GuardLook`): while one hangs, no other begins and nobody is admitted. A drain or shutdown ends the wait. Swap never enters the ledger; only `HostGuard` looks at it and at the pressure level of macOS.
- `HostGuard` (macOS) can only refuse an admission: it never stops, signals or evicts, and gates no release. A figure that an
  enabled check needs and that is missing refuses; only a key that this macOS does not have (`unsupported`) and the first sample of a rate do not.
  A swap figure that cannot be read fails the guard, never the sweep. No limit is a constant: each is a row of `[advanced]`, and 0 turns it off.
- `HostGuard` reads every signal from the kernel at each admission and remembers none (but the base of the swap-out rate). Never use
  `host_statistics64` for a decision: after a few calls in a second macOS answers with a copy up to a second old, without an error.
  `vm_stat` is exempt. A key that is there and unreadable refuses; only an absent swap-out key falls back to `vm_stat`.
- A crash log record is made only by the constructors in `telemetry.py`, from allowed fields: never an owner, label, id, argument, path, address or
  free text. Program names pass `safe_name`. Its files are private; a failure to write is shown (`telemetry_problem`) and stops nothing.
  Figures are on the disk before `ps` runs.
- `last_sweep_error`/`sweep_age_s` live on the orchestrator and describe every sweep.
- `ballast run|reserve` do slow work in `_prepare`, before anything is held; the
  "still held?" check stays directly before `Popen`.
- Every method but GET/HEAD/OPTIONS passes `BrowserGate` (after auth): a foreign `Origin` ->
  403; without tokens over TCP also a non-loopback `Host`. Not foreign: loopback hosts, and only with
  tokens an `Origin` whose host and port equal `Host` (without tokens that proves nothing: DNS rebinding; the
  scheme is not compared, a TLS proxy changes it) or in
  `[api] allowed_origins` (exact; refused at startup without tokens). GET routes must not change state.
- A workload is `Idle` only if its server's own figures prove it up to the last reading; no signal, an old or
  a failed reading is `Unknown`, never `Idle`, and after a gap the time starts again. A metric with one
  line that cannot be read is unknown as a whole; counters are compared per series, not as totals. `Optimiser.apply` asks again and begins the stop in the same
  synchronous step that judges the answer; it takes a plan once, and never a profile
  that is pinned (`reclaim_idle = false` or `evictable = false`; every other one is offered by default). An `OptimisePolicy` is asked only about
  what is proven idle and not pinned, and can only hold it back; it never decides that something is idle. Planning stops nothing and is open to read tokens.
- Auto Optimise (`Optimiser.automatic`, `POST /optimise/auto`) is off after every start of the daemon and never crosses a link. It acts only after
  pressure in every sample of 45 s (balanced, 10% of capacity) or 15 s (aggressive, 20%) by default, on one workload at a time, through the same
  `_stop` as `apply`; its guard is judged in the same synchronous step that begins the stop. A failed or old sweep, a start, a drain or a
  stop that is not verified breaks the run of pressure.
- Every setting of Auto Optimise is a row of `SETTINGS`, with its range; no surface has a range or default of its own. A change is saved before it
  applies, clears the run of pressure and ends the pass under way. A damaged file is left out as a whole, never a reason not to start. `null` in a
  change means back to the configuration. With `stops_per_pass` above 1, the next stop begins only after the last release was verified and a
  fresh sweep still shows too little room. The mode is no setting: it is never saved, and no MCP tool changes it.
- What vLLM demands at its start (`Orchestrator.startup_warning`) is a warning in the plan and in a failed start, never a refusal: not every version checks it.
- Persisted figures of a model server are stored and read only with the `LaunchFingerprint` of the launch they were read
  under, taken at admission, never from today's configuration. An unknown one means no reuse. The digest is never logged or
  part of an answer. No measurement changes a declared charge.
- Figures for people (`GET /activity`, `GET /workloads/{id}`, `Orchestrator.history`, `endings`, `depends_on`/`dependants`) never enter a decision (the
  use of a workload is read separately, in the background, for `optimise` only). What was
  not measured is `None` and left out by the GUI, never 0 or an estimate. Metrics are fetched only from a
  loopback `http://` address, bounded in time and size, with a key only if `api_key_env` names a variable
  (never one of ballastd's); without a usable key nothing is sent. Rates come from `tokens_since`: per series, none after a restart of the server. An `argv` leaves the API only through `masked` and `homeless` (a home folder is `~`).
- `GET /host/live` and `GET /flight-recorder` only read, never enter a decision and never cross a link. The recorder log is not trusted: only known
  fields, numbers in range, program names (`flightlog.program_name`) and short codes leave it, never free text, a path or an argument. A damaged line
  is left out and counted. "The computer restarted" is said only if the next record is of another boot; a crash is never claimed, and nothing
  is said about the end of a run whose recorder was switched off. A daemon with a made-up host (`fake`, `demo`) shows no figure of the real one, also none from its log.
- ballastd sends nothing about itself to anybody. FastAPI's own telemetry is switched off where an app is made, whatever the environment says.
- The GUI is static and has no privileges: only the exact `UI_PATHS` (and the two `OPEN_SIGN_IN_PATHS`) skip `AuthGate`, and
  its script uses the public API. Its colours, spacing and type
  sizes are the variables at the top of `style.css`; every animation stops with
  `prefers-reduced-motion`. Keep it free of inline script/style, external URLs (but links
  to this repository) and markup built from data (`textContent` only). Tokens live in `sessionStorage` only;
  `localStorage` holds nothing but that the introduction was shown.
  Every action uses the `api` of the session that started it (`openSession`), never a
  later token, and sends the `approved_victims` the user saw. The drawer stays with the workload ID it was opened for and never
  moves to a successor by itself.
- A benchmark starts only its own private daemon with the `fake` driver (loopback, random token, temporary state, ends with its standard
  input), allocates nothing and never touches a workload. Its output is never in a checkout of ballastd, and `raw.jsonl` and `result.json`
  name neither machine nor user.
- `tune` never lowers a setting and never writes `ballastd.toml` (safety floors are advice). `/tune/apply` plans again in the same step and
  applies only the plan with that `plan_id`. `/bench` and `/tune/*` are on no link.
- A link carries only what `link_scope.operation` lists, checked on both sides, one hop. What it may do is the
  lesser of the caller's own scope and the target's grant, which is read again for every request. `link_scopes` in
  an ASGI scope is set by `Environments.dispatch` only. No ballastd token crosses a link. The link listener is the one
  that may bind beyond loopback without tokens: mutual TLS takes their place, and a client without a certificate is
  heard only while an invitation or an approved introduction (at most 24 hours) is open. An invitation is sent only after the target's fingerprint matched, and never
  logged or stored in clear. The listener counts a connection before TLS begins (`Links.arriving`, per host and in
  total; when full, the busiest host gives way) and moves it to `Links.known` only once its certificate has a grant. Calls out have slots per peer; a change
  takes its slot in the same step that finds it free, else it is refused (`peer_busy`), never queued. A task cancelled
  before its first step runs no `finally`: the socket is closed by a done callback. A listener or links file that fails never stops the
  daemon. Data of a peer passes `readable` before the GUI keeps it. A peer's 401 never reaches the browser, which would end the user's session.
- Link messages (`/link/offer`, `/link/introduce`, `/link/unlink`) are a second allowlist (`link_scope.message`). `Links` handles
  them itself: they never reach the HTTP app, and change only what belongs to the key that spoke. A grant is tied to a machine
  only by pinned TLS or a signature of that machine's listener key. No message lets anybody in: an offer only says where a machine is, and an
  introduction is a proposal until a user approves it here. Its code is never logged or shown, and is stored in clear only where
  it is redeemed from. A repeated offer updates the name of its machine, unless the user
  chose it here (`Peer.named_here`). Another route is tried only before anything was written, so nothing is delivered twice. Every certificate has a subject of its own (OpenSSL
  trusts only the first of two with the same one).
- `/links` (`api/machines.py`) needs control scope for every route, also to read, and no route of it crosses a link. Without
  configured tokens it neither invites nor approves (`require_guarded`), as any local program could then open the machine
  to others; taking access back always works. `refuse` ends only a request that is still pending. An
  invitation is in a reply once, never in a log, an address or a stored file; the GUI keeps it only in the open dialog and
  withdraws an unused one when that closes. Pairing never approves: `approve` is a separate act on the target, after the
  key was shown. A listener that is configured keeps its address if another one cannot be used. `Links.trouble` says why
  a target does not answer (`Trouble`); the API passes only that word on, and the GUI has the text for each.
- A sign-in (`api/signin.py`) puts an ID into the address, never a secret. Only the first claim gets a number; the session
  comes only after a client with a configured token approved that very number, with no more scopes than that token. A session
  is no configured token: it cannot begin, look at or approve a sign-in (`AuthConfig.configured_scopes`), and neither can a
  token with fewer scopes than the sign-in. IDs, numbers and session tokens are never logged; sessions are kept as hashes, in
  memory. The two open routes read at most 1 KiB, are still subject to `BrowserGate`, and refuse an address (of the peer, never
  of a header) for a minute after 30 failures.
- A code for a phone (`api/phone.py`) holds an address and an ID of 2 minutes, never a secret. A session may make one, for no more
  scopes than its own, but only a configured token sees its number (`GET /phone-pairing`) or approves it. Its address comes from what
  the daemon is bound to and `own_addresses`, never from `Host`; on loopback there is no code, and nothing opens a port. Who made a
  code is told how far it is, never the number. Codes have places of their own, so that a session never uses up those of the tray.
- The tray makes a token file only on a click (**Start**, **Set up**, **Protect**), through `service install --create-tokens`, never
  while it polls. One that is there is never replaced, whatever is wrong with it, and none is made for a daemon that runs with another token.
- `POST /placement` compares dry runs and never acquires; a start needs the user's choice and confirmation and goes to
  that daemon with `approved_victims` and `placement_group`. A lost answer is unknown, never a reason to try again or elsewhere.
- The tray is a client only: existing endpoints, tokens from `resolve_connection`, no listener. Only
  `tray/desktop.py` imports pystray/Pillow, on use; the core never depends on them. `Stop`/`Evict`/`Drain`
  reach `Session.perform` only after `Desktop.confirm`, on the session whose figures were shown; a drain is
  refused if the leases or reservations differ from those shown (looked up right before, and `approved`
  in `POST /drain`, which a daemon before 0.4.0 does not know: it is not asked to drain). Every menu is bound to its session: a click never reaches a daemon of a later refresh. Its texts never quote an exception that
  could hold a token, and the autostart entry holds no address or token. It starts the tray with `--from-menu`, so that a failed start shows a dialog. What is
  in the way of a set-up (`Blocked`: a foreign service, an unusable `ballastd.toml`) is shown and never changed. Dialog texts are arguments of
  `osascript`, never part of the script. macOS changes run on the main thread in the default
  run-loop mode and Windows changes on the thread that owns the menu, so a menu never changes while it is open.
- A profile that was evicted starts, until its cooldown ends, only if that evicts nobody (`Orchestrator.cooling`, formal
  `CoolEvictsNobody`), whatever `approved_victims` says. Only an eviction for other work starts one, not a stop by the operator or Optimise.
  It never runs out while the evicted instance is still stopping (formal `Ended`), and instances of a profile that stop together are one eviction.
- What became of an ended lease is told only to its owner (`Evicted.owner`, never shown), and never while the store is inconsistent.
- `evicted_for` (`Cause`) holds only ids that `GET /status` shows anyway: never an owner, a label or a lease ID, and nothing for a stop
  that nobody asked for.
- Incoming work never evicts a workload of a strictly higher priority; equal priority may be evicted, longest
  unused first, and a reservation counts as priority 0. Those left alone are in `EvictionPlan.outranked`, never in
  `reasons`: the engine waits for `reasons` to pass, and this has to be refused at once.
- `approved_victims` is checked against the plan in the same synchronous step that begins
  the eviction; another victim means `eviction_not_approved` (409) and nothing is stopped.
- A drain that times out while a request is being admitted or launched ends nothing and reports it. What outlasted it (`Orchestrator._cut_off`; judged by the time when a request settles or a launch completes, never by when a timer ran)
  may only fail: it gets no reservation and never becomes RUNNING. Until it is over, admission stays refused and `/ready` false.
- `drain_all(approved=...)` compares the ids after the admissions under way have settled and new ones are
  refused, in the same synchronous step that begins to release.
- The client reads tokens only from flags, env and the invoking user's own
  `ballastd.env` via `envfile.read_env_file` (fail-closed checks); warnings never contain
  token values or unknown key names. The env file's tokens go only to the daemon its
  directory configures (endpoint from that `ballastd.toml` or the default), never to an
  explicit `--url`/`--uds`/`BALLAST_URL`/`BALLAST_UDS`. `service uninstall --drain` is about the
  daemon that the installed unit's own command starts (`installed_daemon`, `installed_connection`),
  never one named by the environment, and fails if that command was edited. It gets a
  token only after it said that it has the process ID that the service manager gives
  (`GET /health?pid=`), and refuses to drain if it has not (`expected_pid`).
- Runtime shutdown (`Orchestrator.drain`) waits for launches, stops, reservation
  admissions and `drain_all` before the store closes. `drain_all(close=True)` closes
  admission only after a clean drain; `/ready` is false while draining or closed.
- Store and ledger mutate together in one synchronous critical section; recovery runs before serving.
- Drivers launch argv only; there is no shell mode.
- Readiness probes are data, never commands: loopback-only `http://` GET (no credentials,
  fragment, redirects or proxies) or TCP connect; `interval_s`/`timeout_s` < `startup_timeout_s`.
  A probed workload stays STARTING (owes what it does not use yet, startup slot) until it passes; recovery resumes
  probing a surviving STARTING row in the background (`readiness_resumed`) instead of blocking.
  A probing workload is not busy: stop/release/drain/lease expiry end it; shutdown leaves it
  STARTING (uvicorn's signal handler calls `DaemonRuntime.begin_shutdown` at once).
  HTTP probes read only the status line, all under one `timeout_s` deadline.
- Audit lines (logger `ballastd.audit`, via `ballastd.audit.audit`) take typed `AuditEvent` names and only ids,
  sizes, states, durations and reasons: never tokens, env values or argv. Emit them only after
  the decision's commit succeeded (no phantom events). `serve` always lets them
  through at INFO (unless `--no-audit-log`), whatever `--log-level`.
- Lease timers: omitted = profile default, `"never"` = no timer (standing lease), else seconds. If neither the request nor the profile names
  any, `BallastService.acquire` sets `idle_ttl_s` to `lease_idle_ttl_s` plus the longest start: whoever holds it may be gone. A caller that nobody
  renews for (`ballast lease acquire`, **Start** in the GUI) asks for `"never"` itself, and only if the profile names no timer.
- Host reads of a sweep go through `BoundedSweeps`, on a daemon thread of their own: after `probe_timeout_s` the sweep has failed, what comes
  later is thrown away, and no other read begins while one hangs. Never read a GPU driver on the default executor: the end of the process waits for it.
- A workload that waited for its startup slot starts only right after a sweep that succeeded (`_await_startup_gate`), never on older figures.
  No request reserves or evicts after a sweep that failed while the guard looked (`_require_figures`).
- The end of the daemon has one deadline, `shutdown_timeout_s` from the signal: requests get half of it, those of linked machines half of the rest,
  `DaemonRuntime.stop` what is left. If work is left then, the store stays open and the state directory locked until the process ends. A call that never
  returns cannot hold the process: `_end_now` ends it 10 s later.
- A `docker` workload's scope is its container cgroup (outside `cgroup_parent`); only
  containers labelled `ballastd.workload_id` are ever stopped or removed, `docker_args`
  never sets name/detach/rm/restart/cgroup-parent/`ballastd.*` labels, and a container is
  removed only after it exited and its cgroup is released. `process` mode always uses
  `DispatchDriver` (a container outlives its profile's removal), but native workloads never
  invoke the docker CLI: only docker launches, container cgroups, or reclaiming an
  unknown-kind launch with the CLI installed do.
- macOS scopes are process groups named `/ballast-pgrp/<pgid>-<leader start>`; their usage is the
  largest member's RSS, never a sum (forks share pages). A PID hold covers the process and its descendants (`read_trees`), each process for its nearest
  target only and never one of a workload's group. Its figure is a sum of private pages
  (`probes/macos_private.py`), which are in one process at most; where they cannot be read, only the largest of those holds is credited, by RSS. A group is gone only if `killpg(pgid, 0)` says `ESRCH`, only
  zombies are left, its leader is a later process, or a member is in another session. Descendants outside the group are escapees: recorded as
  PID and start time (`<pgid>-<start>.escapees`), signalled by PID after that was confirmed, and part of the scope until they have ended. Members of the last look stay candidates wherever they are now, also those that a failed look identified and over a restart (`<pgid>-<start>.members`, which never proves a group). What descends from a recorded process inside a group that is not proven is stored there too, and is not signalled. One that is known by descent but whose row cannot be read is in `<pgid>-<start>.unsure` with the time of the look. Every record gains whom it lacks before any lets go of somebody (`_remember`), and a record that no daemon writes (no boot id, no process) is unknown, never empty. `ps` failing
  or listing nothing for an existing group is an error, never "empty".
- A macOS group is signalled only while proven to be the workload's: unreaped leader (`anchor`),
  leader start time, or a member seen earlier. Otherwise `GroupUnproven`: no signal, no usage,
  charge held. The driver reaps its child only once the whole group is gone.
  `vm_stat` inactive and purgeable pages overlap: use the larger, never both. `ps` gets one `-o` per column (BSD ps reads `-o pid=,rss=` as one column).
  `MacosProcessDriver` stores the launch record before it releases the helper to exec argv.
- Tests never touch host services: use `fake`/`demo` drivers, temp dirs, loopback, marker-tagged children.
- Raw benchmark data never enters this repository (`docs/benchmarks/METHODOLOGY.md`); a rule is committed before its suite runs, and never changed after.
- No personal paths, LAN/VPN IPs, secrets or org names in tracked files.
- `cgroup_parent = "auto"` is resolved (and the subtree prepared) before the runtime
  starts; the runtime refuses an unresolved `auto` (`concrete_cgroup_parent`).
- The supervisor holds `supervisor.lock` for as long as it runs, so there is one per log directory. On Windows it joins a
  kill-on-close job before it starts the daemon, so neither outlives the other. It passes on no client variable (`BALLAST_URL`,
  `BALLAST_UDS`, `BALLAST_TOKEN`, `BALLASTD_TOKEN`). The task's XML holds the path of the token file, never a token. A task that ballast did not
  make is replaced only with `--force`.
- `ballast service` never runs `systemctl`/`launchctl`/`schtasks` in tests (inject a fake `Runner`),
  renders plists only via `plistlib`, quotes `ExecStart=` via `systemd_quote`, writes
  atomically, and never overwrites a unit it did not generate without `--force`.
- Generated units and MCP snippets reference token env vars; they never contain secrets.
  launchd plists pass `serve --env-file PATH` instead (launchd has no `EnvironmentFile`), by default
  the file next to the default config if it exists: reinstalling must never drop token auth silently,
  so an installed unit's or plist's token file is kept (`installed_env_file`, with whether it is required) unless `--env-file` names
  another, which is then required. Only the default file of a systemd unit is optional. Token
  settings that `install` does not write itself are an error, never "no token file".
- `serve --env-file` (`envfile.py`) opens with `O_NOFOLLOW|O_NONBLOCK`, checks the fd
  (regular, owned by euid, mode `& 0o077 == 0`, ≤ 64 KiB), allows only the token env
  names, refuses a key also set in the environment, never echoes values (nor unknown
  key names: a bare base32 token parses as `KEY=`) and never exports them to `os.environ`.
  On Windows the access list of the open handle takes the place of uid and mode: only the user, `SYSTEM` and
  administrators; whatever `win32_acl.problem` does not understand is refused. The same goes for
  `links_dir` and each file in it (`link_store._check`).
  launchd `service install` checks the file, token values and bind safety up front.
- `ballastd.cli` (and every module) imports on Windows: no top-level `fcntl`/`pwd`/`grp`/
  `resource`/`termios`, no unguarded `os.getuid`/`geteuid`/`fchmod`/`signal.SIGKILL`.
  POSIX-only paths (Unix sockets, cgroup/docker/demo drivers) go
  through `ballastd.hostos` and fail with `platform_unsupported` (exit 2); `serve`, the state
  store, client commands, `init`, `doctor` and `mcp config` must keep working
  (`tests/test_windows_portability.py`). `ctypes.WinDLL`, `winreg` and `msvcrt` are loaded on use.
- Windows: a scope path names one Job Object with `KILL_ON_JOB_CLOSE`, so workloads end with the
  daemon. The daemon joins a guard job (`WindowsJobProbe.guard`, never closed) before its first
  launch, so a child is contained before it is assigned to its own job, suspended, and resumed only
  once membership is confirmed; `.bat`/`.cmd` are refused (implicit `cmd.exe`). Children of packaged
  programs (Microsoft Store Python) are created outside every job and may not be assigned to one
  (error 5): `hostos.is_packaged_windows_python` is the only check for that; `windows_problem`, `doctor`
  and `WindowsProcessDriver.launch` refuse the `process` driver on it, and a child that did not
  inherit the guard job fails its launch. Children a packaged workload starts outside its job are found
  and contained by `JobScope.look` (`probes/windows_scope.py`; its docstring has the proof and
  the limits). It decides only from: held handles (an open handle keeps a PID from being
  reused), the job's completion port (who joined or ended) and its list of PIDs, and one `NtQuerySystemInformation` list with
  creation times; never from the job's `TotalProcesses`. A process is assigned to a job only if its parent
  is held, its own handle confirms parent and creation time, and it is provably that parent's child: the
  parent was ours when the previous list was taken (`JobScope._trusted`), or it has been ours from its start
  (`JobScope._natives`; not a stranger that was put into the job, whose earlier children are nobody's) and the child is younger by more than the clock was set back since
  (`_Clock`, measured against the uptime; creation times can be as coarse as the system clock). Creation times are never compared for
  anything else that a list or a mark can order; what ran before the workload is known from a list, not by age. One found outside is held at once, but
  put into the job only `_SETTLING` ms later, or as soon as the scope is to end (`JobScope._gather`): Windows is still creating it at first, and
  its start fails if our job comes before its own. A child outside the job that may not be assigned (error 5),
  ended first or has an unprovable parent (also one of the same age) breaches the scope for good: it
  stays `POPULATED` and is never removed, without failing sweeps. The engine stores that (table `scope_breaches`, schema v9), and while it is there
  a missing job proves nothing: no release of that workload is verified until an operator acknowledges it, offline, with
  `ballast state breaches`, or recovery proves a reboot (another boot id *and* a monotonic clock behind the records; the id alone proves nothing).
  Every check of a release goes through `Orchestrator.check_release`, which stores a breach at once. No process can end that itself, as the escaped tree cannot be known completely. A failed call alone never breaches;
  the process list of a failed look is judged again before a new one is taken. PIDs that joined
  and ended are `_Ghosts` (PID, until when), never bare PIDs: each is kept until a list
  taken after its end was judged. A join notice dates a ghost by the PID's present
  holder only if it was read before that one was looked up, or while it is held. Whoever the job names
  (`JobScope.pids`, the only caller of `job_pids` for a job of ours) is treated like one that joined; a report that a PID
  ended in the job, as far as it came before a mark put into the port as soon as the present holder was seen in the job (`_Past`), or a known PID that the job no longer names (unless it is pinned by a member or a sight whose mark is still in the port, `_awaited`), means an earlier holder, so a successor whose own notice was lost does not pass for it. Nothing is
  concluded before the port has no more to tell. Every new process on a list is inspected right after the
  list was taken (`JobScope._survey`), each behind a mark in the port (`Kernel32.mark`) that tells
  which notices came before, whenever they are read. A `_Sight` keeps what was seen and the open handle until the list
  is judged; it is only ever added to, so a failed call loses nothing and is repeated on the same process. One that has
  ended is excused only if its PID was reported before its mark *and* a ghost with its PID remains to find what it
  started (`_Listing.excuses`). A look takes at most `_ROUNDS` rounds and `_BUDGET` notices and lookups of reported
  PIDs, then fails and keeps what it learned; all other work is done once per listed process, and none may grow
  faster than linearly, as it runs under the probe's lock. Known strangers and what they start stay strangers. One whose inspection failed twice (`JobScope._unsure`)
  is not known: it counts as new on the next list, and is never put into the job on that. A process that has ended stays held
  (`JobScope._dead`) until a list does not show it: no other one then has its PID, so it is struck off the list for sure. If looks go on failing, no more than
  `_SPARE` of those that have ended stay held: letting go of one before a completed look breaches the scope first
  (`JobScope._shed`), as all else rests on its being held. A handle
  leaves `JobScope` only once `CloseHandle` succeeded, a scope leaves the probe only once its job is closed;
  handles without another owner go to `Kernel32.discard`, which keeps trying. A scope is empty
  only if its job was empty and every member had ended *before* the list was taken. Memory is
  credited back only when the scope is empty or gone. Boot ids include the hashed
  `MachineGuid`; without one there is no boot id. A LUID belongs to one card only, and GPU indices
  count inactive cards too, so no card takes another one's number; only the names `gpuN` of `init` follow NVML's order, without
  integrated GPUs, which the probe still reports for configurations that name them. `init` gives a pool the full size of its card:
  what the driver reserves changes with the load and is taken off what is available. Per-process VRAM is PDH `Local Usage`, else `Dedicated Usage`; a card
  whose figures cannot be told apart fails the sweep instead of reading as 0 (only `init` and
  `doctor` show it as 0, with a warning). Never use `Win32_VideoController.AdapterRAM` (4 GiB cap).

## HTTP API

`GET /health` (open) · `GET /ui`, `GET /ui/assets/{name}` (open, static) · `GET /ready` · `GET /status` · `GET /headroom` · `GET /doctor` ·
`GET /about` · `GET /activity` · `POST /plan` · `GET|POST /leases` · `POST /leases/{id}/renew` ·
`DELETE /leases/{id}` · `GET /workloads` · `GET /workloads/{id}` · `POST /workloads/{id}/stop` ·
`GET /profiles` · `POST /profiles/{name}/activate` · `GET|POST /reservations` ·
`GET /host/live` · `GET /flight-recorder` · `GET /environments` · `GET /fleet/suggestions` · `GET /fleet/queue` · `GET|POST|DELETE /environments/{fingerprint}/{operation}` · `GET /links` · `POST|DELETE /links/invitation` ·
`POST /links/targets` · `DELETE /links/targets/{fingerprint}` · `POST /links/dashboards/{fingerprint}/approve`, `/refuse` · `DELETE /links/dashboards/{fingerprint}` · `POST /links/targets/{fingerprint}/share-back` · `DELETE /links/machines/{fingerprint}` ·
`POST /links/preferences` · `POST /links/introductions` · `POST /links/proposals/{id}/approve`, `/refuse` ·
`POST /sign-in`, `/sign-in/end` · `POST /sign-in/claim`, `/sign-in/redeem` (open) · `GET|DELETE /sign-in/{id}` · `POST /sign-in/{id}/approve` · `GET|POST /phone-pairing` · `GET|DELETE /phone-pairing/{id}` · `POST /placement` · `POST /optimise/plan` · `POST /optimise/apply` · `POST /optimise/auto` · `GET|POST /ownership` · `GET|POST /optimise/settings` · `GET|POST /settings/advanced` · `POST /bench` · `POST /tune/plan` · `POST /tune/apply` · `POST /reservations/{id}/attribution` · `POST /reservations/{id}/renew` · `DELETE /reservations/{id}` · `POST /drain` · `POST /mcp` · `POST /mcp/session` · `POST /mcp/reservations`.
Errors: `{"error": {"code", "message", "details"}}`.

## MCP tools

| Tool | Scope | Arguments |
| --- | --- | --- |
| `get_status` | read | none |
| `get_headroom_recommendation` | read | `per_worker_mib?`, `reserve_mib?`, `max_recommended_slots?` |
| `plan_workload` | read | `workload` |
| `acquire_lease` | mutate | `workload`, `owner`, `ttl_s?`, `idle_ttl_s?` (seconds or `"never"`), `approved_victims?` (ids; omitted = policy decides), `wait_s?` (0 to 60), `estimate_s?` |
| `release_lease` | mutate | `lease_id`, `owner` |
| `doctor` | read | none |
| `list_reservations` | read | none |
| `reserve_memory` | mutate | `bytes` xor `size`, `owner`, `pool?`, `ttl_s?`, `label?`, `evict?`, `cgroup?` or `pid?`, `boot_id?`, `pid_start?`, `identity?`, `wait_s?` (0 to 60), `queue_priority?`, `estimate_s?` |
| `renew_reservation` | mutate | `reservation_id`, `owner`, `ttl_s?` |
| `release_reservation` | mutate | `reservation_id`, `owner` |
| `drain` | mutate | `close?` |
| `get_auto_optimise_settings` | read | none |
| `get_ownership_settings` | read | none |
| `set_ownership_settings` | mutate | any setting of `[ownership]` (`null` = back to the configuration) |
| `set_auto_optimise_settings` | mutate | any setting of `[auto_optimise]` (`null` = back to the configuration) |
| `get_advanced_settings` | read | none |
| `set_advanced_settings` | mutate | any setting of `[advanced]` (`null` = back to the configuration) |
| `run_benchmark` | mutate | none |
| `plan_tuning` | read | `run_id?` |
| `apply_tuning` | mutate | `run_id`, `plan_id` |

Plugins (`plugins/claude-code`, `plugins/chatgpt`; install: `docs/PLUGINS.md`) wrap this server.
Their versions follow `ballastd.__version__`; the JSON tool calls in each `SKILL.md` are validated
against the tool schemas by `tests/test_plugins.py`. Codex loads the portable `mcp.json`, not `.mcp.json`.

Agents: `plan_workload` before `acquire_lease`; always `release_lease` when done.
For work ballastd does not launch, `reserve_memory` (with its `cgroup` or `pid` if known)
and always `release_reservation`.

## CLI exit codes

0 ok · 1 check failed (incl. service manager failure, `service status` not running) · 2 invalid input/config (incl. `platform_unsupported`) · 3 daemon unreachable ·
4 refused (4xx) · 5 auth (401/403) · 6 unavailable (5xx) · 7 lease/reservation lost (`run`/`reserve`) ·
127 not executable (`run`/`reserve`). `drain` and `service uninstall --drain` exit 1 when something could not be released.
