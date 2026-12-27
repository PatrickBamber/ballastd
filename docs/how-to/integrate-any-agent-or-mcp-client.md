# How to integrate any agent or MCP client

`ballastd` and `bcoord` are harness-agnostic. Any coding agent, orchestrator, script, or
MCP-compatible client can coordinate memory and CPU through standard interfaces:

- **MCP (JSON-RPC 2.0)** over stdio or streamable HTTP (`ballast mcp`)
- **MCP for submitted jobs** over stdio (`bcoord mcp`)
- **CLI** (`ballast` and `bcoord`)
- **Local HTTP API** (`http://127.0.0.1:7433` or Unix domain socket)

For ready-made client marketplace plugins (Claude Code, Codex, ChatGPT), see
[docs/PLUGINS.md](../PLUGINS.md).

---

## 1. Connect an MCP client

### Local stdio transport (recommended for single-machine agents)

Start the daemon (see [Setup guide](../SETUP.md)) and generate a generic MCP client entry:

```sh
ballast mcp config --client generic --transport stdio
```

The command to configure in any MCP host is `ballast mcp` (with `--transport stdio`, the
default). It automatically discovers the local daemon endpoint and token from
`~/.config/ballastd/ballastd.{toml,env}` or `BALLAST_*` environment variables.

Verify the connection by having the client call `get_status` (read-only).

### Streamable HTTP transport (shared endpoint)

When multiple agents or a remote tool share one MCP endpoint:

```sh
ballast mcp --transport streamable-http
```

Or mount `/mcp` directly on the daemon when configured. When using a shared HTTP endpoint,
the MCP server does **not** read its own process environment for caller identity — each
caller should pass `identity` explicitly in `reserve_memory` calls.

---

## 2. Standard agent workflow for managed workloads

When your agent needs a configured model or service (for example `chat` or `whisper`):

1. **Dry-run first:** call `plan_workload` (`{"workload": "chat"}`). Check `admissible`,
   remaining headroom, and `victims` before disrupting other work.
2. **Acquire a lease:** call `acquire_lease` (`{"workload": "chat", "owner": "agent-1", "ttl_s": 3600}`).
   The call blocks until the workload's readiness probe passes (or returns a structured tool
   error if refused).
3. **Use the service** at its configured loopback endpoint.
4. **Release when done:** call `release_lease` (`{"lease_id": "...", "owner": "agent-1"}`).

If another workload evicts your lease while you are using it, `renew` or `release` returns
`lease_evicted` with `reason`, `evicted_for`, and `retry_after_s` so the agent can back off
instead of thrashing.

---

## 3. Standard workflow for external memory-heavy jobs

When an agent runs a build, test suite, training script, or renderer that `ballastd` does
not launch:

### Over MCP

1. Call `reserve_memory` with `size` (e.g. `"8GiB"`), `owner`, optional `wait_s` (up to 60 s
   to wait for room instead of polling `get_status`), and optional `identity` (`thread_id`,
   `run_id`, `job_id`, `command`). Pass `evict: false` if the job should never evict loaded
   models.
2. If you know the job's cgroup path or PID, pass it so `ballastd` measures actual usage
   instead of holding the full reservation conservatively.
3. Renew long-running reservations with `renew_reservation`.
4. Always call `release_reservation` when the job finishes. Success returns the
   `reservation_id`, `released: true` and `status: "released"`. An unknown or expired
   reservation returns an error.

The `reserve_memory` reply includes `waited` and `wait_ms` for time spent waiting for
room, including eviction. With stdio, keep the session open while the job runs.
The proxy holds an authenticated connection to the daemon. When it closes, the daemon
releases that session's reservations, including any admitted during disconnect.
This also works if the proxy is killed. It does not end with the daemon: after a daemon
restart, reservations made before it stay until they are released or their TTL passes, and
new ones get a new session. If cleanup fails, the TTL applies too. Use `ballast reserve` for a job
that outlives the agent's session. With a daemon on another computer or an older one, the proxy
says on stderr that only the TTL applies, also through an SSH tunnel. After stdin ends, calls still running
get up to 10 seconds; then the proxy says so on stderr and exits with code 1.

### Over the shell (`ballast reserve` or `bcoord run`)

If your agent has shell access, wrapping the command is simpler and guarantees release on
exit:

```sh
ballast reserve 8GiB --no-evict -- pytest -q
```

Or, to also get soft CPU priority and cooperative benchmark coordination:

```sh
bcoord run --mem 8G -- pytest -q
```

---

## 4. Ask before you spawn workers

A harness that runs workers in parallel can ask how many more fit in memory now. Use `get_headroom_recommendation` over MCP,
`ballast headroom --json` in a shell, or `GET /headroom`. Then loop:

1. **Ask.** Pass `per_worker_mib` if you know how much one worker needs.
2. **Obey `scale_action`.** On `scale_up`, spawn up to `recommended_additional_workers`. On `hold`, spawn nothing and ask
   again later. On `scale_down`, spawn nothing and end workers down to `safe_total_concurrency`.
3. **Reserve.** Call `reserve_memory` for each worker, with its `pid` if known, and release it when the worker ends.
4. **Ask again.**

The answer reserves nothing, so others can take the room. A worker without a reservation is not in `active_workers`. It is
advice about memory only: CPU load is not an input, because the daemon does not sample it for decisions, and VRAM is not
counted. See [the reference](../REFERENCE.md#room-for-more-workers).

---

## 5. Propagate caller identity from any harness

`ballastd` and `bcoord` attach caller identity claims (`thread_id`, `run_id`, `job_id`) so
operators can see which agent or task holds each reservation.

Any harness can pass these claims in three ways:

1. **Standard `ballastd` environment variables** (checked first by every `ballast` client):
   - `BALLAST_OWNER_THREAD`
   - `BALLAST_OWNER_RUN`
   - `BALLAST_OWNER_JOB`
   - `BALLAST_OWNER_COMMAND` (program name only, never path or arguments)
2. **Explicit CLI flags or MCP fields:**
   - `ballast reserve 4GiB --thread my-thread-42 --run-id run-7 --job-id job-3 -- ...`
   - `bcoord run --thread my-thread-42 --run-id run-7 --mem 4G -- ...`
3. **Custom harness environment variables** configured once in `[ownership]` (and
   `jobs.thread_env` in `bcoord`):
   ```sh
   ballast ownership set thread_env=MY_HARNESS_THREAD_ID run_env=MY_HARNESS_RUN_ID
   bcoord config set jobs.thread_env MY_HARNESS_THREAD_ID
   ```

Remember: `identity` is an unverified display/audit claim, never an access-control key.

---

## 6. Run long jobs without blocking an agent turn (Linux and macOS)

For long builds or test suites, use `bcoord submit` with a completion hook instead of
blocking a shell call:

- **Command hook (`--notify`):** runs any executable (argv-only, no shell) with the job
  record as JSON on stdin and `BCOORD_JOB_ID`, `BCOORD_JOB_NAME`, `BCOORD_JOB_STATE`,
  `BCOORD_JOB_EXIT_CODE`, and `BCOORD_JOB_THREAD` in the environment.
- **Webhook (`--webhook`):** sends the same JSON via `POST` to a loopback URL (or an HTTPS
  remote URL if `jobs.webhook_remote = true`).
- **Wake command (`--wake`):** runs `jobs.wake_command` with `{thread}`, `{message}`
  and `{id}` substituted. Set `jobs.wake_command` to match your harness's CLI, or choose a preset
  with `jobs.harness` (`t3-code`). If nobody can be woken, the job still starts and `submit` says so.
- **Polling:** `bcoord wait ID --timeout 60` works with every harness and needs no setting.

```sh
bcoord submit --mem 4G --key build-main --notify /path/to/on-done -- make -j8
```

Use `--key` to make submissions idempotent across agent retries.

An agent without a shell can use `bcoord mcp` (stdio). It looks at jobs, waits for them and cancels
them; it starts commands only with `bcoord mcp --allow-submit`. `bcoord skill` prints instructions
for the agent. See the [package README](../../packages/coord/README.md#any-agent-harness) and
[ADR 0020](../decisions/0020-harness-adapters.md).
