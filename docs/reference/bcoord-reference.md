# Reference: bcoord (`ballastd-coord`)

`bcoord` is an optional, zero-dependency CLI package in `packages/coord` that coordinates
CPU priority, opt-in memory checks, cooperative benchmarks, and background jobs on a single
machine. It works standalone or alongside `ballastd`.

For design rationale, see [ADR 0011](../decisions/0011-coord-add-on.md) and
[ADR 0017](../decisions/0017-bcoord-scheduling-and-coordination.md).

## Commands

| Command | Summary | Platforms |
| --- | --- | --- |
| `bcoord enable [--skill claude-code\|codex]` | Write default `~/.config/bcoord/config.toml` (and optional agent skill) to activate `bcoord`. | Linux, macOS, Windows |
| `bcoord disable` | Remove `config.toml` so `bcoord run` reverts to pass-through mode. | Linux, macOS, Windows |
| `bcoord status [JOB_ID]` | Show detected platform backend, class settings, active jobs, or one submitted job's record. | Linux, macOS, Windows (single-job status on Linux/macOS) |
| `bcoord run [OPTIONS] -- CMD [ARG...]` | Run `CMD` under a scheduling class (`batch`, `latency`, or `benchmark`) with optional memory/CPU constraints. | Linux, macOS, Windows |
| `bcoord checkpoint` | Called inside a running `batch` job to pause cooperatively if a `benchmark` is waiting. | Linux, macOS, Windows |
| `bcoord submit [OPTIONS] -- CMD [ARG...]` | Start a job in the background (outliving the shell) and print its job ID immediately. | Linux, macOS |
| `bcoord jobs [--mine]` | List submitted jobs (`--mine` filters to the current thread). | Linux, macOS |
| `bcoord wait JOB_ID [--timeout S]` | Wait for a submitted job to finish. | Linux, macOS |
| `bcoord output JOB_ID [--bytes SIZE]` | Print the tail of a submitted job's captured output. | Linux, macOS |
| `bcoord cancel JOB_ID [--force]` | Request cancellation (graceful, then forced after `jobs.grace_s`). `--force` is required to cancel another thread's job. | Linux, macOS |
| `bcoord config get` | Print all settings, noting defaults for any that differ. | Linux, macOS, Windows |
| `bcoord config set KEY VALUE` | Atomically update one key in `config.toml` while preserving comments. | Linux, macOS, Windows |
| `bcoord config reset KEY` | Reset one key to its built-in default. | Linux, macOS, Windows |

### Common options for `run` and `submit`

- `--class latency|batch|benchmark` (default: `batch`)
- `--mem SIZE`: wait until `SIZE` (e.g. `512M`, `2G`, `4GiB`; powers of 1024) is available.
  Delegates to `ballast reserve --no-evict` when `ballastd` is running and `ballast` is on
  `PATH`; otherwise checks host free memory minus `memory.headroom` and other `bcoord` jobs'
  unallocated promises. If the free memory cannot be read then, the job waits and gives up with
  exit code `75`.
- `--cpus N`: hard CPU limit (only allowed when `limits.allowed = true`; refused on Windows
  and `fallback-nice`).
- `--label TEXT`: display label stored instead of the program name (never put secrets here).
- `--max-wait SECONDS`: override `wait.longest_s` (`0` = do not wait).
- `--thread ID` / `--run-id ID`: caller identity claims (1–512 printable ASCII characters
  without spaces).

### Additional options for `submit`

- `--key KEY`: idempotency key (1–256 printable characters). Repeated submissions with the
  same key, command, options, and directory return the existing job ID; mismatched options
  are refused.
- `--wake`: run `jobs.wake_command` when the job finishes.
- `--notify CMD`: run an executable (argv-only, no shell) on completion with job JSON on
  stdin and `BCOORD_JOB_ID`, `BCOORD_NAME`, `BCOORD_STATE`, `BCOORD_EXIT_CODE`, and
  `BCOORD_THREAD` in the environment.
- `--webhook URL`: `POST` job JSON on completion (loopback-only unless
  `jobs.webhook_remote = true` with HTTPS; redirects are never followed).

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success (or command exited `0`; for `bcoord wait`, job reached `succeeded`). |
| `75` | `bcoord run` waited longer than `--max-wait` / `wait.longest_s` and started nothing. |
| `124` | `bcoord wait` timed out while the job was still `queued` or `running`. |
| `127` | Command not found. |
| *other* | For `bcoord run`, the wrapped command's own exit code. |

## Submitted job states

| State | Meaning |
| --- | --- |
| `queued` | Waiting for benchmark turn or memory. |
| `running` | Command has started. |
| `succeeded` / `failed` | Command exited; `exit_code` records its status. |
| `cancelled` | Ended by `bcoord cancel`. |
| `gave_up` | Exceeded `--max-wait` before starting. |
| `lost` | Supervisor exited unexpectedly; final command outcome is unknown. |

A job stays in `queued` or `running` while `bcoord` cannot tell what of it still runs. Its
`reason` is then:

| Reason | Meaning |
| --- | --- |
| `ps_unavailable` | `ps` could not be run, timed out or failed. `bcoord` keeps trying and records the command's exit code once `ps` answers. |
| `environment_unreadable` | The supervisor is gone and the environment of a process in the job's session cannot be read. That process is not signalled. The job becomes `lost` once it has ended. |

## Configuration (`~/.config/bcoord/config.toml`)

Override base directories with `XDG_CONFIG_HOME` and `XDG_STATE_HOME`.

| Key | Default | Allowed / Notes |
| --- | --- | --- |
| `weights.latency` | `300` | Integer `1` to `10000` (Linux systemd `CPUWeight`). |
| `weights.batch` | `35` | Integer `1` to `10000`. |
| `weights.benchmark` | `300` | Integer `1` to `10000`. |
| `memory.headroom` | `"2G"` | Size string (`K`/`M`/`G`/`T`, base 1024); used when `ballastd` is not running. |
| `wait.longest_s` | `900` | Non-negative seconds before giving up (exit `75`). |
| `limits.allowed` | `false` | `true` or `false`; enables `--cpus N`. |
| `macos.batch` | `"utility"` | `"utility"`, `"background"`, or `"nice"`. |
| `jobs.keep_s` | `259200` | Seconds to retain finished submitted job records (3 days). |
| `jobs.keep_finished` | `200` | Maximum finished submitted jobs retained. |
| `jobs.active` | `32` | Maximum concurrent queued/running submitted jobs. |
| `jobs.output` | `"8M"` | Maximum tail output retained per submitted job. |
| `jobs.shown` | `"64K"` | Default bytes shown by `bcoord output`. |
| `jobs.wait_s` | `60` | Default timeout for `bcoord wait`. |
| `jobs.grace_s` | `10` | Grace period before forcing a cancelled job or leftover processes. |
| `jobs.end_leftovers` | `true` | Terminate leftover processes in the job's session after the command exits. |
| `jobs.thread_env` | `"T3CODE_THREAD_ID"` | Env var name(s) checked for thread identity; secret-like names are refused. |
| `jobs.wake` | `false` | Whether `submit` enables `--wake` by default. |
| `jobs.wake_command` | `"t3 thread send {thread} {message}"` | Command template run by `--wake`. |
| `jobs.notify` | `""` | Default completion hook command (empty = none). |
| `jobs.webhook` | `""` | Default completion webhook URL (empty = none). |
| `jobs.webhook_remote` | `false` | Allow non-loopback `https://` webhooks. |
| `jobs.notify_attempts` | `3` | Retry count for failed notifications. |
| `jobs.notify_timeout_s` | `20` | Timeout per notification attempt in seconds. |
| `jobs.notify_pause_s` | `2` | Pause between notification retries in seconds. |

## Platform backends

| Capability | `linux-cgroup` | `macos-qos` | `windows-priority` | `fallback-nice` |
| --- | --- | --- | --- | --- |
| `batch` priority | Low `CPUWeight` + `nice 19` | `utility` QoS (or `background`/`nice`) + `nice 19` | Below-normal priority | `nice 19` |
| `latency` / `benchmark` | High `CPUWeight` | Default QoS | Normal priority | Normal priority |
| `--mem`, benchmarks, checkpoints | Yes | Yes | Yes | Yes |
| `--cpus` (when `limits.allowed = true`) | Cgroup CPU quota | Periodic process-group pause/resume | Refused | Refused |
| `submit` / `jobs` / `wait` / `output` / `cancel` | Yes | Yes | Not supported | Yes (POSIX) |

## Files on disk

- Config: `~/.config/bcoord/config.toml`
- Active job lock files: `~/.local/state/bcoord/` (mode `0700` on POSIX; holds class,
  program name or `--label`, memory, PID — never arguments or environment).
- Submitted jobs: `~/.local/state/bcoord/async/<job_id>/` (job record without secrets +
  captured tail output up to `jobs.output`).
