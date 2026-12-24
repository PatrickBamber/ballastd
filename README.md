# ballastd

**ballastd** is an agent-first local AI resource manager. The daemon (`ballastd`)
and its command-line client (`ballast`) coordinate which models, speech services
and other heavy workloads may use a machine's memory at the same time, so coding
agents, scripts and humans can start and switch workloads without triggering
out-of-memory kills or memory thrashing.

Status: **v0.4.0 (alpha)**. Interfaces may still change between minor versions.

## What it does

- **Models memory pools explicitly.** Unified-memory systems (CPU and
  accelerators sharing one pool; Linux and Apple Silicon) and discrete NVIDIA/AMD GPUs with separate
  VRAM and system RAM pools.
- **Keeps a charge ledger.** Every admitted workload is charged its declared
  memory until its observed usage catches up, so recently started workloads are
  never forgotten by admission decisions. On unified-memory NVIDIA systems (DGX
  Spark / GB10) usage includes GPU allocations, which no cgroup accounts for. See
  [How usage is measured](#how-usage-is-measured).
- **Leases workloads to owners.** Workloads are leased to the agent or client
  that started them; leases are bound to processes/cgroups and released safely
  on exit, failure or daemon restart.
- **Gates startup per memory domain.** A workload only starts once eviction of
  other workloads has actually freed the memory it needs.
- **Guards against thrashing.** Memory pressure (PSI) and refault signals can
  block new admissions before the kernel OOM killer fires.

## Install and quickstart

Requires Python 3.11+ on Linux with cgroup v2, macOS or Windows (see the macOS and
Windows status below). `uv tool install` (or
`pipx install`) puts two equivalent commands on your `PATH`: `ballast` and
`ballastd`. It isn't on PyPI yet, so install it from the repository.

**[docs/SETUP.md](https://github.com/PatrickBamber/ballastd/blob/main/docs/SETUP.md)
is the step-by-step guide**: install, add your workloads, connect an agent, and choose
your own network and security settings. By default nothing but this machine can
reach the daemon.

```sh
uv tool install git+https://github.com/PatrickBamber/ballastd   # from a checkout: uv tool install .
config="${XDG_CONFIG_HOME:-$HOME/.config}/ballastd/ballastd.toml"
ballast init --detect -o "$config"      # read-only hardware detection
ballast doctor --config "$config"       # read-only health checks
ballast service install         # systemd user service; preview with --dry-run
ballast service status
ballast mcp config --client claude-code --url http://127.0.0.1:7433 --no-token   # or codex, cursor, generic
```

Without `--url` the entry is for the daemon that `BALLAST_URL` names, if that is set. Once
you have set tokens, replace `--no-token` as
[the guide](https://github.com/PatrickBamber/ballastd/blob/main/docs/SETUP.md#3-connect-an-agent)
says.

`init --detect` sets `cgroup_parent = "auto"` when systemd user delegation is
available. `ballast service install` writes a user unit to
`~/.config/systemd/user/ballastd.service` with `Delegate=yes` and
`DelegateSubgroup=supervisor`. The daemon then runs in
`<unit cgroup>/supervisor` and creates workload scopes under
`<unit cgroup>/workloads`, so it doesn't need root. `DelegateSubgroup=` needs
systemd 254 or later. Older versions ignore it, and the daemon moves itself into
`supervisor` at startup, but only if it is the only process in its cgroup;
otherwise `serve` refuses to start. `ballast doctor` checks this
subtree: before the service starts it checks the cgroup systemd will create,
and inside the running daemon (`GET /doctor`) it checks the real subtree. If
`auto` can't be resolved, for example because the daemon isn't running in a
delegated cgroup of its own, `ballast serve` exits 2 before it binds.

Service details:

- `--scope user` (default) needs no root. To keep the service running after
  you log out, run `loginctl enable-linger $USER`; `install` prints this hint
  when lingering is off.
- `--scope system` writes `/etc/systemd/system/ballastd.service`. It must run
  as root.
- `--dry-run` and `ballast service print` show the unit without writing
  anything. `install` won't overwrite a unit that `ballast` didn't generate
  unless you pass `--force`.
- Bearer tokens, which non-loopback binds require, go in the optional
  `EnvironmentFile` `~/.config/ballastd/ballastd.env` (mode 0600), for
  example `BALLASTD_MUTATE_TOKEN=...`. Pick another file with `--env-file`:
  the service then doesn't start without it, and installing again keeps it.
  launchd has no `EnvironmentFile`, so there the file, if it exists, is
  passed to `ballast serve --env-file PATH` in the plist's
  `ProgramArguments`, and `install` checks the file, its tokens and bind
  safety first. Tokens are never
  written into the unit or plist.
- `ballast serve --env-file PATH` reads the token variables itself. The file
  must be a regular file (not a symlink) owned by the daemon's user with mode
  0600 or stricter, at most 64 KiB. Syntax: `KEY=VALUE` lines, blank lines and
  `#` comments, an optional `export ` prefix and one optional pair of matching
  quotes; no escapes or `$` expansion, no whitespace in values. Only
  `BALLASTD_READ_TOKEN` / `BALLASTD_MUTATE_TOKEN` (or the names given by
  `--read-token-env` / `--mutate-token-env`) are allowed, each once. A
  variable set both in the environment and in the file is an error: neither
  takes precedence. Values are never exported to workloads or logged.
- `KillMode=process` (launchd: `AbandonProcessGroup`): stopping or
  restarting the service leaves running workloads alone, and the next start
  adopts them through crash recovery.
- `uninstall` only stops and removes a unit or plist that `ballast`
  generated. If none is installed it does nothing; if deregistration fails it
  keeps the file and exits 1. Because of `KillMode=process`, workloads keep
  running after a plain uninstall. `uninstall --drain` first calls the
  running daemon's `POST /drain`: it releases every reservation and stops every
  leased workload with verified release. If the drain fails, nothing is
  uninstalled unless you pass `--force`. It asks only the daemon that
  this service runs, whatever `BALLAST_URL` says. That one must have been
  started since the last upgrade (`ballast service install`, with the options you
  installed it with, restarts it).
- `install` keeps the unit's `--host`/`--port` consistent with the config's
  `[api]`: a flag equal to the config's value is dropped, and one that differs
  is kept with a note, because local `ballast` clients read the config to find
  the daemon.

macOS status: the daemon launches, measures and stops native workloads with
`driver = "process"`, which `ballast init --detect` configures (Apple Silicon
is one unified pool shared by CPU and GPU). It differs from Linux:

- **Containment** is a process group per workload, not a cgroup. A stop sends
  SIGTERM to the group, SIGKILL after the grace period, and is reported only
  once no member is left. A process that starts its own session or process
  group (`setsid`, `setpgid`) leaves the workload: it is neither measured nor
  stopped.
- **Usage** is the resident memory (`ps`) of the group's largest process, not
  the sum: forked processes share pages, which `ps` counts in each of them. The
  rest of the charge stays held, as does Metal memory missing from RSS. A
  workload spread over many processes is therefore held close to its full charge.
- **Availability** is free + speculative + max(inactive, purgeable) pages
  (`vm_stat`). This is an estimate, so keep a generous `floor_bytes`.
- **Orphans after a restart:** if a workload's main process exits while the
  daemon is down and leaves children, macOS cannot prove that the group is still
  the workload's. The daemon logs a warning, never signals the group, and holds
  the charge until the group is gone. Stop such processes yourself.
- There is no PSI, so no thrash guard. Reservations can name a `--pid`, not a
  `--cgroup`; with several, only the one with the largest process is credited. Docker
  workloads, the `demo` driver and `ballast calibrate` need Linux.

`driver = "fake"` still admits and tracks leases without launching anything.
`ballast service --platform launchd` installs a LaunchAgent
(`~/Library/LaunchAgents/dev.ballastd.daemon.plist`), generated with
`plistlib`; its full lifecycle (install, status, live API, leases, token auth,
uninstall) was verified on an Apple Silicon Mac on 21 December 2026. The
`process` driver was verified on real hardware: a MacBook Pro (M2 Pro) with
macOS 27.2.1. CI covers the macOS code on Linux with canned `sysctl`/`vm_stat`
output and real processes. Next steps are in [docs/ROADMAP.md](https://github.com/PatrickBamber/ballastd/blob/main/docs/ROADMAP.md).

Windows status: the daemon runs natively (`ballast init --detect`, then
`ballast serve --config ...`) with the `process` driver. It was
verified on real hardware: Windows 11 with an AMD Radeon RX 9070 XT, on standard
Python. CI tests it against simulated Win32 calls on Linux.

- Every workload runs in its own Job Object, assigned before its first
  instruction runs. Stopping it sends Ctrl+Break, then terminates the job with
  all its descendants after the grace period.
- **Install ballastd with a Python from python.org or uv, not the Microsoft
  Store's.** Windows creates the children of the Store's Python (also in a virtual
  environment made with it) outside Job Objects and refuses to put them into one, so
  workloads could not be contained. `ballast serve` refuses the `process` driver there
  and `ballast doctor` fails; client commands and the `fake` driver work.
- Use such a Python for workloads as well. Windows starts packaged programs outside the
  job, so one cannot be a workload itself: its launch is refused. If a workload starts
  one, ballastd looks for it by its parent and puts it into the job, with whatever it
  starts. If Windows refuses that, as Windows 11 did for the Store's Python, or such a
  child or its parent ends before it can be identified, the daemon logs an error and
  counts the workload as running, with its memory charged, until ballastd is restarted,
  because it can no longer tell when everything has ended. End what is left of the
  workload yourself before you restart: the next daemon does not know about it. A child
  that starts a process and ends between two sweeps is not noticed.
- **Workloads end when the daemon exits**, also when it crashes
  (`KILL_ON_JOB_CLOSE`). On Linux they survive and are adopted again.
- RAM comes from `GlobalMemoryStatusEx`. VRAM of AMD, NVIDIA and Intel cards comes
  from the registry and the GPU performance counters, in total and per process.
  Integrated GPUs get no VRAM pool. If the usage of two cards cannot be told apart,
  the daemon admits nothing instead of guessing.
- Commands are argv only, so `.bat` and `.cmd` files are refused: Windows would run
  them through `cmd.exe`. Name the real executable instead.
- Workloads get a small set of Windows variables plus the profile's own `env`,
  never the daemon's tokens.
- Not available: Docker workloads, the `demo` driver, `calibrate`, Unix sockets,
  `ballast service` and the PSI pressure guard. They are
  refused with a message, except the PSI guard, which stays off.
- `serve --env-file` and the client read a token file only if nobody but your user, `SYSTEM` and the
  administrators may open it. `links_dir` has to be as private. Some tools give other accounts access to a
  whole user profile. Then lock the configuration directory, in PowerShell:

  ```powershell
  icacls "$HOME\.config\ballastd" /inheritance:r /grant:r "${env:USERDOMAIN}\${env:USERNAME}:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F"
  ```

  That protects this directory only, not the program files.
- To start the daemon at logon, make a Task Scheduler task that runs `ballast serve --config PATH
  --env-file PATH` as your user. Workloads end with the task.
- The daemon does not check the access rights of `state_dir`, `ballastd.toml` or its own program files.
  Keep them where no other account can write: whoever changes them can run programs as you.

## Interfaces

- `ballast` CLI (also installed as `ballastd`): `serve`, `status`, `plan`,
  `run`, `lease acquire|renew|release|list`, `reserve`, `reservations`, `drain`,
  `init --detect`, `doctor`,
  `calibrate`, `config check`, `state check`,
  `service install|uninstall|status|print`, `mcp`, `mcp config`. Most
  commands accept `--json`.
- Local HTTP API on `127.0.0.1:7433` (optional Unix socket). Binding any other
  address requires scoped bearer tokens (`BALLASTD_READ_TOKEN`,
  `BALLASTD_MUTATE_TOKEN`). Every method but `GET`, `HEAD` and `OPTIONS` is refused
  with 403 when its `Origin` is a foreign web page. Pages from loopback hosts are not
  foreign. With tokens, neither are the daemon's own address and
  `allowed_origins`; the token is still required. Without tokens a non-loopback `Host`
  over TCP is refused too, so web pages can't drain or evict through your browser.
- Web GUI at `http://127.0.0.1:7433/ui`, served by the daemon. See [Web GUI](#web-gui).
- Links to the daemons of other machines: `ballast link`, an optional extra. See
  [Several machines](#several-machines).
- Tray or menu-bar icon: `ballast tray`, an optional extra. See [Tray icon](#tray-icon).
- Client connection (first match wins). Endpoint: `--uds`/`--url`, then
  `BALLAST_UDS`/`BALLAST_URL`, then `[api]` `host`/`port` of
  `~/.config/ballastd/ballastd.toml` (`$XDG_CONFIG_HOME` respected; a wildcard
  `0.0.0.0`/`::` bind maps to loopback), then `http://127.0.0.1:7433`.
  Token: `--token`, then `BALLAST_TOKEN`/`BALLASTD_TOKEN`, then the daemon
  variables (read commands: `BALLASTD_READ_TOKEN`, then
  `BALLASTD_MUTATE_TOKEN`; mutating commands: `BALLASTD_MUTATE_TOKEN`), then
  the same names from `~/.config/ballastd/ballastd.env`, but only when the
  endpoint is that local daemon (from its `ballastd.toml` or the default URL):
  an explicit `--url`/`--uds`/`BALLAST_URL`/`BALLAST_UDS` never receives the
  file's tokens. `ballast mcp` resolves the same way (mutate role;
  `--token-env` wins when set; if you name a variable of your own and it is
  empty, an explicit endpoint gets no other variable's token either). The env file is read
  with the same checks as `serve --env-file` (no symlink, owned by you, mode
  0600, at most 64 KiB). An insecure file is ignored with a warning, and no
  token value is ever printed. So after `ballast service install` on the same
  host, `ballast status` works without flags.
- Memory reservations, for work ballastd does not launch (renders,
  benchmarks): `ballast reserve 12GiB [--pool P] [--ttl S] [--label L]
  [--no-evict] -- CMD...` holds the memory while CMD runs.
  `BALLAST_RESERVATION_ID` is exported to CMD, the reservation is renewed in
  the background (every TTL/3 by default) and released on exit or
  SIGINT/SIGTERM, and CMD's exit status is forwarded. Without CMD it holds the
  reservation until signalled.
  - A reservation counts against the pool's headroom for plans, leases and
    other reservations. It can evict lower-priority evictable workloads
    (verified), but never `evictable = false` ones or the safety floor.
  - It persists across daemon restarts and expires after its TTL unless
    renewed.
  - On Linux with a systemd user manager, CMD runs in its own transient scope
    (`systemd-run --user --scope`), and the reservation is *attributed* to it:
    only what CMD doesn't use yet stays held, so its memory isn't counted twice.
    `--no-scope` (or `BALLAST_SCOPE=0`) turns this off.
  - To attribute a job that already runs, use `--cgroup PATH` (a service or a
    container) or `--pid PID` (that one process, without its children; the
    daemon's user must be allowed to read its `smaps_rollup`, which usually means
    it runs as the same user). A container started by CMD runs in Docker's cgroup, not in CMD's scope, so
    `ballast reserve … -- docker run …` needs `--cgroup` to count it.
  - Without a target, or when the target can't be measured, the reservation is
    `UNATTRIBUTED` and held in full. The CLI says so. See
    [Reservations and headroom](#reservations-and-headroom).
  - HTTP: `GET|POST /reservations` (optional `cgroup` or `pid`, plus `boot_id`),
    `POST /reservations/{id}/attribution`, `POST /reservations/{id}/renew`,
    `DELETE /reservations/{id}`.
- `ballast drain [--close]` (`POST /drain`): releases all reservations and
  stops all leased workloads with verified release. It reports anything it
  could not release and then exits 1. `--close` keeps refusing new work (and
  `/ready` reports `admission` not ok) until restart, but only after a clean
  drain: a failed drain leaves the daemon serving. Over HTTP, a daemon whose
  process ID is not the `expected_pid` in the body refuses, and
  `GET /health?pid=N` tells whether `N` is its process ID (`pid_matches`).
- MCP server for AI agents: `ballast mcp --transport stdio` (a proxy to the
  daemon), or streamable HTTP served by the daemon at `/mcp`. Tools:
  `get_status`, `plan_workload`, `acquire_lease`, `release_lease`, `doctor`,
  `list_reservations`, `reserve_memory`, `renew_reservation`,
  `release_reservation`, `drain`.
  `ballast mcp config --client claude-code|codex|cursor|generic
  [--transport stdio|streamable-http]` prints a ready-to-paste client entry.
  The entry refers to `BALLASTD_TOKEN` (choose another with `--token-env`;
  the stdio proxy receives the same `--token-env`) and never contains the
  secret.

```sh
ballast serve --config ballastd.toml          # foreground, instead of the service
ballast run my-model -- ./my-agent --task x   # lease held for the command's lifetime
ballast lease acquire my-model --ttl never    # standing lease; waits until ready
ballast lease list && ballast lease release lease-…   # owner defaults to cli-<user>
ballast reserve 12GiB -- ./render.sh          # memory held for an unmanaged command
ballast drain                                  # release everything (verified)
```

Container workloads: under the `process` driver a workload may set
`driver = "docker"`. Its `launch.argv` is then `[image, *command]` and
`launch.docker_args` holds `docker run` options (`--gpus`, `--ipc=host`, `-p`,
`-v`, `--entrypoint`, ...). ballastd runs it as container `ballastd-<workload id>`
labelled `ballastd.workload_id`, measures it by the container's own cgroup, plus
the unified-memory GPU allocations of the processes in it (see
[How usage is measured](#how-usage-is-measured)), stops it with the image's stop
signal, kills it after `stop_grace_s`, and removes it once release is verified.
`docker_args` may not set `--name`, `-d`/`--detach`, `--rm`, `--restart`,
`--cgroup-parent`, `--label-file` or `ballastd.*` labels. The daemon's user
needs access to the docker socket; native workloads never call the docker CLI,
and a running container stays managed even if its profile is removed. Pre-pull images: `docker run` (including any pull) is bounded
at 15 minutes.

```toml
[[workloads]]
name = "vllm"
driver = "docker"
charges = { host = "38GiB" }
[workloads.launch]
argv = ["vllm/vllm-openai:latest", "--model", "/models/m"]
docker_args = ["--gpus", "all", "--ipc=host", "-p", "127.0.0.1:8000:8000", "-v", "/models:/models:ro"]
```

Readiness: a workload with `[workloads.readiness]` stays `starting` (holding its
full charge and the pool's startup slot; `ballast status` shows the last probe
result) until the probe passes, and only then is `running`. If the process exits
or `startup_timeout_s` passes first, it is stopped with verified release and the
request fails with the last probe result (HTTP 502 `start_failed`, CLI exit 6).
Probes are a loopback `http://` GET (2xx by default, `status_min`/`status_max`) or
a TCP connect, never a command. `POST /leases` answers only once the workload is
running; `ballast lease acquire` and `ballast run` raise their client timeout to
the profile's `acquire_timeout_s` (from `GET /profiles`) unless `--timeout` is
given. A daemon restart during a slow start keeps probing in the background.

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

Audit log: `ballast serve` writes one structured INFO line per decision to
stderr (journald: `journalctl --user -u ballastd`), e.g.
`ballastd.audit event=workload.ready workload_id=vllm-3f2a spec=vllm owner=cli-me
charge=unified:40802189312 elapsed_s=174.8 readiness=http://127.0.0.1:8000/v1/models`.
Events: `lease.acquire|renew|release|expire`,
`reservation.create|attribute|renew|release|expire`,
`eviction`, `workload.reserved|starting|ready|stopping|stopped|failed|start_failed`,
`drain.begin|end`. `reservation.*` lines also carry `attribution`
(`unattributed`, `cgroup` or `pid`) and the pool's `observed_available`, `debt`,
`reserved`, `reservation_debt`, `observed_headroom`, `headroom` and `floor` as `pool:bytes`,
observed at the last probe sweep (`pool:-` when crash recovery dropped the
reservation, before the first sweep). Values with spaces are JSON-quoted; tokens are never logged.
`--no-audit-log` turns it off.

The daemon holds an exclusive lock in `state_dir`. Keep its `launch-context` file
with the database. Recovery uses the recorded driver and cgroup parent to find
workloads interrupted during launch. Drain active leases before switching drivers
or changing the parent. If an older database contains an unbound starting workload,
startup stops for manual scope inspection.

The authenticated `GET /doctor` endpoint and MCP `doctor` tool inspect the daemon
host. The CLI `ballast doctor` checks the local host.

Agents: start with [AGENTS.md](https://github.com/PatrickBamber/ballastd/blob/main/AGENTS.md) or [llms.txt](https://github.com/PatrickBamber/ballastd/blob/main/llms.txt).
Verification: [docs/verify-ballastd.md](https://github.com/PatrickBamber/ballastd/blob/main/docs/verify-ballastd.md).
Claude Code, Codex and ChatGPT plugins: [docs/PLUGINS.md](https://github.com/PatrickBamber/ballastd/blob/main/docs/PLUGINS.md).

## Web GUI

Open `http://127.0.0.1:7433/ui` (or your daemon's address plus `/ui`) to see memory
pools, workloads, leases and reservations, and to start, stop, renew, reserve and
drain. The page is static and part of the package: it loads nothing from other
hosts, and it refreshes every 3 seconds while its tab is visible.

- The header names the daemon and shows the total capacity of its pools. Set
  `display_name = "Studio"` under `[daemon]` to override the hostname in the dashboard
  and tray. Anyone with status access can see this name.
- **On top** are the headroom of all pools together, how many workloads run, the health, and the tokens
  per second if a server reports them.
- **Memory pools** shows for each pool what is free, what takes the rest, and how that went since you
  opened the page (up to 5 minutes, kept in the page only).
- **Workloads** has a card for each with its state (Running, Starting, Stopping, Evicted, Failed),
  its share of the pool and its controls. **Who uses what** draws who holds which workload,
  which pool it takes memory from, and what it depends on. The tables below have every detail.
- **Details.** Click a workload's card or its box in the graph (or press Enter on it). A drawer shows
  its reserved, current and highest memory with their course, whether it is in use, who holds it and
  until when, how long it runs, what happened to it, its dependencies and its command, and what
  its model server reports. A server without `[workloads.metrics]`, such as speech, has no such section.
  The course and the events are kept in memory (half an hour, the last 32 events) and start again when
  ballastd restarts. What looks like a secret in a command is shown as `[hidden]`.
- **Live figures** are real or absent. CPU and network of the host are shown on Linux. A
  workload shows what its model server reports, if you say where:

  ```toml
  [[workloads]]
  name = "vllm"
  description = "Chat model for the coding agent"   # optional: shown on its card
  depends_on = ["embeddings"]       # optional: a line in the graph, and a warning
  [workloads.metrics]
  kind = "vllm"                     # tokens/s, requests, KV cache; or "ollama": loaded models
  url = "http://127.0.0.1:8000"     # loopback only, without /metrics
  ```

  If the server asks for a key on `/metrics`, add `api_key_env = "VLLM_API_KEY"`, the name of a
  variable in the daemon's environment. It is sent to that address only. Do not put it into
  `ballastd.env`, which may hold nothing but ballastd's own tokens: with systemd, use a second
  `EnvironmentFile=` in `systemctl --user edit ballastd`.
  `depends_on` is only information: nothing is started or stopped because of it, but the page
  and the tray say what depends on a workload before they stop it.
- **Optimise** shows which idle workloads could be evicted and what that frees, and evicts them
  after you agree. See [Idle workloads](#idle-workloads). A read token shows the plan only.
- **From another machine** it works at the daemon's address if tokens are set. Behind a
  reverse proxy that changes the `Host` header, add the address in the browser's address bar:

  ```toml
  [api]
  allowed_origins = ["https://ballast.example"]
  ```
- **Tokens.** Without bearer tokens the page works at once. With them it asks for
  one and keeps it in `sessionStorage`, so it is forgotten when you close the tab or
  press **Clear Token**. A `read` token shows everything, but its controls are off and
  need a control token (`mutate` scope). Click **Read only** in the header or go to
  **Settings → Unlock full control**. Paste one token from `BALLASTD_MUTATE_TOKEN`
  on the daemon machine (normally in `~/.config/ballastd/ballastd.env`). A failed
  attempt leaves the current session intact. Opening the dashboard from the tray
  does not transfer its credentials. Use a trusted connection to the daemon.
- **Start workload** plans first. If other workloads would have to stop, it lists them and
  asks. Only the listed ones can be stopped (`approved_victims`): if others are needed
  by then, the daemon refuses and the page asks again. The lease is held by `web-ui`
  with the profile's own timers.
- An action belongs to the token it was started with. After **Clear Token** or a new
  login its remaining steps are dropped, but a request already sent still completes.
- **Stop (graceful)** releases the workload's lease on behalf of its holder
  (`DELETE /leases/{id}`). **Evict (free memory now)** stops it as the operator, whoever holds it
  (`POST /workloads/{id}/stop`), even if its profile is `evictable = false`. Both ask
  first and wait for verified release, as do **Release** and **Drain**, which empties every
  pool. New work is refused until the drain is done.
- **About & settings** has the version, the build, links and the refresh setting.
- **Admission bound** is `admissible_bytes` and **Reservation debt (held)** is
  `reservation_debt_bytes`; see [Headroom telemetry](#headroom-telemetry). Available
  memory is rounded down, so a figure never promises more than there is.

## Several machines

One dashboard can show your other machines too: an **All** page with the memory and workloads of each, and a
tab per machine with the usual controls. Each machine keeps its own daemon, which alone decides what runs
there. If one does not answer, its last figures stay with a warning and its controls are off.

It needs the extra `ballastd[links]` and, on each machine, a private directory in `ballastd.toml`:

```toml
[api]
links_dir = "links"
```

Restart both daemons, then pair them. A link has one direction, so for the other way round pair again.

```sh
# On the machine to be shown. Use its own LAN or VPN address, then restart ballastd once.
ballast link listen 192.0.2.10 7434
ballast link invite                 # prints its fingerprint, and an invitation for 5 minutes

# On the machine with the dashboard. It asks for the invitation.
ballast link connect 192.0.2.10 7434 --name "Workstation" --fingerprint <fingerprint>

# Back on the first machine: compare the fingerprint that connect printed, then approve.
ballast link approve <fingerprint>            # look only
ballast link approve <fingerprint> --control  # may also start, stop and drain
```

If the port cannot be reached, a firewall probably blocks it: Windows does that for programs without a rule.
Allow the port for that network only. With Tailscale you can instead listen on `127.0.0.1` and run `tailscale
serve --bg --tcp 7434 tcp://127.0.0.1:7434`. Your whole tailnet then reaches the port, as far as its access rules
allow, and all machines share the limit on new connections. Never use `tailscale funnel`, which is public.

`ballast link list` shows who has access. `ballast link revoke` ends it at once, and `ballast link disconnect`
forgets a machine on the dashboard's side. To change something there, you need a control token for the
dashboard *and* a link with `--control`. No token of ballastd ever goes to another machine.

**Where should it run?** Give the same `placement_group` to profiles that do the same job on different
machines. When you start one, the dashboard compares the machines: what is running already, what would have
to stop, and how much memory stays free. It recommends one, and you choose and confirm.

```toml
[[workloads]]
name = "chat"
placement_group = "chat-8b"
# placement_targets = ["<fingerprint>"]   # optional: only these other machines. [] = never elsewhere
```

Nothing is moved or placed automatically.
[How it works](https://github.com/PatrickBamber/ballastd/blob/main/docs/decisions/0008-linked-environments.md).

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

An idle workload is offered also if somebody holds its lease. Two kinds stay, and the plan says why:

- **Recently active**: used at least 3 times within the last hour, so probably needed again soon.
- **Pinned** with `reclaim_idle = false`. The drawer on the dashboard shows it. It may still be evicted
  to make room for another workload; `evictable = false` prevents both.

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

Only vLLM reports enough to prove that nothing runs. Ollama and all others are "not known" and stay.
Check that `url` is this workload's own server. The dashboard's cards say whether each workload is in
use, and the tray's menu says when there is memory to free. How it works:
[decision record](https://github.com/PatrickBamber/ballastd/blob/main/docs/decisions/0004-optimise.md).

## Tray icon

`ballast tray` shows the daemon's health next to the clock: green is healthy (on macOS white or black, like the other icons), amber means
that a pool has less than 10% headroom, red that the daemon is down, not ready or refuses the
token. Its menu lists headroom, workloads, leases and the largest model loaded, opens the
dashboard, and stops, evicts or drains after a confirmation.

It is an optional extra, `ballastd[tray]`; the daemon doesn't need its dependencies. It is a
client like any other, with the same endpoint and tokens as `ballast status`, and opens no
port. `ballast tray autostart enable` starts it at login on Linux, macOS and Windows.
[Install it](https://github.com/PatrickBamber/ballastd/blob/main/docs/SETUP.md#5-add-a-tray-icon).

To try or record both without touching real workloads, run `ballast demo`
([script](https://github.com/PatrickBamber/ballastd/blob/main/docs/DEMO.md)).

GNOME shows tray icons only with the AppIndicator extension, which Ubuntu includes. Without
it, use the web GUI.

## Memory accounting

### How usage is measured

| Memory | Source |
| --- | --- |
| Host memory of a workload | Its cgroup's working set, `max(0, memory.current - inactive_file)`. Shared memory (`shmem`, `/dev/shm`, CUDA IPC) counts as used. If `memory.stat` can't be read, all of `memory.current` counts |
| GPU memory on unified-memory NVIDIA GPUs (GB10) | NVML's per-process figure for every process in the workload's cgroup, added to the working set. `cudaMalloc` takes system RAM there but charges it to no cgroup, so `memory.current` alone misses it |
| VRAM of discrete NVIDIA GPUs on Linux | NVML's per-process figure, in the GPU's own pool |
| VRAM of AMD GPUs on Linux | DRM fdinfo (`/proc/<pid>/fdinfo`, Linux 5.19 or later) of every process in the workload's cgroup, in the GPU's own pool. Each DRM client counts once, however many descriptors or processes hold it. `amd-smi process --json` is the fallback for processes whose fdinfo can't be read |
| GTT of AMD GPUs on Linux | The same sources, in the host pool. GTT may include pinned host memory the cgroup is already charged for, so the larger of GTT and working set counts, never their sum |

Docker containers and native processes are measured the same way. What can't be
measured is never assumed to be free: if NVML is missing or reports `[N/A]` on a
unified-memory host, the daemon logs a warning and keeps that part of the charge
held. On a discrete NVIDIA GPU the sweep fails instead.

### AMD GPUs

> **Not yet verified on hardware.** Per-process attribution on Linux AMD GPUs (DRM
> fdinfo and the `amd-smi` fallback) is tested only with unit tests and synthetic
> fixtures modelled on the upstream kernel and `amd-smi` sources. It still awaits
> verification on a real Linux AMD host
> ([checklist](https://github.com/PatrickBamber/ballastd/blob/main/docs/verify-ballastd.md#8-amd-gpus-pending-hardware-verification)).

AMD memory that can't be measured never fails a sweep. The daemon logs a warning
and that part of the charge stays held, as if there were no per-process figures:

- Reading fdinfo needs ptrace access, usually the same user. Containers running as
  root are typically unreadable to a user-level daemon.
- `amd-smi` runs as the daemon's user, so it often can't read them either. It also
  adds up duplicated descriptors, so its figures can be too high. They are capped at
  what the card has in use beyond the memory fdinfo accounts for, and within one
  workload only the largest counts. They can still be too high while other processes
  use the same card. If `amd-smi` is missing, fails, takes over 3 s or doesn't know
  the processes, it isn't tried again for 60 s.
- Buffers shared between DRM clients (dma-buf, HIP IPC) aren't credited on kernels
  that report them (`drm-shared-vram`). Older kernels don't, so such a buffer can
  count twice there. Figures that add up to more than the card has in use are
  dropped.

A sweep can't read everything at one instant. GPU memory on a unified-memory host
therefore counts only as far as a process held it both before and after the host
memory was read, and available memory is the lower of a reading before and one
after. Memory that moves from the GPU to the host meanwhile is never counted twice.

*Active* page cache counts as used, although the kernel could reclaim part of it.
A workload that rereads its model files may therefore look larger than its
anonymous memory. That can only lower headroom.

`ballast calibrate --cgroup PATH` samples the same combined figure and recommends
a charge from its peak. Run it under the workload's heaviest load. It doesn't use
`memory.peak`, which includes page cache and misses GPU memory. AMD VRAM and GTT
aren't part of its recommendation.

### Headroom telemetry

Each pool in `GET /status` and `ballast status --json` reports:

| Field | Meaning |
| --- | --- |
| `capacity_bytes` | Physical size of the pool |
| `observed_available_bytes` | Free memory at the last probe sweep |
| `debt_bytes` | What running workloads were charged but don't use yet |
| `observed_headroom_bytes` | `observed_available + release_credit - debt`: what is left before reservations. Telemetry only |
| `reserved_bytes` | Nominal size of all active reservations |
| `reservation_debt_bytes` | The part of `reserved_bytes` still held |
| `unattributed_reserved_bytes` | The part of `reserved_bytes` whose use can't be measured |
| `headroom_bytes` | `observed_headroom - reservation_debt`: what every admission decision uses |
| `admissible_bytes` | `headroom - floor`: the largest new charge that fits without eviction; negative when headroom is below the floor |

`GET /status` also reports `last_sweep_at`, `last_sweep_age_s`,
`last_sweep_error` and `sweep_stale`. When the last sweep failed or is too old,
`ballast status` prints `SWEEP FAILING` or `SWEEP STALE` below the pools; the
figures are then those of the last good sweep. They describe the most recent sweep
of any kind, periodic or made for a request.

### Reservations and headroom

An attributed reservation holds `max(0, reserved - usage)`, where usage is
measured on every sweep as above. For `--pid` it is the process's proportional
share of its anonymous memory (`Pss_Anon`, so pages it still shares with a forked
process aren't credited twice) plus its GPU memory. As the job allocates, `observed_available_bytes`
falls and the held part shrinks by the same amount, so `headroom_bytes` doesn't
move. When a 12 GiB reservation's job has allocated 10 GiB, 2 GiB stay held.

An unattributed reservation is held in full, so memory its job allocates is
counted twice: in the same example `headroom_bytes` is 22 GiB lower than before.
This is deliberate, because assuming the job had finished allocating could admit
work that runs the machine out of memory. `ballast status` then adds
`observed_headroom=` and a note.

A target can be named once and must not overlap a workload or another
reservation, whichever was named first. If an overlap appears later, or the target
can't be read, the reservation is held in full until that is resolved. A target is
one particular cgroup (by inode) or process (by start time): another one that later
gets the same path or PID isn't credited.

## Scope

See [SCOPE.md](https://github.com/PatrickBamber/ballastd/blob/main/SCOPE.md) for v0.4.0 boundaries and non-goals.
See [docs/ROADMAP.md](https://github.com/PatrickBamber/ballastd/blob/main/docs/ROADMAP.md) for what comes next and what has been
verified on which hardware.

## Development

Requires Python 3.11+.

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

.venv/bin/pytest                 # unit, Hypothesis property and real-daemon E2E tests
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy                   # strict
python3 scripts/check_release_package.py   # build, inspect and test-install wheel + sdist (needs uv)
```

Set `HYPOTHESIS_PROFILE=ci` for a longer property-test run.

Source layout (`src/ballastd/`):

| Module | Contents |
| --- | --- |
| `strict.py` | Strict Pydantic base model and integer-byte / identifier / duration types |
| `topology.py` | Memory pools (unified, VRAM, RAM) and the domain-to-pool mapping |
| `lifecycle.py` | Workload state machine |
| `ledger.py` | Charge ledger: headroom equation, safety floors, admission and startup gates, eviction switches, atomic probe sweeps (mirrors `formal/BallastdLedger.tla`) |
| `lease.py` | Owner-checked leases bound to process identity |
| `workload.py` | Workload profiles and argv-only launch specs |
| `drivers/`, `probes/` | Driver and probe protocols (cgroup-scoped release verification, per-workload usage), plus deterministic fakes |
| `config.py` | Strict TOML config |
| `store/` | Fail-closed SQLite (WAL) state store and migrations |
| `orchestrator/` | Admission/eviction engine, planner, PSI guard, reaper, crash recovery |
| `api/` | FastAPI server, scoped bearer auth, runtime wiring, strict schemas |
| `web/` | Static files of the web GUI |
| `tray/` | Tray icon, an optional extra that only uses the HTTP API |
| `mcp/` | JSON-RPC 2.0 MCP server (stdio and streamable HTTP) |
| `cli.py`, `client.py` | `ballast` CLI and HTTP/Unix-socket client |
| `doctor.py`, `hostsetup.py` | Read-only doctor, `init` config generation, `calibrate` |
| `delegation.py` | `cgroup_parent = "auto"`: delegated cgroup resolution |
| `transientscope.py` | `ballast reserve -- CMD`: transient systemd user scope |
| `service.py` | `ballast service`: systemd unit / launchd plist rendering and install |
| `mcp/clientconfig.py` | `ballast mcp config` client snippets |

## Licence

ballastd is licensed under [Apache-2.0](https://github.com/PatrickBamber/ballastd/blob/main/LICENSE).
Redistributors must keep [NOTICE](https://github.com/PatrickBamber/ballastd/blob/main/NOTICE).

Releases up to and including v0.4.0 and the untagged versions 0.4.1 through 0.5.x
on `main` were published under MIT.
