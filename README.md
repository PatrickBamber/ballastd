# ballastd

**ballastd** is an agent-first local AI resource manager. The daemon (`ballastd`)
and its command-line client (`ballast`) coordinate which models, speech services
and other heavy workloads may use a machine's memory at the same time, so coding
agents, scripts and humans can start and switch workloads without triggering
out-of-memory kills or memory thrashing.

Status: **v0.2.0 (alpha)**. Interfaces may still change between minor versions.

## What it does

- **Models memory pools explicitly.** Linux unified-memory systems (CPU and
  accelerators sharing one pool) and discrete NVIDIA/AMD GPUs with separate
  VRAM and system RAM pools.
- **Keeps a charge ledger.** Every admitted workload is charged its declared
  memory until its observed usage catches up, so recently started workloads are
  never forgotten by admission decisions.
- **Leases workloads to owners.** Workloads are leased to the agent or client
  that started them; leases are bound to processes/cgroups and released safely
  on exit, failure or daemon restart.
- **Gates startup per memory domain.** A workload only starts once eviction of
  other workloads has actually freed the memory it needs.
- **Guards against thrashing.** Memory pressure (PSI) and refault signals can
  block new admissions before the kernel OOM killer fires.

## Install and quickstart

Requires Linux with cgroup v2 and Python 3.11+. `uv tool install` (or
`pipx install`) puts two equivalent commands on your `PATH`: `ballast` and
`ballastd`.

```sh
uv tool install ballastd        # from a checkout: uv tool install .
ballast init --detect -o ~/.config/ballastd/ballastd.toml   # read-only hardware detection
ballast doctor --config ~/.config/ballastd/ballastd.toml   # read-only health checks
ballast service install         # systemd user service; preview with --dry-run
ballast service status
ballast mcp config --client claude-code   # or codex, cursor, generic
```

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
  example `BALLASTD_MUTATE_TOKEN=...`. Pick another file with `--env-file`.
  launchd has no `EnvironmentFile`, so there `--env-file PATH` (no default) is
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
  uninstalled unless you pass `--force`.
- `install` keeps the unit's `--host`/`--port` consistent with the config's
  `[api]`: a flag equal to the config's value is dropped, and one that differs
  is kept with a note, because local `ballast` clients read the config to find
  the daemon.

macOS status: `ballast` works as a client (`--url` / `BALLAST_URL`), and the
daemon can serve locally with the `fake` driver, which admits and tracks
leases but never launches workloads (`ballast run` still runs your command).
`ballast init` defaults to `fake` there, so `init --detect` -> `doctor
--config` passes. The `process` and `demo` drivers need Linux (`/proc`,
cgroup v2, PSI). `ballast service --platform launchd` renders and installs a
LaunchAgent (`~/Library/LaunchAgents/dev.ballastd.daemon.plist`), generated
with `plistlib` and tested on Linux CI; it has not yet been run on a real Mac.

Windows status: client only. `ballast` installs and runs there for remote
commands (`--url` / `BALLAST_URL`), `init --detect`, `doctor` and
`mcp config`. The daemon, local state-store commands and `ballast service`
exit 2 with `platform_unsupported` instead of running.

## Interfaces

- `ballast` CLI (also installed as `ballastd`): `serve`, `status`, `plan`,
  `run`, `lease acquire|renew|release|list`, `reserve`, `reservations`, `drain`,
  `init --detect`, `doctor`,
  `calibrate`, `config check`, `state check`,
  `service install|uninstall|status|print`, `mcp`, `mcp config`. Most
  commands accept `--json`.
- Local HTTP API on `127.0.0.1:7433` (optional Unix socket). Binding any other
  address requires scoped bearer tokens (`BALLASTD_READ_TOKEN`,
  `BALLASTD_MUTATE_TOKEN`).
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
  `--token-env` wins when set). The env file is read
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
  - ballastd can't tell which memory belongs to a reservation's job, so it holds
    the reservation in full on top of the drop in available memory. See
    [Headroom telemetry](#headroom-telemetry).
  - HTTP: `GET|POST /reservations`, `POST /reservations/{id}/renew`,
    `DELETE /reservations/{id}`.
- `ballast drain [--close]` (`POST /drain`): releases all reservations and
  stops all leased workloads with verified release. It reports anything it
  could not release and then exits 1. `--close` keeps refusing new work (and
  `/ready` reports `admission` not ok) until restart, but only after a clean
  drain: a failed drain leaves the daemon serving. `service uninstall
  --scope system --drain` uses `/etc/ballastd/ballastd.{toml,env}`.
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
labelled `ballastd.workload_id`, reads its memory from the container's own cgroup
(so it is neither missed nor double-counted), stops it with the image's stop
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
Events: `lease.acquire|renew|release|expire`, `reservation.create|renew|release|expire`,
`eviction`, `workload.reserved|starting|ready|stopping|stopped|failed|start_failed`,
`drain.begin|end`. `reservation.*` lines also carry the pool's `observed_available`,
`debt`, `reserved`, `observed_headroom`, `headroom` and `floor` as `pool:bytes`,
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

Agents: start with [AGENTS.md](AGENTS.md) or [llms.txt](llms.txt).
Verification: [docs/verify-ballastd.md](docs/verify-ballastd.md).

## Headroom telemetry

Each pool in `GET /status` and `ballast status --json` reports:

| Field | Meaning |
| --- | --- |
| `capacity_bytes` | Physical size of the pool |
| `observed_available_bytes` | Free memory at the last probe sweep |
| `observed_headroom_bytes` | `observed_available + release_credit - debt`: what is left after managed workloads' outstanding charges, before reservations. Telemetry only |
| `headroom_bytes` | `observed_headroom - reserved`: the conservative bound every admission decision uses |
| `admissible_bytes` | `headroom - floor`: the largest new charge that fits without eviction; negative when headroom is below the floor |

Once a reservation's job allocates its memory, that memory is counted twice in
`headroom_bytes`: it is gone from `observed_available_bytes`, and the reservation
is still subtracted in full. This is deliberate. ballastd can't attribute the
usage of a process it didn't launch, and assuming the job had finished allocating
could admit work that runs the machine out of memory. For example, when a 12 GiB
reservation's job has allocated 10 GiB, `headroom_bytes` is 22 GiB lower than
before and `observed_headroom_bytes` is 10 GiB lower. Without active reservations
the two are equal. `ballast status` adds `observed_headroom=` and a note while
reservations are active.

## Scope

See [SCOPE.md](SCOPE.md) for v0.2.0 boundaries and non-goals.

## Development

Requires Python 3.11+.

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

.venv/bin/pytest                 # unit, Hypothesis property and real-daemon E2E tests
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy                   # strict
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
| `mcp/` | JSON-RPC 2.0 MCP server (stdio and streamable HTTP) |
| `cli.py`, `client.py` | `ballast` CLI and HTTP/Unix-socket client |
| `doctor.py`, `hostsetup.py` | Read-only doctor, `init` config generation, `calibrate` |
| `delegation.py` | `cgroup_parent = "auto"`: delegated cgroup resolution |
| `service.py` | `ballast service`: systemd unit / launchd plist rendering and install |
| `mcp/clientconfig.py` | `ballast mcp config` client snippets |

## License

Apache-2.0. See [LICENSE](LICENSE).
