# Memory guard reference

The guard watches how short of memory the host is, finds heavy process trees, and holds back
commands started with `ballast guard`. For tasks, see
[How to guard heavy work](../how-to/guard-heavy-work.md). Its memory figures never enter the
ledger. Three settings do reach declared workloads: `declared_action` (stop one at the
critical level), `start_psi_percent` (hold back starts on a stalling Linux host) and
`scope_limit_percent` (meant as a hard limit of the kernel on Linux;
in this version nothing passes it to the drivers yet, so it has no effect).

## Where a setting comes from

The first of these that names it wins:

1. a change made while the daemon ran (`ballast guard set`, `POST /settings/guard`), kept in
   `<state_dir>/guard.json`;
2. `[guard]` in `ballastd.toml`;
3. the default below.

`ballast guard reset NAME` removes a saved change. Sizes take bytes or IEC quantities
(`512MiB`). A critical threshold may not be calmer than its warning one, and
`scope_limit_percent` is 0 or at least 100.

## Settings

### What it does

| Name | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `enabled` | true | true, false | Look for heavy work that nobody declared, and decide about guarded launches. When off, nothing is watched, lowered or paused. |
| `unmanaged_action` | deprioritise | observe, deprioritise, pause, stop | What may be done to heavy work that was started without ballastd, from the warning level on. Pausing and stopping are your choice. Stopping needs the critical level. |
| `guarded_action` | pause | observe, deprioritise, pause, stop | The same for commands started with ballast guard. |
| `declared_action` | observe | observe, idle, stop | observe leaves them alone; idle stops one that nothing uses; stop also stops the least important one that may be evicted. |
| `act_on` | test_runner, compiler | list of test_runner, model_server, vm, node, compiler | The others are only shown. Node is left out because coding agents run on it. |
| `renice` | false | true, false | Lowers the CPU priority further. On Linux and macOS an ordinary user cannot undo it. |

### Guarded launches and limits

| Name | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `admission` | true | true, false | ballast guard waits while memory is short or too much is running. |
| `max_guarded` | 2 | 1 to 64 | How many commands started with ballast guard may run at the same time. |
| `max_workers` | 4 | 1 to 256 | The most test workers or compiler jobs that one guarded launch gets. |
| `max_workers_total` | 8 | 1 to 1024 | The most workers that all guarded launches get together. |
| `worker_bytes` | 256 MiB | 16 MiB to 256 GiB | What one worker is expected to need until it is measured. |
| `memory_budget_percent` | 50 | 1 to 100 | The share of RAM that guarded launches may take together. |
| `ticket_ttl_s` | 30 | 5 to 3600 | A guarded launch that sends no sign of life for this long gives its place back. |
| `scope_limit_percent` | 0 | 0 to 1000 | Linux only: the most memory a workload may take, as a share of what it declares. The kernel ends processes of one that needs more. 0 sets no limit. |

### Thresholds

| Name | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `warning_available_percent` | 15 | 0 to 90 | Available RAM as a share of all RAM. |
| `critical_available_percent` | 7 | 0 to 90 | The same for the critical level. |
| `warning_swap_percent` | 25 | 0 to 1000 | Used swap as a share of RAM. It counts only while available RAM is below twice the warning share, as old swap alone harms nobody. |
| `critical_swap_percent` | 60 | 0 to 1000 | The same for the critical level. |
| `warning_compressor_percent` | 50 | 1 to 100 | How full the memory compressor of macOS is. At 100% the system can hang. |
| `critical_compressor_percent` | 75 | 1 to 100 | The same for the critical level. |
| `warning_commit_percent` | 10 | 0 to 90 | What is left of the commit limit of Windows (RAM plus page files), as a share. |
| `critical_commit_percent` | 5 | 0 to 90 | The same for the critical level. |
| `warning_psi_percent` | 10 | 0.1 to 100 | Share of the last 10 s in which some work of a Linux host waited for memory. |
| `critical_psi_percent` | 10 | 0.1 to 100 | Share of the last 10 s in which all work waited for memory. |
| `warning_swap_disk_bytes` | 10 GiB | 0 to 1048576 GiB | Free space where macOS puts its swap files. It counts under the same condition as swap. |
| `critical_swap_disk_bytes` | 4 GiB | 0 to 1048576 GiB | The same for the critical level. |
| `kernel_level` | true | true, false | The kernel's own warning and critical levels count too. |
| `start_psi_percent` | 25 | 0.1 to 100 | Share of the last 10 s in which some work of a Linux host waited for memory. Needs psi_guard in [daemon]. |

### Pace

| Name | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `clear_margin_percent` | 20 | 0 to 100 | A level ends only when every figure is better than its threshold by this share. |
| `clear_s` | 10 | 0 to 3600 | A level ends only after that lasted this long without a break. |
| `interval_s` | 2 | 0.2 to 60 | Time between two looks at the host. |
| `action_gap_s` | 4 | 0 to 600 | It pauses, resumes or stops one tree, then waits this long to see what that does. |
| `max_pause_s` | 120 | 1 to 86400 | After this a paused tree runs again, and another one takes its turn. |
| `stop_after_s` | 20 | 0 to 3600 | The critical level has to last this long before anything is stopped. |

### What is matched

| Name | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `min_tree_bytes` | 256 MiB | 0 to 1048576 GiB | Smaller process trees are left alone. |
| `test_runner_names` | pytest, py.test, tox, nox, jest, vitest | up to 48 program names, small letters, * at the end allowed | Programs, or modules after python -m, that run tests. |
| `model_server_names` | ollama, llama-server, ollama_llama_server, llama-cli, vllm, mlx_lm*, lmstudio, koboldcpp*, text-generation-launcher | up to 48 program names, small letters, * at the end allowed | Programs that serve models. |
| `vm_names` | limactl, colima, qemu-system-*, vfkit, krunkit, com.apple.virtualization.virtualmachine, com.docker.backend, com.docker.virtualization, vmmem, vmmemwsl, vmwp | up to 48 program names, small letters, * at the end allowed | Programs that run a virtual machine. |
| `node_names` | node, bun, deno | up to 48 program names, small letters, * at the end allowed | Programs that run JavaScript. |
| `compiler_names` | cargo, rustc, clang*, gcc*, g++*, cc1*, ninja, make, gmake, cl, msbuild, swift-build, xcodebuild | up to 48 program names, small letters, * at the end allowed | Programs that compile, or start compilers. |
| `protected_names` | (none) | up to 48 program names, small letters, * at the end allowed | Programs whose trees are only ever shown. System programs, other users' processes and ballastd itself are never touched, whatever is set here. |

### Log

| Name | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `log_max_bytes` | 16 MiB | 1 MiB to 1 GiB | The most disk space of the log that explains what happened. |
| `log_every_s` | 30 | 1 to 3600 | Under pressure each look is logged. |

## Levels

`normal`, `warning`, `critical`. A level rises with the first reading that asks for it and
falls only after `clear_s` of readings that are better than the threshold by
`clear_margin_percent`. After 15 s without a reading the level is unknown: nothing new is
paused or lowered, everything paused resumes, and one guarded launch is admitted at a time.

## Commands

| Command | Does |
| --- | --- |
| `ballast guard [--workers N] [--memory SIZE] [--wait S] [--require-daemon] -- CMD…` | Run a command under the caps, once there is room |
| `ballast guard status` | Level, figures, what is held, who waits |
| `ballast guard trees` | The heavy process trees it sees |
| `ballast guard log [--limit 1..1000]` | What it saw and decided, oldest first; 50 by default |
| `ballast guard show` | All settings and where each comes from |
| `ballast guard set NAME=VALUE…` | Change settings while the daemon runs |
| `ballast guard reset [NAME…\|--all]` | Remove saved changes |

All but running a command take `--json`, and all take `--url`, `--uds` and `--token`.

The exit code is the command's own; 4 if it was refused or waited in vain, 127 if it cannot
be started. With `--require-daemon`, 3 if the daemon cannot be reached and 5 if it refuses
the token.

## HTTP

| Route | Scope |
| --- | --- |
| `GET /guard`, `GET /guard/log?limit=1..1000`, `GET /settings/guard` | read |
| `POST /settings/guard`, `POST /guard/tickets`, `POST /guard/tickets/{id}/renew`, `DELETE /guard/tickets/{id}` | mutate |

No route of the guard crosses a link between machines.

## MCP tools

| Tool | Scope |
| --- | --- |
| `get_guard_status`, `get_guard_settings` | read |
| `set_guard_settings` | mutate |

No MCP tool starts a command or takes a ticket.

## What each system can do

| | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Figures | RAM, swap, stall information | RAM, swap, compressor use, free disk for swap, the kernel's level | RAM and commit limit |
| Lower priority | idle I/O class, batch scheduling; niceness only with `renice` | background band; niceness only with `renice` | below-normal priority class (idle with `renice`) |
| Pause | `SIGSTOP`, needs pidfd | `SIGSTOP` | needs the process state change calls of `ntdll`; `ballast guard status` says if they are missing |
| Stop | `SIGTERM`, never `SIGKILL` | `SIGTERM`, never `SIGKILL` | ends the process at once (there is nothing gentler) |
| Pause survives the daemon | yes, so a watchdog process resumes it | yes, so a watchdog process resumes it | no, Windows resumes it itself |

## Limits

- **It cannot free memory by pausing.** A paused process keeps what it holds. Pausing only
  stops its growth; only the end of a process gives memory back.
- **A shell takes a pause for a stop.** If the guard pauses a command of an interactive shell
  on Linux or macOS that was not started with `ballast guard`, the shell reports it as
  stopped and takes the terminal back. Running `fg` or `bg` then continues it.
- **A raised niceness stays.** An ordinary user cannot lower it again on Linux and macOS.
  That is why `renice` is off.
- **Another user's processes, system programs and `ballastd` itself are never touched.**
- **Memory of a tree is an estimate for ranking.** It is never used as a ledger figure.
- **macOS has no handle that stays with one process.** The start time is proven right before
  each signal.
- **Linux container limits are not read.** Inside a container the figures are those of
  `/proc/meminfo`.
- **Work a tool starts elsewhere** (a build server, a container, a daemon of its own) is not
  in the tree of the command.
