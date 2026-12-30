# Verifying ballastd (behavior-first)

A runbook for proving ballastd *behaves* correctly end to end: real daemon
process, real HTTP, real CLI, real MCP, real crash. It never touches host
services: the `demo` driver spawns plain argv child processes (no cgroups) and
reports constant synthetic memory, and the daemon binds loopback only.

## 0. Gate: static checks and the automated suite

```sh
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy src tests
.venv/bin/pytest -q                       # includes tests/test_e2e_daemon.py
.venv/bin/pytest -q tests/test_e2e_daemon.py -v   # E2E only
```

`tests/test_e2e_daemon.py` automates every step below. Run the manual steps
when changing the API, CLI, MCP or recovery code, or when the suite fails.

## 1. Start a demo daemon on a scratch state dir

```sh
WORK=$(mktemp -d)
cat > "$WORK/ballastd.toml" <<EOF
state_dir = "state"
[daemon]
driver = "demo"
sweep_interval_s = 0.5
reap_interval_s = 1.0
[topology]
[[topology.pools]]
id = "unified"
kind = "unified"
capacity_bytes = "64GiB"
floor_bytes = "4GiB"
[[topology.domains]]
id = "host"
kind = "host"
pool = "unified"
[[workloads]]
name = "alpha"
charges = { host = "20GiB" }
[workloads.launch]
argv = ["$(command -v python3)", "-c", "import time; time.sleep(600)", "ballast-verify"]
EOF
ballast config check "$WORK/ballastd.toml"
ballast serve --config "$WORK/ballastd.toml" --demo --port 17433 --uds "$WORK/sock" &
export BALLAST_URL=http://127.0.0.1:17433
```

Expect: `ballastd ... listening on http://127.0.0.1:17433, unix:... (driver=demo, ...)`.

## 2. Behaviors to observe

| Behavior | Command | Expected |
| --- | --- | --- |
| Liveness / readiness | `curl -s $BALLAST_URL/health; curl -s $BALLAST_URL/ready` | `ok`; `ready: true` with recovery/store/orchestrator/admission/probe_sweep/background/reaper checks (`admission` fails while draining or after `drain --close`) |
| Strict validation | `curl -s -XPOST $BALLAST_URL/plan -H 'content-type: application/json' -d '{"workload":"alpha","dryRun":true}' -w '%{http_code}'` | `422`, `error.code = validation_error`, `loc` ends in `dryRun` |
| Dry-run plan | `ballast plan alpha --json` | `feasible: true`; `ballast status --json` shows no workloads |
| Lease wrapper | `ballast run alpha --owner me -- python3 -c 'import os;print(os.environ["BALLAST_LEASE_ID"])'` | prints `lease-…`, exit 0, `released` on stderr; `GET /leases` empty |
| Standing lease | `ballast lease acquire alpha --ttl never --json`, `ballast lease list`, `ballast lease release <id>` | `lease.state = running`, `expires_in_s: null`; list shows `expires_in=never`; release reports `stopped` |
| Readiness | add `[workloads.readiness] kind = "tcp"` + `port = <unused port>` to a profile, then `ballast lease acquire` it | `ballast status` shows it `starting` with `readiness: … ConnectionRefusedError`; exit 6 `start_failed` at `startup_timeout_s`, debt back to 0 |
| Audit log | daemon stderr | one `ballastd.audit event=…` line per lease/reservation/workload transition, eviction and drain; `reservation.*` lines carry `attribution`, `observed_available`, `debt`, `reserved`, `reservation_debt`, `observed_headroom`, `headroom` and `floor` (also at the default `--log-level warning`) |
| Unix socket | `ballast status --uds "$WORK/sock"` | same status over UDS (socket mode 0600) |
| Reservation | `ballast reserve 30GiB --label verify -- sh -c 'echo $BALLAST_RESERVATION_ID; ballast status'` | prints `rsv-…` and that it is unattributed (the demo driver measures nothing), status shows `reserved=30.00GiB`, `reservation_debt=30.00GiB`, `observed_headroom=` 30 GiB above `headroom=`, the conservative-bound note and the reservation; afterwards `released` on stderr, `GET /reservations` empty |
| Reservation vs leases | `ballast reserve 50GiB` (hold), then `ballast plan alpha` | plan infeasible (exit 1) until the reserve process gets SIGINT/SIGTERM |
| Attributed reservation | with `driver = "process"` on Linux: `ballast reserve 2GiB -- CMD` where CMD allocates 1 GiB and sleeps, then `ballast status` | `attributed rsv-… to …/ballast-reserve-….scope` on stderr; `used=` about 1 GiB, `reservation_debt=` about 1 GiB, no note; on a GB10 a `cudaMalloc` of 1 GiB gives the same |
| Browser protection | `curl -s -o /dev/null -w '%{http_code}' -XPOST -H 'Origin: https://evil.example' $BALLAST_URL/drain`; again with `-H 'Host: evil.example'` instead | `403` both times, nothing drained |
| Web GUI | open `$BALLAST_URL/ui` in a browser with its console open; start `alpha`, make a reservation, then press Drain | the page shows `Live`, the pool bar follows each step, Drain asks first and then empties both tables; no Content-Security-Policy errors. With tokens (section 3) it asks for one, and a read token gets a "read-only" message on Start |
| Sweep health | `ballast status --json \| jq '.last_sweep_age_s, .last_sweep_error, .sweep_stale'` | a small number, `null`, `false` |
| Drain | `ballast run alpha -- sleep 600 &` then `ballast drain` | `drain: ok`, the lease released and its workload stopped (verified); exit 1 if anything stayed charged |
| MCP stdio | `printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \| ballast mcp --transport stdio` | twenty tools, each `additionalProperties: false` |
| MCP HTTP | `curl -s -XPOST $BALLAST_URL/mcp -H 'content-type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_status"}}'` | `result.isError: false` |

## 3. Auth and bind safety

```sh
ballast serve --config "$WORK/ballastd.toml" --demo --host 0.0.0.0; echo "exit=$?"
```

Expect exit `2` and `refusing to bind non-loopback address` **before** any
state is created. Never actually expose a verification daemon on a LAN.

With tokens (`BALLASTD_READ_TOKEN`, `BALLASTD_MUTATE_TOKEN`, ≥16 chars):
no token → `401`, wrong token → `401`, read token on `POST /leases` → `403`,
mutate token → `201`. `GET /health` stays open. MCP: a read token calling
`acquire_lease` gets JSON-RPC error `-32001` (HTTP 403).

## 4. Crash, kill, restart

```sh
ballast run alpha --owner survivor &          # holds the lease
kill -9 <daemon pid>                          # crash the daemon, not the workload
ballast state check "$WORK/state/ballastd.db" # WAL store valid while the daemon is down
ballast status --state "$WORK/state/ballastd.db"
ballast serve --config "$WORK/ballastd.toml" --demo --port 17433 &
ballast status --json | jq '.recovery, .pools[0].debt_bytes, .leases'
```

Expect: recovery outcome `adopted` for the live workload (`stopped`/`failed`
for one whose process died while the daemon was down), the pool debt equals
exactly the surviving charges (no leak, no double charge), the lease is still
held, `inconsistent: null`, `/ready` is 200. Releasing then returns headroom
to the full `64GiB`.

## 5. Read-only host tools

```sh
ballast init --detect > "$WORK/detected.toml" && ballast config check "$WORK/detected.toml"
ballast doctor --json --config "$WORK/detected.toml"
```

`init --detect` emits a config that passes `config check`; `doctor` reports
memory/GPU, PSI, cgroup v2, dmem, delegation and config checks, exits `0`
(no failures) or `1`, and writes nothing.

## 6. Onboarding without host changes

```sh
ballast init --detect -o "$WORK/onboard/ballastd.toml"
ballast doctor --json --config "$WORK/onboard/ballastd.toml" | jq '.checks[] | select(.name == "cgroup_delegation")'
ballast service print --config "$WORK/onboard/ballastd.toml" > "$WORK/ballastd.service"
systemd-analyze verify "$WORK/ballastd.service"
ballast service install --dry-run --json --config "$WORK/onboard/ballastd.toml"
ballast service print --platform launchd --config "$WORK/onboard/ballastd.toml" | plutil -lint - 2>/dev/null || true
ballast mcp config --client codex --transport streamable-http
```

On a host with systemd user delegation, `init --detect` writes
`cgroup_parent = "auto"` and `doctor` reports `cgroup_delegation: ok` for
`…/app.slice/ballastd.service/workloads`. The unit has `Delegate=yes`,
`DelegateSubgroup=supervisor` and `KillMode=process`, and `systemd-analyze
verify` accepts it. The dry run reports `"written": false` and lists the
`systemctl --user` commands without running them. The launchd plist parses,
using `plutil` on macOS. The MCP snippet references `BALLASTD_TOKEN` and never
contains a token value.

Bearer-token file (`serve --env-file`, what the launchd plist uses):

```sh
umask 077; printf 'BALLASTD_MUTATE_TOKEN=%s\n' "$(openssl rand -hex 24)" > "$WORK/tokens.env"
ballast service print --platform launchd --config "$WORK/onboard/ballastd.toml" \
  --env-file "$WORK/tokens.env" | grep -c "$(cut -d= -f2 "$WORK/tokens.env")"   # 0
chmod 644 "$WORK/tokens.env"
ballast serve --config "$WORK/onboard/ballastd.toml" --fake --env-file "$WORK/tokens.env"; echo $?  # 2
```

The plist's `ProgramArguments` end with `--env-file <path>` and contain no
token. `serve` refuses the group/world-readable file with exit `2`
(`env_file_invalid`, "chmod 600"), as it does a symlink, a non-regular file, a
file owned by another user, an unknown key or a variable also set in the
environment; no message contains a token value. On macOS, `init --detect`
writes `driver = "process"` and `doctor --config` on it exits `0`.

## 7. Clean up

```sh
kill %1 %2 2>/dev/null; pkill -f ballast-verify; rm -rf "$WORK"
```

Only processes carrying your own marker argument (`ballast-verify`) should be
signalled.

## 8. AMD GPUs (pending hardware verification)

Per-process VRAM and GTT on Linux AMD GPUs is covered by `tests/test_amd_usage.py`
with synthetic `/proc`, sysfs and `amd-smi` output only. **Nobody has run it on a real
AMD GPU yet.** To verify it on one (Linux 5.19 or later, `driver = "process"`, a
`vram` pool with `device = "amd:<N>"`, N from `/sys/class/drm/card<N>`):

| Check | How | Expected |
| --- | --- | --- |
| Raw source | `grep -h ^drm- /proc/<pid>/fdinfo/*` of a process using the GPU | `drm-driver: amdgpu`, `drm-pdev`, `drm-client-id` and `drm-memory-vram`; the same client id on several descriptors |
| Compute memory is included | allocate 4 GiB with HIP, then repeat | `drm-memory-vram` of one client rises by about 4 GiB, and `drm-shared-vram` (if printed) doesn't |
| Attribution | `ballast reserve 6GiB --pool <vram pool> -- CMD` where CMD holds 4 GiB of VRAM, then `ballast status` | `reservation_debt=` about 2 GiB; `headroom=` the same before and after CMD allocates |
| GTT | the same with pinned host memory (`hipHostMalloc`) in the RAM pool | usage about the pinned size, not twice that |
| Fallback | run CMD as another user | a warning that AMD usage is incomplete, unless `amd-smi` can see the process; the charge stays held and sweeps keep succeeding |
| `amd-smi` format | `amd-smi process --json; amd-smi list --json` | `process_list[].process_info.memory_usage.{vram_mem,gtt_mem}` as `{"value", "unit"}`; `gpu` and `bdf` |

## 9. Linked machines and sign-in

Needs the extra `ballastd[links]` (in a checkout: `.venv/bin/pip install -e ".[dev,links]"`).
The automated tests are `tests/test_links.py`, `tests/test_machines_api.py` and
`tests/test_signin.py`; the service, supervisor and Windows task are covered by
`tests/test_service.py`, `tests/test_supervisor.py` and `tests/test_windows_task.py`.

Two scratch daemons on loopback, which never launch anything:

```sh
TWO=$(mktemp -d)
for m in a b; do ballast init --detect --driver fake -o "$TWO/$m/ballastd.toml"; done
unset BALLAST_URL BALLAST_UDS BALLAST_TOKEN BALLASTD_TOKEN BALLASTD_READ_TOKEN BALLASTD_MUTATE_TOKEN
ballast serve --config "$TWO/a/ballastd.toml" --fake --port 17451 &
ballast serve --config "$TWO/b/ballastd.toml" --fake --port 17452 &
```

| Behavior | How | Expected |
| --- | --- | --- |
| Share | On `:17452/ui`, Settings > Machines > Share this machine, address `127.0.0.1`, port `17460` | An invitation and a key; no restart needed |
| Add | On `:17451/ui`, Settings > Machines > Add a machine, paste, name it | "Waiting for approval", and the same dashboard key on both |
| Approve | On `:17452/ui`, allow viewing, then full control | `:17451` shows a tab for the machine; with viewing only, its controls are off |
| Two ways | On `:17451/ui`, open the map, **Make it two-way**, then add the offer on `:17452/ui` | A line with both directions; each dashboard shows the other machine |
| Unlink | **Unlink** on one of them, then pair again | Both directions end at once, on both sides |
| Offline | Stop daemon `b` | The machine shows as not running, keeps its last figures, controls off |
| Revoke | Restart `b`, revoke the dashboard there | "Access revoked" on `a` |
| Command line | `ballast link --directory "$TWO/b/links" listen 127.0.0.1 17460`, restart `b`, `invite`; then `ballast link --directory "$TWO/a/links" connect 127.0.0.1 17460 --name b --fingerprint <fp>` with the short code, `ballast link --directory "$TWO/b/links" approve <fp>` | `ballast link --directory "$TWO/a/links" list` shows the target |

With tokens, check the tray sign-in by hand: "Open dashboard" shows the same six-digit number in
the page and in the tray; Cancel signs nothing in; the address bar never holds a token.

`ballast service print --platform systemd|launchd|taskscheduler` renders each definition
without installing it. None contains a token.

Then `kill %1 %2; rm -rf "$TWO"`.

## 10. Benchmark and tuning

Against the daemon of section 1 (start it again if you cleaned up). Give it a scratch output folder and a low share of time, so that
`tune` is likely to propose a change. `--set` would not do: the daemon applies from its own folder.

```sh
ballast advanced set bench_output_dir="$WORK/bench" tune_sweep_percent=0.1 --url "$BALLAST_URL"
ballast bench --url "$BALLAST_URL"
ballast tune --url "$BALLAST_URL"
ballast tune --apply --url "$BALLAST_URL"
ballast advanced reset sweep_interval_s --url "$BALLAST_URL"
```

Expect: `bench` exits 0 and names a folder in `$WORK/bench` with `raw.jsonl`, `result.json` and `daemon.log`; `tune` changes nothing;
`tune --apply` reports each change, and `ballast advanced show` then says `changed here` for it. "no setting needs a change" is also a
correct answer. No private daemon is left running.

