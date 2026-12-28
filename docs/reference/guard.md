# Memory guard reference

The guard watches how short of memory the host is, finds heavy process trees, and holds back
commands started with `ballast-guard`. For tasks, see
[How to guard heavy work](../how-to/guard-heavy-work.md); for the reasons, see
[ADR 0024](../decisions/0024-active-workload-guard.md).

Its memory figures never enter the ledger. It never changes a declared workload, what a
reservation is attributed to, `ballastd` itself, another user's process or a system program.
The one exception is `declared_action=idle`, which stops idle workloads as
`ballast optimise` would.

## Where it runs

| Where | What it does |
| --- | --- |
| In the daemon | Started with `ballast serve`. It admits guarded launches and watches the host. With the `fake` and `demo` drivers it sees a made-up host only. |
| `ballast-guard watch` | The same loop in the foreground, for a host whose daemon has no guard. It opens no port. |
| Neither | The wrapper alone: it limits workers, waits for memory and counts other wrappers through private files. Nothing is lowered or paused. |

A guard that cannot start never keeps the daemon from serving; its routes then answer
`guard_unavailable`.

## Where a setting comes from

The first of these that names it wins:

1. a change made while the daemon ran (`ballast-guard set`, `POST /settings/guard`), kept in
   `<state_dir>/guard.json`;
2. `[guard]` in `ballastd.toml`;
3. the default below.

`ballast-guard reset NAME` removes a saved change. Sizes take bytes or IEC quantities
(`512MiB`). A critical threshold may not be calmer than its warning one, and
`scope_limit_percent` is 0 or at least 100.

## Settings

### What it does

| Name | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `enabled` | true | true, false | Look for heavy work that nobody declared, and decide about guarded launches. When off, nothing is watched, lowered or paused. |
| `unmanaged_action` | deprioritise | observe, deprioritise, pause, stop | What may be done to heavy work that was started without ballastd, from the warning level on. Pausing and stopping are your choice. Stopping needs the critical level. |
| `guarded_action` | pause | observe, deprioritise, pause, stop | The same for commands started with `ballast-guard`. |
| `declared_action` | observe | observe, idle | observe leaves them alone; idle stops those that are proven idle and not pinned, as ballast optimise would. |
| `act_on` | test_runner, compiler | list of test_runner, model_server, vm, node, compiler | The others are only shown. Node is left out because coding agents run on it. |
| `renice` | false | true, false | Lowers the CPU priority further. On Linux and macOS an ordinary user cannot undo it. |

### Guarded launches and limits

| Name | Default | Allowed | Meaning |
| --- | --- | --- | --- |
| `admission` | true | true, false | `ballast-guard` waits while memory is short or too much is running. |
| `max_guarded` | 2 | 1 to 64 | How many commands started with `ballast-guard` may run at the same time. |
| `max_workers` | 4 | 1 to 256 | The most test workers or compiler jobs that one guarded launch gets. |
| `max_workers_total` | 8 | 1 to 1024 | The most workers that all guarded launches get together. |
| `worker_bytes` | 256 MiB | 16 MiB to 256 GiB | What one worker is expected to need until it is measured. |
| `memory_budget_percent` | 50 | 1 to 100 | The share of RAM that guarded launches may take together. |
| `ticket_ttl_s` | 30 | 5 to 3600 | A guarded launch that sends no sign of life for this long gives its place back. |
| `scope_limit_percent` | 0 | 0 to 1000 | Linux with systemd only: the most memory a guarded launch may take, as a share of what was set aside for it. The kernel ends processes of one that needs more. 0 sets no limit. |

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
| `warning_swap_disk_bytes` | 10 GiB | 0 to 1024 TiB | Free space where macOS puts its swap files. It counts under the same condition as swap. |
| `critical_swap_disk_bytes` | 4 GiB | 0 to 1024 TiB | The same for the critical level. |
| `kernel_level` | true | true, false | The kernel's own warning and critical levels count too. |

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
| `min_tree_bytes` | 256 MiB | 0 to 1024 TiB | Smaller process trees are left alone. |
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
With the next reading the level begins anew, so that time does not count for `stop_after_s`.
The usual time between two looks is no such gap, also if `interval_s` is longer than 15 s.

## What is done to a tree

A tree is a heavy program and everything it started, followed by parent links. From the
warning level on a tree is lowered in priority. With `pause` allowed, the most recently
started tree is paused first, one step every `action_gap_s`, and at least one tree keeps
running. `stop` also needs the critical level for `stop_after_s`. All that was paused or
lowered is put back when the level is normal again, and when the guard ends.

| File in the state directory | Holds |
| --- | --- |
| `guard.json` | Saved changes of the settings |
| `guard-log.jsonl`, `guard-log.jsonl.1` | What it saw and decided, at most `log_max_bytes` together; also read by `GET /flight-recorder` |
| `guard-held.json` | What is paused or lowered now, to put it back after a crash |
| `guard-held.lock` | Which run of the guard that list belongs to. Do not delete it while the guard runs |

## Command `ballast-guard`

`ballast-guard` is the same as `python -m ballastd.guard`. There is no `ballast guard`
subcommand yet.

| Command | Does |
| --- | --- |
| `ballast-guard [--workers N] [--memory SIZE] [--wait S] [--require-daemon] -- CMD…` | Run a command under the caps, once there is room |
| `ballast-guard status` | Level, figures, what is held, who waits |
| `ballast-guard trees` | The heavy process trees it sees |
| `ballast-guard log [--limit 1..1000]` | What it saw and decided, oldest first; 50 by default |
| `ballast-guard show` | All settings and where each comes from |
| `ballast-guard set NAME=VALUE…` | Change settings while the daemon runs |
| `ballast-guard reset [NAME…\|--all]` | Remove saved changes |
| `ballast-guard watch [--state-dir D] [--set NAME=VALUE] [--once]` | Guard in the foreground |

`status`, `trees`, `log`, `show`, `set` and `reset` ask the daemon. All but running a command
take `--json`, and all take `--url`, `--uds` and `--token`.

The exit code of a run is the command's own; 4 if it was refused or waited in vain, 127 if it
cannot be started. With `--require-daemon`, 3 if the daemon cannot be reached and 5 if it
refuses the token. `watch` ends with 4 if the daemon already guards this computer (without
`--state-dir`) or another `watch` uses the same directory.

## HTTP

| Route | Scope |
| --- | --- |
| `GET /guard`, `GET /guard/log?limit=1..1000`, `GET /settings/guard` | read |
| `POST /settings/guard`, `POST /guard/tickets`, `POST /guard/tickets/{id}/renew`, `DELETE /guard/tickets/{id}` | mutate |

No route of the guard crosses a link between machines. There are no MCP tools and no panel in
the web GUI yet.

## What each system can do

| | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Figures | RAM, swap, stall information | RAM, swap, compressor use, free disk for swap, the kernel's level | RAM and commit limit |
| Memory of a tree | `RssAnon` | physical footprint | private working set |
| Lower priority | idle I/O class, batch scheduling; niceness only with `renice` | background band; niceness only with `renice` | below-normal priority class (idle with `renice`) |
| Pause | `SIGSTOP`, needs pidfd | `SIGSTOP` | needs the process state change calls of `ntdll`; `ballast-guard status` says if they are missing |
| Stop | `SIGTERM`, never `SIGKILL` | `SIGTERM`, never `SIGKILL` | ends the process at once (there is nothing gentler) |
| Pause survives the daemon | yes, so a watchdog process resumes it | yes, so a watchdog process resumes it | no, Windows resumes it itself |
| Hard limit of a launch (`scope_limit_percent`) | yes, with a systemd user scope (`MemoryMax`, no swap) | no | no |

macOS and Windows are tested in CI only, not on real hardware.

## Limits

- **Lowering priority frees no memory and stops no growth.** It is all that happens to
  undeclared work by default.
- **Pausing frees no memory either.** A paused process keeps what it holds. Pausing only
  stops its growth; only the end of a process gives memory back.
- **Memory of a tree is an estimate for ranking**, never a ledger figure. On Linux forked
  processes count the pages they share once each, so it is an upper bound.
- **A child that leaves its session stays in its tree** by parent links. One whose parent
  ended before the guard ever saw it cannot be attributed.
- **A shell takes a pause for a stop.** If the guard pauses a command of an interactive shell
  on Linux or macOS that was not started with `ballast-guard`, the shell reports it as
  stopped and takes the terminal back. Running `fg` or `bg` then continues it.
- **A child can stay lowered in rare cases.** What a lowered process starts inherits its
  priority, and is put back with it. One whose parent ended before the guard saw it, that
  is released while the list of processes cannot be read, or that is a system program, a
  protected one or a declared workload, stays lowered until it ends.
- **A full disk and a crash together** can leave an old journal behind. The next start may
  then set a niceness that a new child of a process in it chose for itself back to that of
  its parent (only with `renice`).
- **While `guard-held.json` is there but cannot be read, the guard changes nothing.** It
  lowers, pauses and ends no process and does not ask declared workloads to make room. It
  still watches, reports the problem, tries again at every step and never replaces the file,
  as that may be all that tells what an earlier run left paused.
- **The watchdog gives up after a few seconds.** It tries again what it could not release. What
  is left then stays in `guard-held.json` for the next start of the guard. It releases
  only what the run that started it holds, or what the run before left while the new one has
  not taken the file over. Once a new daemon has done that, all is left to that one. A new daemon
  that cannot resume at once what an earlier run left paused starts its own watchdog before it
  takes over, and takes over even if it cannot save new records. If it cannot start one, it
  leaves the file to the earlier watchdog, holds nothing new, and tries again at every step.
  If yet another daemon has taken the file over meanwhile, it leaves what it had not released to
  that one, also when it ends.
- **A guard whose file another one took over is off until it is restarted.** It never takes
  `guard-held.json` back, also if the other one has ended, reports the problem, and changes no
  process any more. It only releases what it had paused or lowered and the other one does not
  list, as nobody else knows of that.
- **A guard whose `guard-held.lock` is damaged, emptied or deleted while it runs is off too**, as
  it cannot tell whether another one took over. Its watchdog then releases nothing either. What
  it had paused or lowered stays so until the guard is started again, which takes over and
  releases it.
- **A guard that starts while another one still runs** takes the file over only as it has read
  it. If the other one has saved since, it reads the file again at the next step and first
  releases what is new in it. Right before the file becomes its own, it releases once more what
  it lists, as the other one may have paused that only now. It ends no process before that.
- **While it cannot be told whose file it is, that counts as a file that cannot be read.** What
  an earlier run left paused waits until `guard-held.lock` can be read again. In a directory
  that is read-only, it is still resumed at the start.
- **While nobody can tell who belongs to a declared workload or a reservation, the guard
  changes no process** and does not ask declared workloads to make room. That is so while the
  ledger, or one of their cgroups, process groups or Job Objects, cannot be read. It
  reports the problem and tries again at every step. If it lasts, what is paused or lowered is
  put back. A scope that is gone for sure counts as empty.
- **What was once known as part of a declared workload stays untouchable while it lives**, also
  if what started it has ended, or if a list of the processes misses it. It counts as ended
  only if the system says so, or if its PID belongs to a later process. What it starts later is
  untouchable too, also once it is an orphan.
- **A process whose parent is missing from the list is left alone**, as nobody can tell whether it
  belongs to a declared workload. The guard may act on it once that parent was listed and belongs to none,
  or if the system says twice in a row that there is no such process, as with `hidepid`. If the parent
  ends before that, the process is left alone for as long as it lives.
- **A lease or a reservation for a PID protects only the process with the start time that the ledger
  recorded**, on Linux also only in the same boot. A later process with that PID is like any other.
- **A process with thousands of threads of differing priority is not lowered**, as what is
  needed to put it back would not fit into the journal.
- **`kill -INT` to the wrapper alone** is not passed on while the command shares the
  terminal's foreground group with it, because Ctrl+C looks the same and reaches both. Send
  `SIGTERM` to end both.
- **A declared workload's child that leaves its Job Object** (Windows) is known as declared
  only once a sweep of the daemon has found it.
- **`TOX_PARALLEL_*` variables are not read.** Workers of tox are limited by its options.
- **A raised niceness stays.** An ordinary user cannot lower it again on Linux and macOS.
  That is why `renice` is off.
- **macOS has no handle that stays with one process.** The start time is proven right before
  each signal; a tiny window remains between that check and the signal.
- **Linux container limits are not read.** Inside a container the figures are those of
  `/proc/meminfo`.
- **Work a tool starts elsewhere** (a build server, a container, a daemon of its own) is not
  in the tree of the command.
